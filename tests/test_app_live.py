"""实时转录的会话管理（voicenote/live.py）：开始、监控、结束、放弃、恢复。
用假的启动器 / 时钟 / 编码器 / 转录队列，不需要 ffmpeg 和麦克风。真实 ffmpeg 的混音另有一个（没有 ffmpeg 时跳过的）测试。"""
import array
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

import helpers as h
from voicenote import activity, live
from voicenote import live_capture as lc

DEVS = ["MacBook Air麦克风", "BlackHole 2ch"]


def pcm(seconds, level=8000):
    return array.array("h", [level] * int(16000 * seconds)).tobytes()


class FakeProc:
    def __init__(self, pid, argv):
        self.pid, self.argv, self.code, self.sent = pid, argv, None, []

    def poll(self):
        return self.code

    def send_signal(self, sig):
        self.sent.append(sig)
        if sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
            self.code = 0


class FakeLauncher:
    """启动的“录音进程”：立刻往输出文件写一点 PCM（可以设成不写，或者立刻退出）"""

    def __init__(self):
        self.procs, self.argvs = [], []
        self.first_bytes = pcm(1.0)
        self.exit_at_start = {}       # 进程名（mic / system / caffeinate）-> 退出码
        self.silent = set()           # 这些进程不写数据
        self.no_caffeinate = False

    def start(self, argv, log_path=None):
        self.argvs.append(argv)
        proc = FakeProc(5000 + len(self.procs), argv)
        self.procs.append(proc)
        if argv[0] == "caffeinate":
            if self.no_caffeinate:
                raise lc.CaptureError("没有 caffeinate")
            return proc
        name = "system" if argv[-1].endswith("system.pcm") or (len(argv) == 2 and argv[1].endswith("system.pcm")) else "mic"
        out = Path(argv[1] if argv[0].endswith("vn-syscapture") else argv[-1])
        if name in self.exit_at_start:
            proc.code = self.exit_at_start[name]
            if log_path:
                Path(log_path).write_text("vn-syscapture: 没有权限\n")
            return proc
        if name not in self.silent:
            out.write_bytes(self.first_bytes)
        return proc


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class LiveCase(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=False)
        self.clock = Clock()
        self.launcher = FakeLauncher()
        self.encodes, self.submitted, self.holds = [], [], []
        self.free = 50e9
        self.probe_override = None
        self.encode_error = None
        self.submit_error = None
        self.deps = live.Deps(launcher=self.launcher, clock=self.clock, sleep=self.clock.sleep, threads=False,
                              devices=lambda: list(DEVS), ensure_syscapture=lambda cfg: "/bin/vn-syscapture",
                              encode=self.fake_encode, probe=self.fake_probe, submit=self.fake_submit,
                              hold=lambda: self.holds.append("hold"), release=lambda: self.holds.append("release"),
                              disk_free=lambda path: self.free, server_pid=lambda: os.getpid())
        self.m = live.Manager(self.deps)

    # ---- 假的外部依赖
    def fake_encode(self, inputs, out):
        if self.encode_error:
            raise lc.CaptureError(self.encode_error)
        self.encodes.append([(Path(p).name, d) for p, d in inputs])
        Path(out).write_bytes(b"M4A" * 100)
        self.last_expected = max(d / 1000 + lc.pcm_seconds(p) for p, d in inputs)

    def fake_probe(self, path):
        return self.probe_override if self.probe_override is not None else self.last_expected

    def fake_submit(self, items, **kw):
        if self.submit_error:
            raise RuntimeError(self.submit_error)
        self.submitted.append((items, kw))
        return [{"id": 7}]

    # ---- 小工具
    def start(self, **kw):
        body = {"mic": "default", "system": None, "language": "zh"}
        body.update(kw)
        return self.m.start(self.cfg, body)["session"]

    def sess_dir(self, sid):
        return self.tmp / "live" / sid

    def meta(self, sid):
        return live.read_meta(self.sess_dir(sid))

    def errors(self):
        return [i for i in activity.recent(self.cfg, 50) if i.get("level") == "error"]


class ParamsTest(LiveCase):
    def test_defaults_and_cleaning(self):
        p = live.validate_params(self.cfg, {"mic": "default", "title": "  周会 / 季度 ", "num_speakers": 3})
        self.assertEqual((p["language"], p["num_speakers"], p["mic"]), (self.cfg["language"], 3, "default"))
        self.assertNotIn("/", p["title"])

    def test_bad_values(self):
        for body in ({"language": "zh; ls"}, {"language": 5}, {"num_speakers": 0.5}, {"num_speakers": 21}, {"num_speakers": True},
                     {"title": 5}, "nope", None):
            with self.assertRaises(live.LiveError, msg=repr(body)):
                live.validate_params(self.cfg, body)

    def test_title_length_is_limited(self):
        self.assertLessEqual(len(live.validate_params(self.cfg, {"title": "长" * 500})["title"]), 60)


class SessionDirTest(LiveCase):
    def test_only_our_own_sid_format(self):
        ok = "20261202-103000-ab12"
        self.assertEqual(live.session_dir(self.cfg, ok).name, ok)
        for bad in ("../x", "..", "20261202-103000-AB12", "20261202-103000-ab123", "x", "", None, 5,
                    "20261202-103000-ab12/../../etc", "20261202-103000-ab12\n"):
            with self.assertRaises(live.LiveError, msg=repr(bad)):
                live.session_dir(self.cfg, bad)

    def test_symlink_pointing_outside_is_refused(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.tmp / "live").mkdir()
        (self.tmp / "live" / "20261202-103000-ab12").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(live.LiveError):
            live.session_dir(self.cfg, "20261202-103000-ab12")

    def test_sid_shape(self):
        sid = live.new_sid(1_800_000_000.0)
        self.assertTrue(live.SID_RE.match(sid), sid)
        self.assertNotEqual(live.new_sid(1.0), live.new_sid(1.0))


