#!/usr/bin/env python3
"""验证上游 XMLTV 节目单的结构和时效，成功后原子替换本地节目单。"""

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import re
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET


def parse_xmltv_time(value):
    """XMLTV 无时区时按 UTC 解释，只接受精确到秒的节目时间。"""
    match = re.fullmatch(r"(\d{14})(?:\s*([+-]\d{4}|Z|UTC|GMT))?", value or "")
    if not match:
        raise ValueError(f"无效的 XMLTV 时间: {value!r}")
    zone = match.group(2)
    if zone in (None, "Z", "UTC", "GMT"):
        zone = "+0000"
    return datetime.strptime(f"{match.group(1)} {zone}", "%Y%m%d%H%M%S %z")


def validate_epg(path, now=None, min_retained_ratio=0.7):
    """要求足够比例的已声明频道在当前或未来 24 小时内有有效节目。"""
    if not 0 < min_retained_ratio <= 1:
        raise ValueError("保留比例必须满足 0 < 比例 <= 1")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("校验时间必须包含时区")
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"节目单 XML 无法解析: {exc}") from exc
    if root.tag != "tv":
        raise ValueError("节目单根元素必须是 tv")
    # display-name 会直接作为 M3U 的双引号属性输出。
    for name in root.findall("channel/display-name"):
        if re.search(r'["\r\n]', name.text or ""):
            raise ValueError("节目单频道名称含有无效字符")
    channels = {channel.get("id") for channel in root.findall("channel") if channel.get("id")}
    if not channels:
        raise ValueError("节目单没有有效频道")
    programmes = root.findall("programme")
    if not programmes:
        raise ValueError("节目单没有节目")
    recent_count = 0
    recent_channels = set()
    covered_in_12h = set()
    invalid_count = 0
    latest_stop = None
    for programme in programmes:
        try:
            if programme.get("channel") not in channels:
                raise ValueError("节目引用了未声明的频道")
            start = parse_xmltv_time(programme.get("start"))
            stop = parse_xmltv_time(programme.get("stop"))
            if stop <= start:
                raise ValueError("节目结束时间必须晚于开始时间")
        except ValueError:
            # 上游偶有零时长节目等脏数据，不让少量坏条目阻断整份节目单。
            invalid_count += 1
            continue
        latest_stop = max(latest_stop, stop) if latest_stop else stop
        if stop > now and now - timedelta(days=1) <= start <= now + timedelta(days=1):
            recent_count += 1
            recent_channels.add(programme.get("channel"))
            if stop > now + timedelta(hours=12):
                covered_in_12h.add(programme.get("channel"))
    if invalid_count / len(programmes) > 0.1:
        raise ValueError(f"节目单无效条目超过 10% ({invalid_count}/{len(programmes)})")
    if not recent_count:
        if latest_stop and latest_stop <= now:
            raise ValueError(f"节目单已过期，最后结束于 {latest_stop.isoformat()}")
        raise ValueError("节目单已过期或只有遥远未来的节目，未来 24 小时没有有效节目")
    if len(recent_channels) < len(channels) * min_retained_ratio:
        raise ValueError(f"节目单近期覆盖不足: {len(recent_channels)}/{len(channels)} 个频道有有效节目，"
                         f"最低比例 {min_retained_ratio:.0%}")
    return {"channels": len(channels), "programmes": len(programmes), "recent": recent_count,
            "recent_channels": len(recent_channels), "invalid": invalid_count,
            "covered_in_12h": len(covered_in_12h),
            "latest_stop": latest_stop.isoformat()}


def check_epg(path, now=None, min_retained_ratio=0.7):
    """检查已发布的文件。提前告警不影响上游更新的接收条件。"""
    summary = validate_epg(path, now=now, min_retained_ratio=min_retained_ratio)
    covered = summary["covered_in_12h"]
    if covered < summary["channels"] * min_retained_ratio:
        raise ValueError(f"节目单即将过期或覆盖不足，只有 {covered}/{summary['channels']} "
                         f"个频道的近期节目延续到 12 小时后，最后结束于 {summary['latest_stop']}")
    return summary


def update_epg(source, destination, now=None, min_retained_ratio=0.7):
    """无效输入保持旧文件不变；有效且不同的输入通过同目录 rename 替换。"""
    source, destination = Path(source), Path(destination)
    summary = validate_epg(source, now=now, min_retained_ratio=min_retained_ratio)
    previous_channels = 0
    if destination.exists():
        try:
            previous_root = ET.parse(destination).getroot()
        except ET.ParseError:
            # 无法解析的旧文件不能作为覆盖基线；候选仍需通过完整校验。
            pass
        else:
            if previous_root.tag == "tv":
                previous_channels = len({channel.get("id")
                                         for channel in previous_root.findall("channel")
                                         if channel.get("id")})
    for key, label in (("channels", "频道数量"), ("recent_channels", "近期有效频道数量")):
        if previous_channels and summary[key] < previous_channels * min_retained_ratio:
            raise ValueError(f"节目单{label}骤降: 本次 {summary[key]}，上次声明 {previous_channels}，"
                             f"最低保留比例 {min_retained_ratio:.0%}")
    if destination.exists() and source.read_bytes() == destination.read_bytes():
        return False, summary
    mode = stat.S_IMODE(destination.stat().st_mode) if destination.exists() else 0o644
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".epg-", delete=False) as output:
            temporary = Path(output.name)
            with source.open("rb") as content:
                shutil.copyfileobj(content, output)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只检查现有节目单有效期并提前 12 小时告警")
    parser.add_argument("source", type=Path, help="待验证的 epg.xml 路径")
    parser.add_argument("destination", type=Path, nargs="?", help="更新时写入的本地 epg.xml 路径")
    parser.add_argument("--min-retained-ratio", type=float, default=0.7,
                        help="频道数量和近期有效频道的最低保留比例，默认 0.7")
    args = parser.parse_args()
    if (args.check and args.destination) or (not args.check and not args.destination):
        parser.error("只读检查请使用 --check 文件，更新请提供源文件和目标文件")
    if args.check:
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            summary = check_epg(args.source, min_retained_ratio=args.min_retained_ratio)
        except (ValueError, OSError) as exc:
            parser.exit(1, f"[EPG 监控] {stamp} 告警: {exc}\n")
        print(f"[EPG 监控] {stamp} 正常，{summary['recent_channels']}/{summary['channels']} "
              f"个频道有近期节目，最后结束于 {summary['latest_stop']}")
        return
    try:
        changed, summary = update_epg(args.source, args.destination,
                                      min_retained_ratio=args.min_retained_ratio)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"EPG 更新失败: {exc}\n")
    print(f"EPG {'已更新' if changed else '未变化'}: {summary['channels']} 个频道，"
          f"{summary['programmes']} 个节目，{summary['recent_channels']} 个频道有近期节目，"
          f"忽略 {summary['invalid']} 个无效条目，"
          f"最后结束于 {summary['latest_stop']}")


if __name__ == "__main__":
    main()
