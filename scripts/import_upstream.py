#!/usr/bin/env python3
"""只从指定 Git 提交读取允许公开的频道数据，拒绝链接、异常地址和认证参数。"""

import argparse
import html
import ipaddress
import json
from pathlib import Path
import re
import subprocess


def check_address(address):
    host, sep, port = address.partition(":")
    if (not sep or not ipaddress.IPv4Address(host).is_multicast
            or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        raise ValueError("需要 IPv4 组播地址和有效端口")


# 名称会直接进入播放器的 EXTINF 行，限制为文字、数字及常用名称标点。
NAME = r"[\w .+＋()（）·、&-]+"


def check_playlist(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if (len(lines) < 3 or len(lines) % 2 != 1
            or not re.fullmatch(rf'#EXTM3U(?: name="{NAME}")?', lines[0])):
        raise ValueError("播放列表结构异常")
    metadata = re.compile(rf'#EXTINF:-?\d+(?: (?:tvg-name|group-title)="{NAME}")*,{NAME}')
    for info, url in zip(lines[1::2], lines[2::2]):
        if not metadata.fullmatch(info) or not url.startswith("rtp://"):
            raise ValueError("频道信息或地址类型异常")
        check_address(url[len("rtp://"):])


def check_extra(text):
    for line in text.splitlines():
        if line.strip():
            address, name = line.split(None, 1)
            check_address(address)
            if not re.fullmatch(NAME, name):
                raise ValueError("频道名异常")


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("不允许重复 JSON 字段")
    return obj


def check_json(text):
    obj = json.loads(text, object_pairs_hook=unique_keys)
    if (not isinstance(obj, dict) or obj.keys() - {"data", "time_gen"}
            or not isinstance(obj.get("time_gen", 0), int) or not isinstance(obj.get("data"), list)):
        raise ValueError("JSON 结构异常")
    for item in obj["data"]:
        if (not isinstance(item, dict)
                or item.keys() - {"ChannelName", "UserChannelID", "MultiCastURI", "TimeshiftURI"}
                or not re.fullmatch(NAME, item["ChannelName"])
                or not re.fullmatch(r"[0-9]*", str(item.get("UserChannelID", "")))):
            raise ValueError("频道字段异常")
        check_address(item["MultiCastURI"])
        # 现有回看字段只有运营商的 RTSP 路径。拒绝用户信息、查询参数和额外字段。
        uri = item.get("TimeshiftURI", "")
        if uri != "" and not re.fullmatch(r"rtsp://[0-9.]+(?::[0-9]+)?/PLTV/[0-9/_]+\.smil", uri):
            raise ValueError("回看地址异常")


def check_epg(text):
    # XML 结构、时效和覆盖检查由 update_epg.py 执行。此处只检查公开内容风险。
    key = r"(?:auth(?:info|key|orization)?|(?:access[_-]?)?token|password|passwd|secret|api[_-]?key|signature)"
    if re.search(r'://[^/\s"<>]+@|://[^\s"<>]*\?|<!ENTITY|'
                 rf'<{key}\b|\b{key}["\x27]?\s*[:=]|\bbearer\s+[a-z0-9._~-]{{12,}}',
                 html.unescape(text), re.IGNORECASE):
        raise ValueError("节目单疑似含认证信息")


CHECKS = {
    "GuangdongIPTV_rtp_all.m3u": check_playlist,
    "GuangdongIPTV_rtp_ext.txt": check_extra,
    "IPTV.json": check_json,
    "epg.xml": check_epg,
}


def extract(revision, destination, files):
    tree = subprocess.check_output(["git", "ls-tree", "-l", revision, "--", *files])
    entries = {}
    for line in tree.decode("ascii").splitlines():
        metadata, filename = line.split("\t", 1)
        entries[filename] = metadata.split()
    for name in files:
        if name not in entries:
            raise ValueError(f"上游缺失 {name}")
        mode, kind, oid, size = entries[name]
        if mode != "100644" or kind != "blob" or int(size) > 32 * 1024 * 1024:
            raise ValueError(f"{name} 不是普通数据文件或超过 32 MiB")
        data = subprocess.check_output(["git", "cat-file", "blob", oid])
        try:
            text = data.decode("utf-8")
            if "\x00" in text:
                raise ValueError("非法控制字符")
            CHECKS[name](text)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            # 拒绝将上游原始内容或可能包含凭据的异常文本写入日志。
            raise ValueError(f"{name} 格式、地址或认证信息检查未通过") from exc
        (destination / name).write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("destination", type=Path)
    parser.add_argument("files", nargs="+", choices=CHECKS)
    args = parser.parse_args()
    try:
        extract(args.revision, args.destination, args.files)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"上游数据导入失败: {exc}\n")


if __name__ == "__main__":
    main()