class StartTest(LiveCase):
    def test_start_records_pids_and_holds_the_queue(self):
        s = self.start(mic="default", system="screencapturekit")
        self.assertEqual(s["state"], "recording")
        self.assertEqual(sorted(s["sources"]), ["mic", "system"])
        meta = self.meta(s["sid"])
        self.assertEqual(meta["state"], "recording")
        self.assertTrue(all(meta["sources"][n]["pid"] for n in ("mic", "system")))
        self.assertEqual(meta["server_pid"], os.getpid())
        self.assertTrue(meta["caffeinate"]["pid"])
        self.assertEqual(self.holds, ["hold"])
        self.assertEqual(self.launcher.argvs[1][0], "/bin/vn-syscapture")   # 系统声音用我们的小程序

    def test_caffeinate_failure_does_not_stop_recording(self):
        self.launcher.no_caffeinate = True
        self.assertEqual(self.start()["state"], "recording")

    def test_second_start_is_refused_and_launches_nothing(self):
        self.start()
        n = len(self.launcher.argvs)
        with self.assertRaises(live.Busy):
            self.start()
        self.assertEqual(len(self.launcher.argvs), n)

    def test_concurrent_starts_only_one_wins(self):
        results = []

        def go():
            try:
                self.start()
                results.append("ok")
            except live.LiveError as e:
                results.append(type(e).__name__)
        ts = [threading.Thread(target=go) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("Busy"), 5)
        self.assertEqual(len([d for d in (self.tmp / "live").iterdir()]), 1)

    def test_needs_a_source_and_known_devices_and_nothing_is_created(self):
        for kw in ({"mic": None, "system": None}, {"mic": "evil"}, {"mic": None, "system": "device:nope"}, {"system": "sck"}):
            with self.assertRaises(live.LiveError, msg=repr(kw)):
                self.start(**kw)
        self.assertEqual(self.launcher.argvs, [])
        self.assertEqual(list((self.tmp / "live").iterdir()), [])
        self.assertEqual(self.holds, [])

    def test_low_disk_space_refuses(self):
        self.free = 0.5e9
        with self.assertRaises(live.LiveError) as cm:
            self.start()
        self.assertIn("磁盘", str(cm.exception))
        self.assertEqual(self.launcher.argvs, [])

    def test_a_process_that_dies_at_start_fails_the_whole_start_and_cleans_up(self):
        self.launcher.exit_at_start["system"] = 4
        with self.assertRaises(live.LiveError) as cm:
            self.start(mic="default", system="screencapturekit")
        self.assertIn("屏幕与系统录音", str(cm.exception))             # 退出码 4 的说明
        for proc in self.launcher.procs:
            self.assertIsNotNone(proc.poll(), "启动失败后不能留下录音进程")
        self.assertEqual(self.holds, [])                                # 队列没有被卡住
        self.assertEqual(self.errors()[0]["op"], "实时转录：开始失败")
        self.start(mic="default")                                       # 之后可以重新开始
        states = sorted(live.read_meta(d)["state"] for d in (self.tmp / "live").iterdir())   # 假时钟不走，编号顺序是随机的：不依赖顺序
        self.assertEqual(states, ["failed", "recording"])

    def test_no_data_in_time_fails_and_names_the_source(self):
        self.launcher.silent.add("system")
        with self.assertRaises(live.LiveError) as cm:
            self.start(mic="default", system="screencapturekit")
        self.assertIn("电脑声音", str(cm.exception))
        self.assertTrue(all(p.poll() is not None for p in self.launcher.procs))

    def test_first_data_times_are_recorded_per_source(self):
        s = self.start(mic="default", system="screencapturekit")
        meta = self.meta(s["sid"])
        for n in ("mic", "system"):
            self.assertIsNotNone(meta["sources"][n]["first_data"])


class TickTest(LiveCase):
    def tick(self, sid, n=1, advance=1.0):
        sess = self.m._active[sid]
        for _ in range(n):
            self.clock.t += advance
            self.m.tick(self.cfg, sess)
        return self.m.summary(self.cfg, sess=sess)["session"]

    def test_healthy_session_has_no_warnings(self):
        s = self.start()
        self.assertEqual(self.tick(s["sid"], 3)["warnings"], [])

    def test_dead_process_warning_and_log(self):
        s = self.start(mic="default", system="screencapturekit")
        self.launcher.procs[1].code = 1     # system 进程挂了（procs[0] 是 mic）
        out = self.tick(s["sid"])
        self.assertTrue(any("电脑声音" in w and "停止" in w for w in out["warnings"]), out["warnings"])
        self.assertEqual(self.meta(s["sid"])["sources"]["system"]["exit"], 1)
        self.assertEqual(sum(1 for e in self.errors() if e["op"] == "实时转录：录音进程停了"), 1)
        self.tick(s["sid"], 3)
        self.assertEqual(sum(1 for e in self.errors() if e["op"] == "实时转录：录音进程停了"), 1)   # 只记一次

    def test_no_new_data_warning(self):
        s = self.start()
        out = self.tick(s["sid"], 6)       # 进程活着，但文件一直没变大
        self.assertTrue(any("没有收到声音数据" in w for w in out["warnings"]), out["warnings"])

    def test_growth_clears_the_no_data_warning(self):
        s = self.start()
        self.tick(s["sid"], 6)
        with open(self.sess_dir(s["sid"]) / "mic.pcm", "ab") as f:
            f.write(pcm(1))
        out = self.tick(s["sid"], 1)
        self.assertFalse(any("没有收到" in w for w in out["warnings"]))

    def test_quiet_source_warning(self):
        self.launcher.first_bytes = pcm(1, level=0)
        s = self.start()
        for _ in range(12):
            with open(self.sess_dir(s["sid"]) / "mic.pcm", "ab") as f:
                f.write(pcm(1, level=0))
            out = self.tick(s["sid"], 1)
        self.assertTrue(any("没有声音" in w for w in out["warnings"]), out["warnings"])

    def test_max_hours_stops_and_saves(self):
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=False, live_max_hours=1)
        s = self.start()
        self.clock.t += 3600
        self.m.tick(self.cfg, self.m._active[s["sid"]])
        self.assertEqual(self.meta(s["sid"])["state"], "done")
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(self.m._active, {})

    def test_low_disk_while_recording_stops_and_saves(self):
        s = self.start()
        self.free = 0.1e9
        self.m.tick(self.cfg, self.m._active[s["sid"]])
        self.assertEqual(self.meta(s["sid"])["state"], "done")

    def test_summary_shows_seconds_and_level(self):
        s = self.start()
        with open(self.sess_dir(s["sid"]) / "mic.pcm", "ab") as f:
            f.write(pcm(2, level=16384))
        out = self.m.summary(self.cfg, s["sid"])["session"]
        self.assertAlmostEqual(out["sources"]["mic"]["seconds"], 3.0, places=1)
        self.assertAlmostEqual(out["sources"]["mic"]["level"], 0.5, places=2)
        self.assertTrue(out["sources"]["mic"]["alive"])


