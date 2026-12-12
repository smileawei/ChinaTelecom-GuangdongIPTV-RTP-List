"""频道名称、分组和节目单匹配的离线回归测试。"""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location(
    "probe", Path(__file__).resolve().parents[1] / "scripts" / "test_streams.py")
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


class ChannelNameTests(unittest.TestCase):
    def playlists(self, sources, epg_names=()):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lines = ["#EXTM3U"]
            cache = {}
            for index, (name, tvg, group, height) in enumerate(sources, 1):
                addr = f"239.1.1.{index}:5140"
                lines.extend([f'#EXTINF:-1 tvg-name="{tvg}" group-title="{group}",{name}',
                              f"rtp://{addr}"])
                cache[addr] = {
                    "quality": "FHD" if height == 1080 else "HD", "bitrate": 1000000,
                    "video": {"width": 1920, "height": height, "codec": "h264"},
                    "audio": {"codec": "aac", "channels": 2},
                } if height else None
            (root / "probe_cache.json").write_text(json.dumps(cache))
            (root / "GuangdongIPTV_rtp_all.m3u").write_text("\n".join(lines))
            (root / "GuangdongIPTV_rtp_ext.txt").write_text("")
            (root / "IPTV.json").write_text('{"data": []}')
            channels = "".join(f'<channel id="{i}"><display-name>{name}</display-name></channel>'
                               for i, name in enumerate(epg_names or ("其他",)))
            (root / "epg.xml").write_text(f"<tv>{channels}</tv>")
            with mock.patch.object(probe.shutil, "which", return_value="/fake/ffprobe"), \
                    mock.patch.object(probe, "ffprobe_stream", side_effect=AssertionError), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(probe.main(["--repo", directory, "--output-dir", directory]), 0)
            return {path.stem: probe.parse_m3u(path) for path in root.glob("result*.m3u")}

    def test_compound_suffixes_without_tvg_name(self):
        for name, expected in [
            ("CCTV1-1M开机标清", "CCTV1"),
            ("CCTV-10高清测试(CCTV-10科教高清)", "CCTV10"),
            ("金鹰纪实超清测试", "金鹰纪实"),
            ("金鹰纪实高清-测试", "金鹰纪实"),
            ("深圳卫视时移专用（深圳卫视）", "深圳卫视"),
            ("测试频道高清", "测试频道"),
        ]:
            with self.subTest(name=name):
                self.assertEqual(probe.channel_identity(name), expected)

    def test_category_uses_channel_identity_even_if_original_source_is_offline(self):
        for first, second in [(1080, 720), (720, 1080), (None, 1080)]:
            with self.subTest(first=first, second=second):
                playlists = self.playlists([
                    ("广东体育", "广东体育", "", first),
                    ("广东体育（深圳）", "广东体育", "", second),
                    ("山东教育", "山东教育", "", first),
                    ("山东教育卫视", "山东教育", "", second),
                    ("生活", "生活", "IPTV-广东电视台", first),
                    ("生活高清", "生活", "", second),
                ])
                for key in ("result", "result_all"):
                    self.assertEqual({(c["name"], c["group"]) for c in playlists[key]},
                                     {("广东体育", "广东省级频道"), ("山东教育", "省级和国家级频道"),
                                      ("生活", "广东省级频道")})

    def test_bad_sources_never_hide_or_mix_with_valid_source(self):
        playlists = self.playlists([
            ("CCTV4中文国际欧洲高清", "CCTV4", "", 1080),
            ("CGTN", "CCTV4", "", 1080),
            ("CCTV4", "CCTV4", "", 720),
            ("普通名称", "购物", "", 1080),
        ])
        for key in ("result", "result_all"):
            self.assertEqual([c["addr"] for c in playlists[key]], ["239.1.1.3:5140"])

    def test_aliases_change_only_epg_name_and_never_override_a_direct_match(self):
        sources = [(name, name, "", 1080) for name in ("海南卫视", "珠海", "卡酷动画")]
        guide = ["旅游卫视", "珠海-1", "珠海-2", "BTV卡酷少儿"]
        playlists = self.playlists(sources, guide)
        for key, channels in playlists.items():
            expected = {"海南卫视": "旅游卫视", "珠海": "珠海-1"}
            if not key.endswith("_epg"):
                expected["卡酷动画"] = "卡酷动画"
            self.assertEqual({c["name"]: c["tvg_name"] for c in channels}, expected)
        direct = self.playlists(sources, guide + ["海南卫视频道", "珠海"])
        self.assertEqual({c["name"]: c["tvg_name"] for c in direct["result_epg"]},
                         {"海南卫视": "海南卫视频道", "珠海": "珠海"})
