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
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"))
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
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_max_hours=1)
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

    def test_auto_transcribe_off_only_saves(self):
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_auto_transcribe=False)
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
        s, meta = self.crash()
        meta["server_pid"] = 99999
        live.write_meta(self.sess_dir(s["sid"]), meta)
        self.deps.process_cmdline = lambda pid: "/x/.venv/bin/python /x/.venv/bin/voicenote gui --port 8778"
        killed = []
        self.deps.kill_pid = lambda pid, **kw: killed.append(pid)
        self.assertEqual(self.m.recover(self.cfg), [])
        self.assertEqual(killed, [])
        self.assertEqual(self.meta(s["sid"])["state"], "recording")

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


if __name__ == "__main__":
    unittest.main()