class StopTest(LiveCase):
    def record(self, seconds=3.0, **kw):
        s = self.start(**kw)
        d = self.sess_dir(s["sid"])
        for name in ("mic", "system"):
            if (d / f"{name}.pcm").exists():
                with open(d / f"{name}.pcm", "ab") as f:
                    f.write(pcm(seconds - 1))
        return s

    def test_stop_saves_an_m4a_with_the_start_time_and_queues_it(self):
        s = self.record(3, title="周会")
        self.clock.t += 3
        res = self.m.stop(self.cfg, s["sid"])
        dest = Path(res["path"])
        self.assertEqual(dest.parent, self.tmp / "up")
        self.assertEqual(dest.name, "周会.m4a")
        self.assertTrue(dest.is_file())
        self.assertEqual(int(dest.stat().st_mtime), int(self.clock.t - 3))     # 录音时间 = 开始录音的时间
        self.assertEqual(list((self.tmp / "up").glob(".*")), [])                 # 没有遗留的 .part
        items, kw = self.submitted[0]
        self.assertEqual((items[0]["title"], items[0]["path"], kw["language"]), ("周会", str(dest), "zh"))
        self.assertEqual(res["job_id"], 7)
        self.assertEqual(self.holds, ["hold", "release"])
        self.assertEqual(self.meta(s["sid"])["state"], "done")
        self.assertEqual(self.m._active, {})

    def test_pcm_is_deleted_only_after_the_m4a_is_in_place(self):
        s = self.record()
        d = self.sess_dir(s["sid"])
        seen = {}
        orig = self.deps.probe

        def probe(path):
            seen["pcm_still_there"] = (d / "mic.pcm").exists()
            return orig(path)
        self.deps.probe = probe
        self.m.stop(self.cfg, s["sid"])
        self.assertTrue(seen["pcm_still_there"])
        self.assertFalse((d / "mic.pcm").exists())

    def test_processes_are_stopped_with_sigint_first(self):
        s = self.record(mic="default", system="screencapturekit")
        self.m.stop(self.cfg, s["sid"])
        for proc in self.launcher.procs:
            self.assertEqual(proc.sent[0], signal.SIGINT)
            self.assertIsNotNone(proc.poll())

    def test_two_sources_are_aligned_by_first_data_time(self):
        s = self.start(mic="default", system="screencapturekit")
        d = self.sess_dir(s["sid"])
        meta = self.meta(s["sid"])
        meta["sources"]["system"]["first_data"] = meta["sources"]["mic"]["first_data"] + 0.3      # 电脑声音晚 0.3 秒出第一帧
        live.write_meta(d, meta)
        self.m._active[s["sid"]].meta["sources"]["system"]["first_data"] = meta["sources"]["system"]["first_data"]
        self.m.stop(self.cfg, s["sid"])
        self.assertEqual(self.encodes[0], [("mic.pcm", 0.0), ("system.pcm", 300.0)])

    def test_encode_failure_keeps_the_pcm_and_can_be_retried(self):
        s = self.record()
        d = self.sess_dir(s["sid"])
        self.encode_error = "ffmpeg 坏了"
        with self.assertRaises(live.LiveError) as cm:
            self.m.stop(self.cfg, s["sid"])
        self.assertIn("ffmpeg 坏了", str(cm.exception))
        self.assertTrue((d / "mic.pcm").exists())
        self.assertGreater((d / "mic.pcm").stat().st_size, 60000)
        self.assertEqual(self.meta(s["sid"])["state"], "failed")
        self.assertEqual(self.submitted, [])
        self.assertEqual(self.holds, ["hold", "release"])           # 队列不会被卡住
        self.assertEqual(list((self.tmp / "up").glob("*")) if (self.tmp / "up").exists() else [], [])
        self.assertEqual(self.errors()[0]["op"], "实时转录：结束失败")
        self.encode_error = None                                    # 修好之后再点“结束”
        res = self.m.stop(self.cfg, s["sid"])
        self.assertTrue(Path(res["path"]).is_file())
        self.assertFalse((d / "mic.pcm").exists())
        self.assertEqual(self.meta(s["sid"])["state"], "done")
        self.assertEqual(self.holds, ["hold", "release"])           # 重试不会再 release 一次

    def test_duration_mismatch_saves_nothing_and_keeps_the_pcm(self):
        s = self.record(5)
        self.probe_override = 2.0          # 编码出来只有 2 秒，PCM 有 5 秒
        with self.assertRaises(live.LiveError) as cm:
            self.m.stop(self.cfg, s["sid"])
        self.assertIn("对不上", str(cm.exception))
        self.assertTrue((self.sess_dir(s["sid"]) / "mic.pcm").exists())
        self.assertEqual(list((self.tmp / "up").glob("*")), [])
        self.assertEqual(list((self.tmp / "up").glob(".*")), [])
        self.assertEqual(self.submitted, [])

    def test_tiny_recording_is_not_saved_but_not_deleted(self):
        self.launcher.first_bytes = pcm(0.2)
        s = self.start()
        with self.assertRaises(live.LiveError) as cm:
            self.m.stop(self.cfg, s["sid"])
        self.assertIn("没有录到", str(cm.exception))
        self.assertTrue((self.sess_dir(s["sid"]) / "mic.pcm").exists())

    def test_queue_failure_does_not_lose_the_recording(self):
        s = self.record()
        self.submit_error = "队列坏了"
        res = self.m.stop(self.cfg, s["sid"])
        self.assertTrue(Path(res["path"]).is_file())
        self.assertIn("队列坏了", res["note"])
        self.assertEqual(self.meta(s["sid"])["state"], "done")

    def test_keep_pcm_option_keeps_the_raw_audio_after_saving(self):
        """调试 / 测对齐用：live_keep_pcm 打开时，保存成功后 PCM 也留着；默认（上面的测试）是删掉"""
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=False, live_keep_pcm=True)
        s = self.record()
        d = self.sess_dir(s["sid"])
        self.m.stop(self.cfg, s["sid"])
        self.assertTrue((d / "mic.pcm").exists())
        self.assertEqual(self.meta(s["sid"])["state"], "done")

    def test_auto_transcribe_off_only_saves(self):
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=False, live_auto_transcribe=False)
        s = self.record()
        res = self.m.stop(self.cfg, s["sid"])
        self.assertTrue(Path(res["path"]).is_file())
        self.assertEqual(self.submitted, [])
        self.assertIsNone(res["job_id"])

    def test_stop_twice_and_unknown(self):
        s = self.record()
        self.m.stop(self.cfg, s["sid"])
        with self.assertRaises(live.LiveError) as cm:
            self.m.stop(self.cfg, s["sid"])
        self.assertIn("保存", str(cm.exception))
        self.assertEqual(len(self.encodes), 1)
        with self.assertRaises(live.LiveError):
            self.m.stop(self.cfg, "20261202-103000-ab12")

    def test_concurrent_stops_only_one_saves(self):
        s = self.record()
        results = []

        def go():
            try:
                self.m.stop(self.cfg, s["sid"])
                results.append("ok")
            except live.LiveError:
                results.append("err")
        ts = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(len(self.encodes), 1)
        self.assertEqual(len(self.submitted), 1)

    def test_name_clash_gets_a_number_and_never_overwrites(self):
        (self.tmp / "up").mkdir()
        (self.tmp / "up" / "周会.m4a").write_bytes("我的上传".encode())
        s = self.record(title="周会")
        res = self.m.stop(self.cfg, s["sid"])
        self.assertEqual(Path(res["path"]).name, "周会 (2).m4a")
        self.assertEqual((self.tmp / "up" / "周会.m4a").read_bytes(), "我的上传".encode())

    def test_default_title(self):
        s = self.record()
        self.assertTrue(s["title"].startswith("实时 "), s["title"])
        res = self.m.stop(self.cfg, s["sid"])
        self.assertTrue(Path(res["path"]).name.startswith("实时 "))

    def test_file_name_cannot_escape_the_upload_dir(self):
        s = self.record(title="../../evil")
        res = self.m.stop(self.cfg, s["sid"])
        self.assertEqual(Path(res["path"]).parent, self.tmp / "up")
        self.assertFalse((self.tmp / "evil.m4a").exists())

    def test_activity_log_has_the_summary(self):
        s = self.record(title="周会")
        self.m.stop(self.cfg, s["sid"])
        ops = [i["op"] for i in activity.recent(self.cfg, 20)]
        self.assertIn("实时转录：开始", ops)
        self.assertIn("实时转录：结束", ops)


