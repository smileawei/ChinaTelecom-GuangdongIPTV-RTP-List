"""EPG validation and update orchestration, using only temporary local Git remotes."""

from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location("update_epg", SCRIPT_DIR / "update_epg.py")
epg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(epg)


def xmltv(start, stop, title="节目", channel="1"):
    return (f'<tv><channel id="1"><display-name>频道</display-name></channel>'
            f'<programme channel="{channel}" start="{start:%Y%m%d%H%M%S %z}" '
            f'stop="{stop:%Y%m%d%H%M%S %z}"><title>{title}</title></programme></tv>')


class EpgValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "upstream.xml"
        self.destination = Path(self.tmp.name) / "epg.xml"
        self.destination.write_text("previous programme", encoding="utf-8")
        self.now = datetime(2026, 9, 6, 12, tzinfo=timezone.utc)

    def channel_epg(self, channel_count, recent_count, now=None):
        now = now or self.now
        channels = ''.join(f'<channel id="{index}"/>' for index in range(channel_count))
        programmes = []
        for index in range(channel_count):
            start = now if index < recent_count else now - timedelta(days=2)
            stop = start + timedelta(hours=1)
            programmes.append(f'<programme channel="{index}" start="{start:%Y%m%d%H%M%S %z}" '
                              f'stop="{stop:%Y%m%d%H%M%S %z}"><title>节目</title></programme>')
        return '<tv>' + channels + ''.join(programmes) + '</tv>'

    def test_expired_or_distant_future_does_not_replace_previous_file(self):
        for offset in (-2, 3):
            with self.subTest(offset=offset):
                start = self.now + timedelta(days=offset)
                self.source.write_text(xmltv(start, start + timedelta(hours=1)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    epg.update_epg(self.source, self.destination, now=self.now)
                self.assertEqual(self.destination.read_text(), "previous programme")

    def test_missing_channels_bad_timestamps_and_unknown_channels_are_rejected(self):
        cases = ["<tv/>", '<tv><channel id="1"/></tv>', '<invalid/>', '<tv>',
                 xmltv(self.now, self.now + timedelta(hours=1)).replace("频道", "频道&#10;另一行"),
                 '<tv><channel id="1"/><programme channel="1" start="oops" stop="oops"/></tv>',
                 xmltv(self.now, self.now + timedelta(hours=1), channel="2"),
                 xmltv(self.now, self.now - timedelta(hours=1))]
        for content in cases:
            with self.subTest(content=content):
                self.source.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    epg.update_epg(self.source, self.destination, now=self.now)
                self.assertEqual(self.destination.read_text(), "previous programme")

    def test_valid_update_preserves_permissions_and_unchanged_file(self):
        start = self.now.astimezone(timezone(timedelta(hours=8))) - timedelta(minutes=30)
        self.source.write_text(xmltv(start, start + timedelta(hours=1)), encoding="utf-8")
        self.destination.chmod(0o644)
        changed, summary = epg.update_epg(self.source, self.destination, now=self.now)
        self.assertTrue(changed)
        self.assertEqual(summary["recent"], 1)
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o644)
        original_stat = self.destination.stat()
        changed, _ = epg.update_epg(self.source, self.destination, now=self.now)
        self.assertFalse(changed)
        self.assertEqual(self.destination.stat().st_mtime_ns, original_stat.st_mtime_ns)
        self.assertEqual(self.destination.stat().st_ino, original_stat.st_ino)

    def test_a_few_invalid_programmes_are_ignored_but_extensive_damage_is_rejected(self):
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xmltv(self.now, self.now + timedelta(hours=1)))
        valid = ET.tostring(root.find("programme"), encoding="unicode")
        broken = '<programme channel="1" start="20260906120000 +0000" stop="20260906120000 +0000"/>'
        header = '<tv><channel id="1"/>'
        self.source.write_text(header + valid * 10 + broken + '</tv>', encoding="utf-8")
        summary = epg.validate_epg(self.source, now=self.now)
        self.assertEqual(summary["invalid"], 1)
        self.assertEqual(summary["recent"], 10)
        self.source.write_text(header + valid * 2 + broken + '</tv>', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "10%"):
            epg.update_epg(self.source, self.destination, now=self.now)
        self.assertEqual(self.destination.read_text(), "previous programme")

    def test_fresh_but_partial_epg_does_not_replace_expired_full_coverage(self):
        self.destination.write_text(self.channel_epg(151, 0), encoding="utf-8")
        previous = self.destination.read_bytes()
        self.source.write_text(self.channel_epg(21, 21), encoding="utf-8")
        candidate = self.source.read_bytes()
        with self.assertRaisesRegex(ValueError, "频道数量骤降.*21.*151"):
            epg.update_epg(self.source, self.destination, now=self.now)
        self.assertEqual(self.destination.read_bytes(), previous)
        self.assertEqual(self.source.read_bytes(), candidate)

    def test_one_fresh_channel_cannot_hide_expired_programmes_with_or_without_baseline(self):
        self.source.write_text(self.channel_epg(151, 1), encoding="utf-8")
        candidate = self.source.read_bytes()
        for previous in (self.channel_epg(151, 0), "unparseable previous XML", None):
            with self.subTest(baseline=previous is not None):
                if previous is None:
                    self.destination.unlink()
                else:
                    self.destination.write_text(previous, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "近期覆盖不足.*1/151"):
                    epg.update_epg(self.source, self.destination, now=self.now)
                if previous is None:
                    self.assertFalse(self.destination.exists())
                else:
                    self.assertEqual(self.destination.read_bytes(), previous.encode("utf-8"))
                self.assertEqual(self.source.read_bytes(), candidate)

    def test_recent_coverage_is_compared_against_previous_declared_channels(self):
        self.destination.write_text(self.channel_epg(151, 0), encoding="utf-8")
        previous = self.destination.read_bytes()
        # 80/110 passes the candidate's own 70% check, but 80/151 is insufficient.
        self.source.write_text(self.channel_epg(110, 80), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "近期有效频道数量骤降.*80.*151"):
            epg.update_epg(self.source, self.destination, now=self.now)
        self.assertEqual(self.destination.read_bytes(), previous)

    def test_restored_full_coverage_replaces_expired_epg_without_rewriting_content(self):
        self.destination.write_text(self.channel_epg(151, 0), encoding="utf-8")
        self.source.write_text(self.channel_epg(151, 151), encoding="utf-8")
        changed, summary = epg.update_epg(self.source, self.destination, now=self.now)
        self.assertTrue(changed)
        self.assertEqual(summary["recent_channels"], 151)
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())

    def test_retained_ratio_is_configurable_and_has_a_valid_range(self):
        self.destination.write_text(self.channel_epg(151, 0), encoding="utf-8")
        self.source.write_text(self.channel_epg(21, 21), encoding="utf-8")
        previous = self.destination.read_bytes()
        for ratio in (0, -0.1, 1.01, float("nan"), float("inf")):
            with self.subTest(ratio=ratio):
                with self.assertRaisesRegex(ValueError, "保留比例"):
                    epg.update_epg(self.source, self.destination, now=self.now,
                                   min_retained_ratio=ratio)
                self.assertEqual(self.destination.read_bytes(), previous)
        changed, summary = epg.update_epg(self.source, self.destination, now=self.now,
                                           min_retained_ratio=0.1)
        self.assertTrue(changed)
        self.assertEqual(summary["recent_channels"], 21)

    def test_exact_minimum_recent_coverage_is_accepted(self):
        self.source.write_text(self.channel_epg(10, 7), encoding="utf-8")
        self.assertEqual(epg.validate_epg(self.source, now=self.now)["recent_channels"], 7)
        self.source.write_text(self.channel_epg(10, 6), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "近期覆盖不足"):
            epg.validate_epg(self.source, now=self.now)

    def test_cli_default_and_custom_retained_ratio(self):
        now = datetime.now(timezone.utc)
        self.destination.write_text(self.channel_epg(151, 0, now=now), encoding="utf-8")
        self.source.write_text(self.channel_epg(21, 21, now=now), encoding="utf-8")
        previous = self.destination.read_bytes()
        command = [sys.executable, str(SCRIPT_DIR / "update_epg.py"),
                   str(self.source), str(self.destination)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("频道数量骤降", result.stderr)
        self.assertEqual(self.destination.read_bytes(), previous)
        result = subprocess.run(command + ["--min-retained-ratio", "0.1"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("21 个频道有近期节目", result.stdout)
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())

    def test_early_warning_checks_coverage_without_rejecting_short_updates(self):
        for long_count in (6, 7):
            with self.subTest(long_count=long_count):
                doc = self.channel_epg(10, 10)
                doc = doc.replace(f'stop="{self.now + timedelta(hours=1):%Y%m%d%H%M%S %z}"',
                                  f'stop="{self.now + timedelta(hours=13):%Y%m%d%H%M%S %z}"',
                                  long_count)
                self.source.write_text(doc)
                epg.update_epg(self.source, self.destination, now=self.now)
                if long_count == 6:
                    with self.assertRaisesRegex(ValueError, "即将过期.*6/10"):
                        epg.check_epg(self.destination, now=self.now)
                else:
                    self.assertEqual(epg.check_epg(self.destination, now=self.now)["covered_in_12h"], 7)


class UpdateScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "upstream"
        self.origin = self.root / "origin.git"
        self.repo = self.root / "fork"
        self.work = self.root / "results"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "commands.log"
        self.real_git = shutil.which("git")
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="IPTV Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_NAME="IPTV Test", GIT_COMMITTER_EMAIL="test@example.invalid",
                        IPTV_REPO_DIR=str(self.repo), IPTV_WORK_DIR=str(self.work),
                        COMMAND_LOG=str(self.log), IPTV_RESTART="always")
        self.git(self.root, "init", "-b", "master", str(self.base))
        self.old_epg = xmltv(datetime.now(timezone.utc) - timedelta(days=2),
                             datetime.now(timezone.utc) - timedelta(days=1))
        (self.base / "epg.xml").write_text(self.old_epg, encoding="utf-8")
        (self.base / "GuangdongIPTV_rtp.m3u8").write_text("upstream data v1\n")
        (self.base / "GuangdongIPTV_rtp_all.m3u").write_text(
            '#EXTM3U\n#EXTINF:-1 tvg-name="Fixture" group-title="Demo",Fixture\nrtp://239.1.1.1:1234\n')
        (self.base / "GuangdongIPTV_rtp_ext.txt").write_text("239.1.1.1:1234 Fixture\n")
        (self.base / "IPTV.json").write_text(
            '{"data":[{"ChannelName":"Fixture","MultiCastURI":"239.1.1.1:1234",'
            '"TimeshiftURI":"rtsp://192.0.2.1/PLTV/88888888/224/1/2_0.smil"}]}')
        (self.base / "README.md").write_text("README v1\n")
        for name in ("iptv.m3u", "iptv-all.m3u", "iptv-epg.m3u", "iptv-all-epg.m3u"):
            (self.base / name).write_text("#EXTM3U\n#EXTINF:-1,Fixture\nrtp://239.1.1.1:1234\n")
        self.git(self.base, "add", ".")
        self.git(self.base, "commit", "-m", "initial")
        self.git(self.root, "clone", "--bare", str(self.base), str(self.origin))
        self.git(self.root, "clone", str(self.origin), str(self.repo))
        self.git(self.repo, "remote", "add", "upstream", str(self.base))
        (self.repo / "scripts").mkdir()
        for name in ("update_iptv.sh", "update_epg.py", "import_upstream.py"):
            shutil.copy2(SCRIPT_DIR / name, self.repo / "scripts" / name)
        # Stub detector deliberately has no ffprobe/network capability.
        (self.repo / "scripts" / "test_streams.py").write_text('''
import argparse, os, pathlib, sys
with open(os.environ["COMMAND_LOG"], "a") as log:
    log.write("probe\\n")
if os.environ.get("FAIL_PROBE"):
    sys.exit(17)
parser = argparse.ArgumentParser()
parser.add_argument("--repo", required=True)
parser.add_argument("--output-dir", required=True)
args, rest = parser.parse_known_args()
for name in ("result.m3u", "result_all.m3u", "result_epg.m3u", "result_all_epg.m3u"):
    (pathlib.Path(args.output_dir) / name).write_text("#EXTM3U\\n#EXTINF:-1,Fixture\\nrtp://239.1.1.1:1234\\n")
''', encoding="utf-8")
        (self.bin / "git").write_text(f'''#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["COMMAND_LOG"], "a") as log:
    log.write("git " + " ".join(args) + "\\n")
if args[:2] == ["fetch", "upstream"] and os.environ.get("FAIL_FETCH"):
    sys.exit(21)
if "commit" in args and os.environ.get("FAIL_COMMIT"):
    sys.exit(23)
if args[:1] == ["push"] and os.environ.get("FAIL_PUSH"):
    sys.exit(22)
sys.exit(subprocess.call([{self.real_git!r}] + args))
''', encoding="utf-8")
        (self.bin / "ssh").write_text(f'''#!{sys.executable}
import os
with open(os.environ["COMMAND_LOG"], "a") as log:
    log.write("ssh\\n")
''', encoding="utf-8")
        (self.bin / "git").chmod(0o755)
        (self.bin / "ssh").chmod(0o755)
        # 演练过期场景时不向本机系统日志发送测试告警。
        (self.bin / "logger").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "logger").chmod(0o755)
        self.run_env = dict(self.env, PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        self.initial_head = self.git(self.repo, "rev-parse", "HEAD")

    def git(self, cwd, *args):
        return subprocess.check_output([self.real_git, "-C", str(cwd), *args],
                                       env=self.env, stderr=subprocess.DEVNULL, text=True).strip()

    def update_upstream(self, filename="epg.xml", content=None):
        if content is None:
            now = datetime.now(timezone.utc)
            content = xmltv(now - timedelta(minutes=5), now + timedelta(hours=2))
        (self.base / filename).write_text(content, encoding="utf-8")
        self.git(self.base, "add", filename)
        self.git(self.base, "commit", "-m", "upstream update")
        return content

    def run_update(self, *args, **env):
        result = subprocess.run(["bash", str(self.repo / "scripts" / "update_iptv.sh"), *args],
                                env=dict(self.run_env, **env), capture_output=True, text=True,
                                timeout=20)
        self.output = result.stdout + result.stderr
        return result

    def commands(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def assert_not_published(self):
        self.assertFalse(any(line.startswith("git push ") for line in self.commands()), self.output)
        self.assertNotIn("ssh", self.commands(), self.output)
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), self.initial_head)

    def test_epg_only_updates_only_epg_without_probe_restart_or_other_upstream_files(self):
        content = self.update_upstream()
        self.update_upstream("README.md", "new upstream README\n")
        result = self.run_update("--epg-only")
        self.assertEqual(result.returncode, 0, self.output)
        self.assertEqual((self.repo / "epg.xml").read_text(), content)
        self.assertEqual((self.repo / "README.md").read_text(), "README v1\n")
        self.assertNotIn("probe", self.commands())
        self.assertNotIn("ssh", self.commands())
        self.assertNotIn("git fetch origin master", self.commands())
        self.assertEqual(self.git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"), "epg.xml")
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), self.git(self.repo, "rev-parse", "HEAD"))
        first_head = self.git(self.repo, "rev-parse", "HEAD")
        self.log.write_text("")
        self.assertEqual(self.run_update("--epg-only").returncode, 0, self.output)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), first_head)
        self.assertFalse(any(line.startswith("git push ") for line in self.commands()))

    def test_expired_epg_preserves_previous_programme_and_does_not_publish(self):
        result = self.run_update("--epg-only")
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertEqual((self.repo / "epg.xml").read_text(), self.old_epg)
        self.assertNotIn("probe", self.commands())
        self.assert_not_published()

    def test_full_update_keeps_original_epg_and_publishes_despite_bad_upstream_epg(self):
        expired = xmltv(datetime.now(timezone.utc) - timedelta(days=4),
                        datetime.now(timezone.utc) - timedelta(days=3))
        for content in ("<tv/>", "<tv><channel>", expired):
            with self.subTest(content=content):
                self.update_upstream(content=content)
                self.log.write_text("")
                result = self.run_update()
                self.assertEqual(result.returncode, 0, self.output)
                self.assertIn("告警", self.output)
                self.assertIn("频道更新完成", self.output)
                self.assertIn("probe", self.commands())
                self.assertIn("ssh", self.commands())
                self.assertEqual((self.repo / "epg.xml").read_text(), self.old_epg)
                self.assertEqual(self.git(self.origin, "show", "master:epg.xml"), self.old_epg)
                self.assertEqual(self.git(self.repo, "status", "--porcelain", "--untracked-files=no"), "")
                # 同一个坏上游版本次日仍可运行，既不卡脏工作区也不产生重复提交。
                head = self.git(self.repo, "rev-parse", "HEAD")
                self.assertEqual(self.run_update().returncode, 0, self.output)
                self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)

    def test_full_update_recovers_original_epg_when_upstream_deletes_it(self):
        self.git(self.base, "rm", "epg.xml")
        self.git(self.base, "commit", "-m", "upstream removes epg")
        self.assertEqual(self.run_update().returncode, 0, self.output)
        self.assertEqual((self.repo / "epg.xml").read_text(), self.old_epg)
        self.assertEqual(self.git(self.origin, "show", "master:epg.xml"), self.old_epg)
        self.assertIn("ssh", self.commands())

    def test_fetch_failure_stops_both_modes_before_probe_or_push(self):
        for args in ((), ("--epg-only",)):
            with self.subTest(args=args):
                self.log.write_text("")
                self.assertNotEqual(self.run_update(*args, FAIL_FETCH="1").returncode, 0, self.output)
                self.assertNotIn("probe", self.commands())
                self.assert_not_published()

    def test_probe_or_commit_failure_leaves_no_partial_import(self):
        self.update_upstream("GuangdongIPTV_rtp_ext.txt", "239.1.1.2:1234 Extra\n")
        self.update_upstream()
        for flag in ("FAIL_PROBE", "FAIL_COMMIT"):
            with self.subTest(flag=flag):
                self.log.write_text("")
                self.assertNotEqual(self.run_update(**{flag: "1"}).returncode, 0, self.output)
                self.assertIn("probe", self.commands())
                self.assertEqual(self.git(self.repo, "status", "--porcelain", "--untracked-files=no"), "")
                self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.initial_head)
                self.assertEqual(list(self.work.glob(".iptv-stage.*")), [])
                self.assert_not_published()

    def test_full_import_only_publishes_validated_data_without_upstream_history(self):
        extra = self.update_upstream("GuangdongIPTV_rtp_ext.txt", "239.1.1.2:1234 Extra\n")
        self.update_upstream("GuangdongIPTV_rtp.m3u8", "not an input\n")
        self.update_upstream("README.md", "upstream README\n")
        self.update_upstream("private.txt", "do not publish\n")
        (self.base / "scripts").mkdir()
        self.update_upstream("scripts/test_streams.py", "raise SystemExit(33)\n")
        upstream = self.git(self.base, "rev-parse", "HEAD")
        self.assertEqual(self.run_update().returncode, 0, self.output)
        self.assertIn("probe", self.commands())
        self.assertIn("ssh", self.commands())
        self.assertIn(upstream, self.output)
        self.assertIn(upstream, self.git(self.origin, "log", "-1", "--format=%B"))
        self.assertEqual(self.git(self.origin, "log", "-1", "--format=%P"), self.initial_head)
        self.assertEqual(self.git(self.origin, "diff", "--name-only", self.initial_head, "master"),
                         "GuangdongIPTV_rtp_ext.txt")
        self.assertEqual((self.repo / "GuangdongIPTV_rtp_ext.txt").read_text(), extra)
        self.assertFalse((self.repo / "private.txt").exists())
        self.assertEqual(self.git(self.repo, "status", "--porcelain", "--untracked-files=no"), "")

    def test_epg_day_updates_can_be_followed_by_full_import(self):
        self.update_upstream()
        self.assertEqual(self.run_update("--epg-only").returncode, 0, self.output)
        self.update_upstream("epg.xml", xmltv(datetime.now(timezone.utc),
                             datetime.now(timezone.utc) + timedelta(hours=3), title="下期节目"))
        self.assertEqual(self.run_update().returncode, 0, self.output)
        self.assertEqual((self.repo / "epg.xml").read_bytes(), (self.base / "epg.xml").read_bytes())
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), self.git(self.repo, "rev-parse", "HEAD"))

    def test_non_data_updates_are_ignored_even_when_fork_differs(self):
        (self.repo / "README.md").write_text("local README\n")
        self.git(self.repo, "commit", "-m", "local changes", "--", "README.md")
        before = self.git(self.repo, "rev-parse", "HEAD")
        self.update_upstream("README.md", "upstream README\n")
        self.assertEqual(self.run_update().returncode, 0, self.output)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual((self.repo / "README.md").read_text(), "local README\n")
        self.assertIn("probe", self.commands())
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), before)

    def test_unsafe_input_stops_before_probe_and_never_logs_credentials(self):
        cases = [
            ("GuangdongIPTV_rtp_all.m3u", "#EXTM3U\n#EXTINF:-1,D\nrtp://239.1.2.3:80?token=NoLog\n"),
            ("GuangdongIPTV_rtp_ext.txt", "192.0.2.1:8080 D\n"),
            ("GuangdongIPTV_rtp_ext.txt", "239.1.2.3:65536 D\n"),
            ("IPTV.json", '{"data":[{"ChannelName":"D","MultiCastURI":"239.1.1.1:80",'
             '"TimeshiftURI":"rtsp://user:NoLog@192.0.2.1/PLTV/1.smil"}]}'),
            ("IPTV.json", '{"data":[],"password":"NoLog"}'),
            ("IPTV.json", '{"data":[{"ChannelName":"D","MultiCastURI":"239.1.2.3:80",'
             '"TimeshiftURI":"rtsp://192.0.2.1/PLTV/1.smil?authinfo=NoLog","TimeshiftURI":""}]}'),
        ]
        for filename, content in cases:
            with self.subTest(filename=filename):
                original = (self.base / filename).read_text()
                self.update_upstream(filename, content)
                self.log.write_text("")
                self.assertNotEqual(self.run_update().returncode, 0, self.output)
                self.assertIn(filename, self.output)
                self.assertNotIn("NoLog", self.output)
                self.assertNotIn("probe", self.commands())
                self.assert_not_published()
                self.update_upstream(filename, original)

    def test_missing_or_symlinked_input_stops_before_probe(self):
        name = "GuangdongIPTV_rtp_all.m3u"
        self.git(self.base, "rm", name)
        self.git(self.base, "commit", "-m", "remove playlist")
        self.assertNotEqual(self.run_update().returncode, 0, self.output)
        (self.base / name).symlink_to("iptv.m3u")
        self.git(self.base, "add", name)
        self.git(self.base, "commit", "-m", "symlink playlist")
        self.assertNotEqual(self.run_update().returncode, 0, self.output)
        self.assertIn("普通数据文件", self.output)
        self.assertNotIn("probe", self.commands())
        self.assert_not_published()

    def test_unsafe_epg_is_never_imported_in_either_mode(self):
        now = datetime.now(timezone.utc)
        for title in ("<password>NoLog</password>", "Authorization: NoLog",
                      "https://example.invalid/?token=NoLog"):
            with self.subTest(title=title):
                self.update_upstream(content=xmltv(now, now + timedelta(hours=2), title=title))
                self.assertNotEqual(self.run_update("--epg-only").returncode, 0, self.output)
                self.assertNotIn("NoLog", self.output)
                self.assert_not_published()
        self.assertEqual(self.run_update().returncode, 0, self.output)
        self.assertNotIn("NoLog", self.output)
        self.assertIn("告警", self.output)
        self.assertIn("probe", self.commands())
        self.assertEqual((self.repo / "epg.xml").read_text(), self.old_epg)
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), self.initial_head)

    def test_dirty_or_staged_worktree_stops_before_fetch(self):
        (self.repo / "README.md").write_text("unfinished edit\n")
        for staged in (False, True):
            with self.subTest(staged=staged):
                if staged:
                    self.git(self.repo, "add", "README.md")
                self.log.write_text("")
                self.assertNotEqual(self.run_update("--epg-only").returncode, 0, self.output)
                self.assertFalse(any(line.startswith("git fetch ") for line in self.commands()))
                self.assert_not_published()

    def test_failed_epg_push_is_retried_without_a_duplicate_commit(self):
        self.update_upstream()
        self.assertNotEqual(self.run_update("--epg-only", FAIL_PUSH="1").returncode, 0, self.output)
        head = self.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), self.initial_head)
        self.assertEqual(self.run_update("--epg-only").returncode, 0, self.output)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), head)

    def test_shared_lock_prevents_both_modes_from_starting(self):
        import fcntl
        with (self.repo / ".git" / "iptv-update.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for args in ((), ("--epg-only",)):
                with self.subTest(args=args):
                    self.log.write_text("")
                    self.assertNotEqual(self.run_update(*args).returncode, 0, self.output)
                    self.assertFalse(any(line.startswith("git fetch ") for line in self.commands()))
                    self.assert_not_published()

    def test_help_runs_before_repository_access(self):
        self.assertEqual(self.run_update("--help", IPTV_REPO_DIR="/missing/iptv-repo").returncode, 0, self.output)
        self.assertEqual(self.commands(), [])

    def test_directory_options_are_rejected_before_git_or_probe(self):
        for args in (("--repo", "/tmp/other"), ("--repo=/tmp/other",),
                     ("--output-dir", "/tmp/other"), ("--output-dir=/tmp/other",)):
            with self.subTest(args=args):
                self.assertEqual(self.run_update(*args).returncode, 2, self.output)
                self.assertIn("IPTV_WORK_DIR", self.output)
                self.assertEqual(self.commands(), [])

    def test_abbreviated_directory_options_cannot_redirect_detector_outputs(self):
        other = self.root / "other-results"
        other.mkdir()
        self.assertEqual(self.run_update("--output", str(other)).returncode, 0, self.output)
        self.assertEqual(list(other.iterdir()), [])
        self.assertTrue((self.work / "result.m3u").exists())

    def test_check_epg_is_read_only_and_reports_expiration(self):
        now = datetime.now(timezone.utc)
        for hours, expected, message in ((-1, 1, "已过期"), (4, 1, "即将过期"), (20, 0, "正常")):
            with self.subTest(hours=hours):
                path = self.repo / "epg.xml"
                path.write_text(xmltv(now - timedelta(hours=2), now + timedelta(hours=hours)))
                before = path.stat().st_mtime_ns
                self.assertEqual(self.run_update("--check-epg").returncode, expected, self.output)
                self.assertIn(message, self.output)
                self.assertEqual(before, path.stat().st_mtime_ns)
                self.assertFalse(self.work.exists())
                self.assertEqual(self.commands(), [])
        self.assertEqual(self.run_update("--check-epg", "--rescan").returncode, 2)
        self.assertEqual(self.run_update("--check-epg", "--epg-only").returncode, 2)

    def test_restart_disabled_by_default_and_invalid_setting_fails_early(self):
        self.run_env.pop("IPTV_RESTART", None)
        self.assertEqual(self.run_update(IPTV_RESTART="typo").returncode, 2)
        self.assertEqual(self.commands(), [])
        self.update_upstream()
        self.assertEqual(self.run_update().returncode, 0, self.output)
        self.assertNotIn("ssh", self.commands())
        self.assertIn("跳过 rtp2httpd", self.output)

    def test_ssh_failure_after_publish_warns_once_without_failing_update(self):
        self.update_upstream()
        with (self.bin / "ssh").open("a") as script:
            script.write("raise SystemExit(255)\n")
        self.assertEqual(self.run_update(IPTV_RESTART="always").returncode, 0, self.output)
        self.assertIn("无法确认 rtp2httpd 重启成功", self.output)
        self.assertEqual(self.commands().count("ssh"), 1)
        self.assertNotEqual(self.git(self.origin, "rev-parse", "master"), self.initial_head)
        self.assertEqual(self.git(self.origin, "rev-parse", "master"), self.git(self.repo, "rev-parse", "HEAD"))


if __name__ == "__main__":
    unittest.main()
