"""离线验证选源、ffprobe 元数据和旧缓存迁移。"""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location(
    "probe", Path(__file__).resolve().parents[1] / "scripts" / "test_streams.py")
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


def stream(addr, **video):
    return {"addr": f"239.1.1.{addr}:5000",
            "video": {"width": 3840, "height": 2160, "codec": "hevc", **video}}


class RankingTests(unittest.TestCase):
    def probe_info(self, total=None, **video):
        payload = {
            "streams": [
                dict(stream(1, **video)["video"], codec_type="video", codec_name="hevc"),
                {"codec_type": "audio", "codec_name": "aac", "bit_rate": "256351"},
            ],
            "format": {"bit_rate": total},
        }
        reply = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
        with mock.patch.object(probe.subprocess, "run", return_value=reply) as run:
            _, info, error = probe.ffprobe_stream("239.1.1.1:5000")
        run.assert_called_once()
        self.assertIsNone(error)
        return info

    def test_missing_video_rate_does_not_become_audio_rate(self):
        info = self.probe_info(total="N/A", bit_rate="N/A", pix_fmt="yuv420p10le",
                               color_transfer="arib-std-b67", avg_frame_rate="0/0",
                               r_frame_rate="60000/1001")
        self.assertEqual(info["video"]["bit_depth"], 10)
        self.assertEqual(info["video"]["fps"], 59.94)
        self.assertEqual(info["video"]["color_transfer"], "arib-std-b67")
        self.assertEqual(info["video"]["bit_rate"], 0)
        self.assertEqual(info["audio"]["bit_rate"], 256351)
        self.assertEqual(info["bitrate"], 0)

    def test_known_video_and_container_rates_stay_separate(self):
        info = self.probe_info(total="9000000", bit_rate="8000000", pix_fmt="yuv420p",
                               profile="Main 10", avg_frame_rate="25/1")
        self.assertEqual(info["video"]["bit_depth"], 8)
        self.assertEqual(info["video"]["fps"], 25)
        self.assertEqual(info["video"]["bit_rate"], 8000000)
        self.assertEqual(info["bitrate"], 9000000)
        self.assertEqual(self.probe_info(bit_rate="8000000")["bitrate"], 0)

    def test_resolution_then_transfer_depth_fps_and_video_rate(self):
        for transfer in ("arib-std-b67", "smpte2084"):
            entries = [
                stream(7, color_transfer=transfer, bit_depth=10, fps=50, bit_rate=28000000),
                stream(6, color_transfer=transfer, bit_depth=10, fps=50, bit_rate=22000000),
                stream(5, color_transfer=transfer, bit_depth=10, fps=25),
                stream(4, color_transfer=transfer, bit_depth=8, fps=50),
                stream(3, color_transfer="reserved", bit_depth=10, profile="Main 10"),
                stream(2, width=2560, color_transfer=transfer),
                stream(1, height=1080, color_transfer=transfer),
            ]
            self.assertEqual(sorted(reversed(entries), key=probe.source_sort_key), entries)

    def test_minor_fluctuations_use_numeric_address_as_tiebreaker(self):
        first = stream(2, bit_rate=7999910, fps=29.97)
        second = stream(10, bit_rate=8000030, fps=30)
        self.assertEqual(sorted([second, first], key=probe.source_sort_key), [first, second])

    def test_legacy_main10_preference_and_audio_jitter_across_all_playlists(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(probe.shutil, "which", return_value="ffprobe"), \
                mock.patch.object(probe, "ffprobe_stream", side_effect=AssertionError), \
                contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder)
            (root / "IPTV.json").write_text('{"data":[]}')
            (root / "GuangdongIPTV_rtp_ext.txt").write_text("")
            (root / "epg.xml").write_text(
                '<tv><channel id="1"><display-name>广东4K</display-name></channel></tv>')
            cache = root / "probe_cache.json"
            entries = [stream(2, profile="Main 10"), stream(1, profile="Main")]
            expected = [entry["addr"] for entry in entries]
            for rates in ((256059, 256351), (256700, 256351)):
                infos = {}
                for entry, rate in zip(entries, rates):
                    infos[entry["addr"]] = {
                        "video": entry["video"], "quality": "4K", "bitrate": rate,
                        "audio": {"codec": "aac", "channels": 2, "bit_rate": rate},
                    }
                cache.write_text(json.dumps(infos))
                (root / "GuangdongIPTV_rtp_all.m3u").write_text("#EXTM3U\n" + "".join(
                    f"#EXTINF:-1,广东4K\nrtp://{addr}\n" for addr in reversed(infos)))
                self.assertEqual(probe.main(["--repo", folder, "--output-dir", folder]), 0)
                for filename in ("result", "result_epg", "result_all", "result_all_epg"):
                    channels = probe.parse_m3u(root / (filename + ".m3u"))
                    self.assertEqual([ch["addr"] for ch in channels],
                                     expected if "_all" in filename else expected[:1])
                report = (root / "result.txt").read_text()
                self.assertIn("视频码率: 未知 | 音频码率: 256 kbps | 总码率: 未知", report)
                self.assertNotIn("HLG", report)
                self.assertNotIn("10bit", report)
                for item in json.loads(cache.read_text())["entries"].values():
                    self.assertEqual(item["info"]["bitrate"], 0)


if __name__ == "__main__":
    unittest.main()