class DiscardTest(LiveCase):
    def test_needs_confirm_and_deletes_only_this_sessions_pcm(self):
        (self.tmp / "up").mkdir()
        keep = self.tmp / "up" / "别的录音.m4a"
        keep.write_bytes(b"x")
        s = self.start(mic="default", system="screencapturekit")
        d = self.sess_dir(s["sid"])
        for bad in (False, None, "yes", 1):
            with self.assertRaises(live.LiveError):
                self.m.discard(self.cfg, s["sid"], confirm=bad)
        self.assertTrue((d / "mic.pcm").exists())
        self.assertEqual(self.launcher.procs[0].sent, [])
        self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertEqual(sorted(p.name for p in d.glob("*.pcm")), [])
        self.assertTrue((d / "meta.json").exists())
        self.assertEqual(self.meta(s["sid"])["state"], "discarded")
        self.assertTrue(all(p.poll() is not None for p in self.launcher.procs))
        self.assertTrue(keep.exists())
        self.assertEqual(self.holds, ["hold", "release"])
        self.assertEqual(self.m._active, {})

    def test_saved_recording_cannot_be_discarded(self):
        s = self.start()
        self.m.stop(self.cfg, s["sid"])
        with self.assertRaises(live.LiveError) as cm:
            self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertIn("已经保存", str(cm.exception))

    def test_failed_session_can_be_discarded(self):
        s = self.start()
        self.encode_error = "x"
        with self.assertRaises(live.LiveError):
            self.m.stop(self.cfg, s["sid"])
        self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertEqual(self.meta(s["sid"])["state"], "discarded")

    def test_can_start_again_after_discard(self):
        s = self.start()
        self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertEqual(self.start()["state"], "recording")


class RecoverTest(LiveCase):
    def crash(self, **kw):
        """开始录音，然后“服务器崩溃”：丢掉内存里的状态，meta 和 PCM 留在磁盘上"""
        s = self.start(**kw)
        meta = self.meta(s["sid"])
        self.m = live.Manager(self.deps)
        return s, meta

    def test_leftover_processes_are_killed_only_if_the_command_matches(self):
        s, meta = self.crash(mic="default", system="screencapturekit")
        killed = []
        mic_pid, sys_pid = meta["sources"]["mic"]["pid"], meta["sources"]["system"]["pid"]
        self.deps.same_command = lambda pid, argv: pid == mic_pid            # system 的 pid 被别的程序复用了
        self.deps.kill_pid = lambda pid, sleep=None, wait=3: killed.append(pid)
        self.deps.process_cmdline = lambda pid: ""
        self.assertEqual(self.m.recover(self.cfg), [s["sid"]])
        self.assertEqual(killed, [mic_pid])
        self.assertNotIn(sys_pid, killed)
        m2 = self.meta(s["sid"])
        self.assertEqual(m2["state"], "interrupted")
        self.assertIn("重启", m2["error"])
        self.assertTrue((self.sess_dir(s["sid"]) / "mic.pcm").exists())

    def test_interrupted_session_can_be_saved(self):
        s, _ = self.crash()
        self.deps.same_command = lambda pid, argv: False
        self.m.recover(self.cfg)
        self.assertEqual(self.m.summary(self.cfg, s["sid"])["session"]["state"], "interrupted")
        res = self.m.stop(self.cfg, s["sid"])
        self.assertTrue(Path(res["path"]).is_file())
        self.assertEqual(self.meta(s["sid"])["state"], "done")

    def test_interrupted_session_can_be_discarded(self):
        s, _ = self.crash()
        self.deps.same_command = lambda pid, argv: False
        self.m.recover(self.cfg)
        self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertEqual(self.meta(s["sid"])["state"], "discarded")

    def test_another_live_voicenote_keeps_its_session(self):
        """别的 VoiceNote 服务器还活着：pid 对得上，并且进程启动时间和会话里记的一样"""
        s, meta = self.crash()
        meta["server_pid"] = 99999
        meta["server_started"] = "Wed Dec  2 10:00:00 2026"
        live.write_meta(self.sess_dir(s["sid"]), meta)
        self.deps.process_started = lambda pid: "Wed Dec  2 10:00:00 2026"
        killed = []
        self.deps.kill_pid = lambda pid, **kw: killed.append(pid)
        self.assertEqual(self.m.recover(self.cfg), [])
        self.assertEqual(killed, [])
        self.assertEqual(self.meta(s["sid"])["state"], "recording")

    def test_a_reused_pid_does_not_make_us_skip_a_dead_session(self):
        """pid 被别的程序占了（启动时间不同）：会话不属于任何活着的 VoiceNote，要接管"""
        s, meta = self.crash()
        meta["server_pid"] = 99999
        meta["server_started"] = "Wed Dec  2 10:00:00 2026"
        live.write_meta(self.sess_dir(s["sid"]), meta)
        self.deps.process_started = lambda pid: "Wed Dec  2 11:30:00 2026"
        self.deps.same_command = lambda pid, argv: False
        self.assertEqual(self.m.recover(self.cfg), [s["sid"]])
        self.assertEqual(self.meta(s["sid"])["state"], "interrupted")

    def test_finished_and_broken_sessions_are_left_alone(self):
        s = self.start()
        self.m.stop(self.cfg, s["sid"])
        bad = self.tmp / "live" / "20261202-000000-0000"
        bad.mkdir()
        (bad / "meta.json").write_text("{坏的")
        (self.tmp / "live" / "notasession").mkdir()
        self.assertEqual(live.Manager(self.deps).recover(self.cfg), [])
        self.assertEqual(self.meta(s["sid"])["state"], "done")

    def test_no_live_dir_is_fine(self):
        self.assertEqual(live.Manager(self.deps).recover(self.cfg), [])


class SummaryTest(LiveCase):
    def test_nothing_recorded_yet(self):
        self.assertEqual(self.m.summary(self.cfg), {"session": None})

    def test_latest_finished_session_is_reported(self):
        s = self.start(title="周会")
        self.m.stop(self.cfg, s["sid"])
        out = self.m.summary(self.cfg)["session"]
        self.assertEqual((out["sid"], out["state"], out["title"]), (s["sid"], "done", "周会"))
        self.assertTrue(out["result"]["path"].endswith("周会.m4a"))

    def test_a_start_that_failed_is_not_shown_as_the_latest_session(self):
        self.launcher.exit_at_start["mic"] = 1
        with self.assertRaises(live.LiveError):
            self.start()
        self.assertEqual(self.m.summary(self.cfg), {"session": None})
        d = next((self.tmp / "live").iterdir())
        self.assertTrue(live.read_meta(d)["start_failed"])             # 但留着，排查用
        self.launcher.exit_at_start.clear()
        s = self.start()
        self.m.stop(self.cfg, s["sid"])
        self.assertEqual(self.m.summary(self.cfg)["session"]["sid"], s["sid"])

    def test_devices_info(self):
        info = self.m.devices_info(self.cfg)
        self.assertEqual(info["mics"], DEVS)
        ids = [x["id"] for x in info["system"]]
        self.assertEqual(ids, ["screencapturekit", "device:BlackHole 2ch"])


class ReviewFindingsTest(LiveCase):
    """独立审查（docs/realtime/review-p1.md）发现的问题，每条一个测试"""

    # ---- 必须改 1：服务器退出时录音进程不能继续录
    def test_shutdown_stops_recording_processes_keeps_pcm_and_marks_interrupted(self):
        s = self.start(mic="default", system="screencapturekit")
        d = self.sess_dir(s["sid"])
        self.m.shutdown(self.cfg)
        self.assertTrue(all(p.poll() is not None for p in self.launcher.procs), "服务器退出后不能留下录音进程")
        self.assertTrue((d / "mic.pcm").exists() and (d / "system.pcm").exists())     # PCM 一个字节都不删
        self.assertEqual(self.meta(s["sid"])["state"], "interrupted")
        self.assertEqual(self.holds, ["hold", "release"])
        self.assertEqual(self.m._active, {})
        res = self.m.stop(self.cfg, s["sid"])                                           # 下次启动后还能保存
        self.assertTrue(Path(res["path"]).is_file())

    def test_shutdown_with_nothing_recording_is_a_noop(self):
        self.m.shutdown(self.cfg)
        s = self.start()
        self.m.stop(self.cfg, s["sid"])
        self.m.shutdown(self.cfg)
        self.assertEqual(self.meta(s["sid"])["state"], "done")

    # ---- 必须改 4：重试路径的并发
    def test_retry_of_a_failed_session_is_serialised_per_sid(self):
        s = self.start()
        self.encode_error = "x"
        with self.assertRaises(live.LiveError):
            self.m.stop(self.cfg, s["sid"])
        self.encode_error = None
        enc = threading.Event()
        orig = self.deps.encode

        def slow(inputs, out):
            enc.wait(2)
            return orig(inputs, out)
        self.deps.encode = slow
        results = []

        def go():
            try:
                self.m.stop(self.cfg, s["sid"])
                results.append("ok")
            except live.LiveError as e:
                results.append("err")
        ts = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in ts]
        time.sleep(0.4)
        enc.set()
        [t.join() for t in ts]
        self.assertEqual(results.count("ok"), 1, results)
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(self.meta(s["sid"])["state"], "done")        # 没有被后来失败的请求改回 failed

    def test_a_late_failure_never_overwrites_a_saved_session(self):
        s = self.start()
        self.m.stop(self.cfg, s["sid"])
        meta = self.meta(s["sid"])
        self.assertEqual(meta["state"], "done")
        with self.assertRaises(live.LiveError):
            self.m.stop(self.cfg, s["sid"])
        self.assertEqual(self.meta(s["sid"])["state"], "done")

    # ---- 建议 1：开始阶段不能被 stop / discard 插进来
    def test_stop_and_discard_are_refused_while_the_session_is_still_starting(self):
        gate = threading.Event()
        orig = self.launcher.start

        def slow_start(argv, log_path=None):
            if argv[-1].endswith("system.pcm") or (len(argv) == 2 and argv[1].endswith("system.pcm")):
                gate.wait(3)
            return orig(argv, log_path)
        self.launcher.start = slow_start
        box = {}
        t = threading.Thread(target=lambda: box.update(s=self.start(mic="default", system="screencapturekit")))
        t.start()
        end = time.time() + 3
        while not self.m._active and time.time() < end:
            time.sleep(0.01)
        sid = next(iter(self.m._active))
        with self.assertRaises(live.LiveError) as cm:
            self.m.stop(self.cfg, sid)
        self.assertIn("正在启动", str(cm.exception))
        with self.assertRaises(live.LiveError):
            self.m.discard(self.cfg, sid, confirm=True)
        gate.set()
        t.join()
        self.assertEqual(box["s"]["state"], "recording")
        self.assertEqual(self.meta(sid)["state"], "recording")

    # ---- 建议 3：不能覆盖用户同名的文件
    def test_a_file_that_appears_with_the_same_name_during_encoding_is_not_overwritten(self):
        s = self.start(title="周会")
        up = self.tmp / "up"
        orig = self.deps.encode

        def encode_and_race(inputs, out):
            orig(inputs, out)
            (up / "周会.m4a").write_bytes("用户刚上传的".encode())        # 编码期间用户上传了同名文件
        self.deps.encode = encode_and_race
        res = self.m.stop(self.cfg, s["sid"])
        self.assertEqual((up / "周会.m4a").read_bytes(), "用户刚上传的".encode())
        self.assertEqual(Path(res["path"]).name, "周会 (2).m4a")
        self.assertTrue(Path(res["path"]).is_file())

    # ---- 建议 4：sid 只允许 ASCII
    def test_sid_rejects_unicode_digits(self):
        with self.assertRaises(live.LiveError):
            live.session_dir(self.cfg, "٢٠٢٦١٢٠٢-١٠٣٠٠٠-ab12")

    # ---- 建议 5：编号碰撞不能变成 500
    def test_sid_collision_is_retried(self):
        tokens = iter(["ab12", "ab12", "cd34"])
        orig = live.new_sid
        live.new_sid = lambda now, token=None: orig(now, next(tokens))
        try:
            self.start()
            self.m._active.clear()
            s = self.start()           # 同一秒，第一个后缀碰撞，要自动换一个
        finally:
            live.new_sid = orig
        self.assertTrue(s["sid"].endswith("cd34"), s["sid"])

    # ---- 建议 6：停不掉的进程不能当作停掉了
    def test_unkillable_process_blocks_discard_and_stop_and_keeps_the_pcm(self):
        s = self.start()
        self.deps.stop_process = lambda proc, sleep=None: "SIGKILL（仍没退出）"
        self.launcher.procs[0].code = None
        d = self.sess_dir(s["sid"])
        with self.assertRaises(live.LiveError) as cm:
            self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertIn("没停下来", str(cm.exception))
        self.assertTrue((d / "mic.pcm").exists())
        with self.assertRaises(live.LiveError):
            self.m.stop(self.cfg, s["sid"])
        self.assertTrue((d / "mic.pcm").exists())
        self.assertEqual(self.encodes, [])

    # ---- 建议 7：放弃先写状态再删文件；写不了状态就什么都不删
    def test_discard_does_not_delete_when_the_state_cannot_be_written(self):
        s = self.start()
        d = self.sess_dir(s["sid"])
        real = live.write_meta

        def broken(dd, meta):
            if meta.get("state") == "discarded":
                raise OSError("磁盘满")
            return real(dd, meta)
        live.write_meta = broken
        try:
            with self.assertRaises(Exception):
                self.m.discard(self.cfg, s["sid"], confirm=True)
        finally:
            live.write_meta = real
        self.assertTrue((d / "mic.pcm").exists())
        self.assertEqual(self.holds.count("release"), 1)           # 队列没有被卡住

    # ---- 建议 8：m4a 已经保存之后，收尾失败不能把状态改成“保存失败”
    def test_failure_after_the_m4a_is_in_place_is_not_reported_as_a_failed_save(self):
        s = self.start(title="周会")
        real = live.write_meta
        calls = {"n": 0}

        def flaky(dd, meta):
            if meta.get("state") == "done":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("磁盘满")
            return real(dd, meta)
        live.write_meta = flaky
        try:
            res = self.m.stop(self.cfg, s["sid"])
        finally:
            live.write_meta = real
        self.assertTrue(Path(res["path"]).is_file())
        self.assertEqual(len(self.submitted), 1)
        self.assertNotEqual(self.meta(s["sid"])["state"], "failed")

    # ---- 建议 9：恢复时清理遗留的 .part，并且不会重复保存
    def test_recover_removes_leftover_part_files(self):
        s = self.start()
        up = self.tmp / "up"
        up.mkdir(exist_ok=True)
        (up / ".周会.part.m4a").write_bytes(b"x")
        keep = up / "我的.m4a"
        keep.write_bytes(b"y")
        self.m = live.Manager(self.deps)
        self.deps.same_command = lambda pid, argv: False
        self.m.recover(self.cfg)
        self.assertFalse((up / ".周会.part.m4a").exists())
        self.assertTrue(keep.exists())

    # ---- 建议 10：判断“别的 VoiceNote 还活着”不能靠 cmdline 里有没有 voicenote 这几个字
    def test_a_random_process_with_voicenote_in_its_path_does_not_hide_a_dead_session(self):
        s = self.start()
        meta = self.meta(s["sid"])
        meta["server_pid"] = 99999
        meta["server_cmdline"] = "/x/.venv/bin/python /x/.venv/bin/voicenote gui --port 8778"
        live.write_meta(self.sess_dir(s["sid"]), meta)
        self.m = live.Manager(self.deps)
        self.deps.process_cmdline = lambda pid: "tail -f /Users/me/Apps/voicenote/log.txt"      # 这个 pid 被别的程序占了
        self.deps.same_command = lambda pid, argv: False
        self.assertEqual(self.m.recover(self.cfg), [s["sid"]])
        self.assertEqual(self.meta(s["sid"])["state"], "interrupted")

    # ---- 建议 2：慢的外部命令不能把页面的轮询卡住
    def test_status_polling_is_not_blocked_by_a_slow_start(self):
        gate = threading.Event()
        self.deps.ensure_syscapture = lambda cfg: (gate.wait(3), "/bin/vn-syscapture")[1]
        t = threading.Thread(target=lambda: self.start(mic="default", system="screencapturekit"))
        t.start()
        time.sleep(0.3)
        t0 = time.time()
        self.m.summary(self.cfg)
        self.assertLess(time.time() - t0, 1.0, "轮询被慢的启动步骤卡住了")
        gate.set()
        t.join()

    # ---- 建议 16：summary 里读 meta 要在锁里
    def test_summary_survives_concurrent_meta_changes(self):
        s = self.start(mic="default", system="screencapturekit")
        sess = self.m._active[s["sid"]]
        stop = threading.Event()
        errs = []

        def writer():
            i = 0
            while not stop.is_set():
                with sess.mlock:
                    sess.meta["sources"]["mic"][f"k{i % 50}"] = i
                i += 1

        def reader():
            for _ in range(500):
                try:
                    self.m.summary(self.cfg, sess=sess)
                except RuntimeError as e:
                    errs.append(str(e))
        w = threading.Thread(target=writer)
        w.start()
        reader()
        stop.set()
        w.join()
        self.assertEqual(errs, [])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "没有 ffmpeg")
class RealFfmpegTest(h.AppTestCase):
    """真的跑一次混音：两路 PCM，系统声音晚 300 毫秒"""

    def test_mix_two_sources_with_delay(self):
        d = self.tmp / "pcm"
        d.mkdir()
        sine = array.array("h", [int(8000 * (1 if (i // 40) % 2 else -1)) for i in range(32000)])    # 2 秒方波
        (d / "mic.pcm").write_bytes(sine.tobytes())
        (d / "system.pcm").write_bytes(sine.tobytes())
        out = self.tmp / "o.m4a"
        lc.encode_mix([(d / "mic.pcm", 0), (d / "system.pcm", 300)], out)
        self.assertAlmostEqual(lc.probe_duration(out), 2.3, delta=0.15)

    def test_single_source_and_bad_input(self):
        d = self.tmp / "pcm"
        d.mkdir()
        (d / "mic.pcm").write_bytes(pcm(1.5))
        out = self.tmp / "o.m4a"
        lc.encode_mix([(d / "mic.pcm", 0)], out)
        self.assertAlmostEqual(lc.probe_duration(out), 1.5, delta=0.15)
        with self.assertRaises(lc.CaptureError):
            lc.encode_mix([(d / "missing.pcm", 0)], self.tmp / "x.m4a")


class RealProcessTest(h.AppTestCase):
    """真的启动和停止一个子进程（不用 ffmpeg）"""

    def test_launcher_and_stop(self):
        log = self.tmp / "p.log"
        proc = lc.Launcher().start([sys.executable, "-c", "import sys,time; print('hi', file=sys.stderr, flush=True); time.sleep(60)"], log)
        try:
            self.assertIsNone(proc.poll())
            self.assertTrue(lc.same_command(proc.pid, [sys.executable, "-c", "import sys,time; print('hi', file=sys.stderr, flush=True); time.sleep(60)"]))
            self.assertFalse(lc.same_command(proc.pid, [sys.executable, "-c", "other"]))
            for _ in range(100):                       # 等 Python 起来并打印出第一行
                if "hi" in log.read_text():
                    break
                time.sleep(0.05)
            how = lc.stop_process(proc)
            self.assertIn(how, ("SIGINT", "SIGTERM"))
            self.assertIsNotNone(proc.poll())
            self.assertIn("hi", log.read_text())
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_missing_program_is_a_readable_error(self):
        with self.assertRaises(lc.CaptureError):
            lc.Launcher().start(["/nonexistent/vn-nothing"], None)


class RealServerShutdownTest(h.AppTestCase):
    """审查必须改 1：真的启动一个 VoiceNote 服务器进程，开始一段“录音”（录音进程是一个往文件里写数据的 python 子进程），
    然后终止服务器——录音进程不能继续录。用真实的进程、真实的信号。"""

    FEEDER = """\
import sys, time
f = open(sys.argv[1], "ab")
while True:
    f.write(b"\\x10\\x20" * 8000)
    f.flush()
    time.sleep(0.2)
"""

    BOOT = """\
import sys
sys.path.insert(0, {root!r})
from voicenote import gui, live, live_capture as lc

class L(lc.Launcher):
    def start(self, argv, log_path=None):
        if argv[0] == "caffeinate":
            return super().start([sys.executable, "-c", "import time; time.sleep(600)"], None)
        if "voicenote.live_worker" in argv:        # 识别进程：用一个只睡觉的进程代替（否则 argv[1] 是 "-m"，会在当前目录写出一个叫 -m 的文件）
            return super().start([sys.executable, "-c", "import time; time.sleep(600)"], None)
        out = argv[-1] if argv[0] == "ffmpeg" else argv[1]
        return super().start([sys.executable, {feeder!r}, out], log_path)

gui.LIVE = live.Manager(live.Deps(launcher=L(), devices=lambda: ["麦克风"], ensure_syscapture=lambda c: "/bin/x", startup_wait=10.0))
gui.serve(port={port}, open_browser=False)
"""

    def start_server(self, port):
        import json
        import subprocess
        cfgdir = self.tmp / "srv"
        cfgdir.mkdir()
        conf = {"output_dir": str(self.tmp / "out"), "db_path": str(self.tmp / "db.sqlite"), "learning_dir": str(self.tmp / "learning"),
                "upload_dir": str(self.tmp / "up"), "log_dir": str(self.tmp / "logs"), "backup_dir": str(self.tmp / "backups"),
                "live_dir": str(self.tmp / "live"), "watch_dir": str(self.tmp / "memos")}
        (cfgdir / "config.json").write_text(json.dumps(conf))
        feeder = self.tmp / "feeder.py"
        feeder.write_text(self.FEEDER)
        boot = self.tmp / "boot.py"
        boot.write_text(self.BOOT.format(root=str(Path(__file__).resolve().parents[1]), feeder=str(feeder), port=port), encoding="utf-8")
        env = dict(os.environ, VOICENOTE_CONFIG=str(cfgdir / "config.json"))
        proc = subprocess.Popen([sys.executable, str(boot)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                import http.client
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request("GET", "/api/state", headers={"Host": f"127.0.0.1:{port}"})
                ok = c.getresponse().status == 200
                c.close()
                if ok:
                    return proc
            except OSError:
                time.sleep(0.1)
        proc.kill()
        raise AssertionError("服务器没起来：" + proc.stderr.read().decode()[-800:])

    def api(self, port, method, path, body=None):
        import http.client
        import json
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"Host": f"127.0.0.1:{port}", "X-Requested-With": "voicenote", "Content-Type": "application/json"})
        try:
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    def free_port(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def feeders(self):
        p = subprocess.run(["pgrep", "-f", str(self.tmp / "feeder.py")], capture_output=True, text=True)
        return [x for x in p.stdout.split() if x]

    def run_case(self, sig):
        port = self.free_port()
        srv = self.start_server(port)
        try:
            st, r = self.api(port, "POST", "/api/live/start", {"mic": "default", "language": "zh"})
            self.assertEqual(st, 200, r)
            sid = r["session"]["sid"]
            time.sleep(1.0)
            self.assertTrue(self.feeders(), "录音进程应该在跑")
            srv.send_signal(sig)
            srv.wait(timeout=30)
            for _ in range(50):                        # 给它一点时间收拾
                if not self.feeders():
                    break
                time.sleep(0.1)
            self.assertEqual(self.feeders(), [], "服务器退出后录音进程不能继续录")
            pcm = self.tmp / "live" / sid / "mic.pcm"
            size = pcm.stat().st_size
            time.sleep(0.8)
            self.assertEqual(pcm.stat().st_size, size, "PCM 不能再增长")
            self.assertGreater(size, 16000, "已录的部分一个字节都不能少")
            from voicenote import live
            self.assertEqual(live.read_meta(self.tmp / "live" / sid)["state"], "interrupted")
        finally:
            if srv.poll() is None:
                srv.kill()
            srv.stderr.close()
            subprocess.run(["pkill", "-f", str(self.tmp / "feeder.py")])

    def test_sigterm_stops_the_recording_processes(self):
        self.run_case(signal.SIGTERM)

    def test_ctrl_c_stops_the_recording_processes(self):
        self.run_case(signal.SIGINT)


if __name__ == "__main__":
    unittest.main()
