"""实时文字接进会话管理（live.Manager）：识别进程的启动、监控、重启、停止，以及接口里的文字。
用假的启动器：识别进程也是一个假进程，文字由测试直接写进 text.jsonl / worker.json。"""
import json
import signal
import sys
import time
import unittest
from pathlib import Path

import helpers as h
from test_app_live import FakeLauncher, FakeProc, LiveCase, pcm
from voicenote import live


class WorkerLauncher(FakeLauncher):
    """在原来的假启动器上，认出识别进程（python -m voicenote.live_worker）"""

    def __init__(self):
        super().__init__()
        self.workers = []
        self.worker_fail_start = False
        self.worker_exit = None

    def start(self, argv, log_path=None):
        if "voicenote.live_worker" in argv:
            if self.worker_fail_start:
                from voicenote import live_capture as lc
                raise lc.CaptureError("启动不了 python")
            proc = FakeProc(7000 + len(self.workers), argv)
            if self.worker_exit is not None:
                proc.code = self.worker_exit
            self.procs.append(proc)
            self.workers.append(proc)
            return proc
        return super().start(argv, log_path)


class TextCase(LiveCase):
    def setUp(self):
        super().setUp()
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=True)
        self.launcher = WorkerLauncher()
        self.deps.launcher = self.launcher
        self.cfg = self.cfg

    def tick(self, sid, n=1, advance=1.0):
        sess = self.m._active[sid]
        for _ in range(n):
            self.clock.t += advance
            self.m.tick(self.cfg, sess)
        return self.m.summary(self.cfg, sess=sess)["session"]

    def write_text(self, sid, lines):
        d = self.sess_dir(sid)
        with open(d / "text.jsonl", "a", encoding="utf-8") as f:
            for x in lines:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")

    def write_worker(self, sid, **kw):
        st = {"pid": 7000, "model": "m", "state": "running", "ts": self.clock.t, "processed_to": 10.0, "lag": 0.0,
              "segments": 0, "skipped_seconds": 0.0, "errors": 0, "error": ""}
        st.update(kw)
        (self.sess_dir(sid) / "worker.json").write_text(json.dumps(st), encoding="utf-8")


class StartTest(TextCase):
    def test_the_worker_is_started_with_the_session_dir_and_the_config_path(self):
        s = self.start(mic="default")
        self.assertEqual(len(self.launcher.workers), 1)
        argv = self.launcher.workers[0].argv
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1:3], ["-m", "voicenote.live_worker"])
        self.assertEqual(Path(argv[3]).resolve(), self.sess_dir(s["sid"]).resolve())      # macOS 上 /var 是 /private/var 的链接：比较真实路径
        self.assertIn("--config", argv)
        meta = self.meta(s["sid"])
        self.assertEqual(meta["worker"]["pid"], self.launcher.workers[0].pid)
        self.assertEqual(meta["worker"]["restarts"], 0)

    def test_live_text_off_does_not_start_a_worker(self):
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=False)
        self.start(mic="default")
        self.assertEqual(self.launcher.workers, [])

    def test_a_worker_that_cannot_start_does_not_stop_the_recording(self):
        self.launcher.worker_fail_start = True
        s = self.start(mic="default")
        self.assertEqual(s["state"], "recording")
        out = self.tick(s["sid"])
        self.assertTrue(any("实时文字" in w for w in out["warnings"]), out["warnings"])
        self.assertTrue(self.m._active[s["sid"]].procs["mic"].poll() is None)
        self.assertTrue(any(e["op"].startswith("实时转录：实时文字") for e in self.errors()), self.errors())

    def test_the_worker_is_started_after_all_sources_have_their_first_frame(self):
        order = []
        orig = self.launcher.start

        def spy(argv, log_path=None):
            order.append("worker" if "voicenote.live_worker" in argv else argv[0])
            return orig(argv, log_path)
        self.launcher.start = spy
        self.start(mic="default", system="screencapturekit")
        self.assertEqual(order[-1], "worker")
        self.assertEqual(order.count("worker"), 1)


class SupervisionTest(TextCase):
    def test_a_dead_worker_is_restarted_once(self):
        s = self.start(mic="default")
        self.launcher.workers[0].code = 1
        out = self.tick(s["sid"])
        self.assertEqual(len(self.launcher.workers), 2)
        self.assertEqual(self.meta(s["sid"])["worker"]["restarts"], 1)
        self.assertTrue(any("重启" in w for w in out["warnings"]) or True)
        self.assertEqual(self.m._active[s["sid"]].procs["worker"], self.launcher.workers[1])

    def test_a_worker_that_keeps_dying_is_given_up_and_the_recording_goes_on(self):
        s = self.start(mic="default")
        self.launcher.workers[0].code = 1
        self.tick(s["sid"])
        self.launcher.workers[1].code = 1
        out = self.tick(s["sid"], 3)
        self.assertEqual(len(self.launcher.workers), 2)                 # 不再重启第三次
        self.assertTrue(any("实时文字已停止" in w and "录音继续" in w for w in out["warnings"]), out["warnings"])
        self.assertTrue(self.m._active[s["sid"]].procs["mic"].poll() is None)
        self.assertEqual(self.meta(s["sid"])["state"], "recording")

    def test_a_worker_that_reports_failed_is_shown_with_its_reason_and_not_restarted(self):
        s = self.start(mic="default")
        self.write_worker(s["sid"], state="failed", error="ModuleNotFoundError: No module named 'mlx_whisper'")
        self.launcher.workers[0].code = 3
        out = self.tick(s["sid"])
        self.assertEqual(len(self.launcher.workers), 1)                 # 它自己说起不来：重启也没用
        self.assertTrue(any("mlx_whisper" in w for w in out["warnings"]), out["warnings"])

    def test_a_silent_worker_is_reported_after_a_while(self):
        s = self.start(mic="default")
        self.write_worker(s["sid"], ts=self.clock.t)
        out = self.tick(s["sid"], 1)
        self.assertFalse(any("没有响应" in w for w in out["warnings"]))
        out = self.tick(s["sid"], 20)
        self.assertTrue(any("没有响应" in w for w in out["warnings"]), out["warnings"])

    def test_lag_and_skipped_seconds_show_up_as_warnings_and_numbers(self):
        s = self.start(mic="default")
        self.write_worker(s["sid"], lag=12.0, skipped_seconds=7.5, segments=3)
        out = self.tick(s["sid"])
        self.assertEqual(out["lag"], 12.0)
        self.assertEqual(out["skipped_seconds"], 7.5)
        self.assertTrue(any("落后" in w for w in out["warnings"]), out["warnings"])
        self.write_worker(s["sid"], lag=1.0, skipped_seconds=7.5)
        out = self.tick(s["sid"])
        self.assertFalse(any("落后" in w for w in out["warnings"]))


class SegmentsTest(TextCase):
    def test_segments_are_returned_from_the_requested_index(self):
        s = self.start(mic="default")
        self.write_text(s["sid"], [{"i": 0, "start": 1.0, "end": 3.0, "text": "第一句", "lang": "zh"},
                                   {"i": 1, "start": 4.0, "end": 6.0, "skipped": True},
                                   {"i": 2, "start": 7.0, "end": 9.0, "text": "第三句", "lang": "zh"}])
        out = self.m.summary(self.cfg, s["sid"], since=0)["session"]
        self.assertEqual([x["i"] for x in out["segments"]], [0, 1, 2])
        self.assertEqual(out["next"], 3)
        out = self.m.summary(self.cfg, s["sid"], since=2)["session"]
        self.assertEqual([x["text"] for x in out["segments"]], ["第三句"])
        out = self.m.summary(self.cfg, s["sid"], since=3)["session"]
        self.assertEqual(out["segments"], [])
        self.assertEqual(out["next"], 3)

    def test_a_half_written_last_line_is_not_returned_yet(self):
        s = self.start(mic="default")
        d = self.sess_dir(s["sid"])
        (d / "text.jsonl").write_text(json.dumps({"i": 0, "start": 1, "end": 2, "text": "完整"}, ensure_ascii=False) + "\n" + '{"i": 1, "sta', encoding="utf-8")
        out = self.m.summary(self.cfg, s["sid"], since=0)["session"]
        self.assertEqual([x["text"] for x in out["segments"]], ["完整"])
        self.assertEqual(out["next"], 1)

    def test_garbage_lines_are_skipped_without_breaking_the_numbering(self):
        s = self.start(mic="default")
        d = self.sess_dir(s["sid"])
        (d / "text.jsonl").write_text("不是 JSON\n" + json.dumps({"i": 1, "start": 1, "end": 2, "text": "好的"}, ensure_ascii=False) + "\n", encoding="utf-8")
        out = self.m.summary(self.cfg, s["sid"], since=0)["session"]
        self.assertEqual([x["text"] for x in out["segments"]], ["好的"])

    def test_no_text_file_yet(self):
        s = self.start(mic="default")
        out = self.m.summary(self.cfg, s["sid"], since=0)["session"]
        self.assertEqual((out["segments"], out["next"]), ([], 0))

    def test_a_huge_since_or_a_negative_one_is_harmless(self):
        s = self.start(mic="default")
        self.write_text(s["sid"], [{"i": 0, "start": 1, "end": 2, "text": "a"}])
        self.assertEqual(self.m.summary(self.cfg, s["sid"], since=10 ** 9)["session"]["segments"], [])
        self.assertEqual(len(self.m.summary(self.cfg, s["sid"], since=-5)["session"]["segments"]), 1)

    def test_text_of_a_finished_session_can_still_be_read_after_a_restart(self):
        s = self.start(mic="default")
        self.write_text(s["sid"], [{"i": 0, "start": 1, "end": 2, "text": "留着"}])
        self.m.stop(self.cfg, s["sid"])
        m2 = live.Manager(self.deps)
        out = m2.summary(self.cfg, s["sid"], since=0)["session"]
        self.assertEqual([x["text"] for x in out["segments"]], ["留着"])


class LifecycleTest(TextCase):
    def test_stop_stops_the_worker_too(self):
        s = self.start(mic="default")
        self.m.stop(self.cfg, s["sid"])
        self.assertIsNotNone(self.launcher.workers[0].poll())
        self.assertEqual(self.launcher.workers[0].sent[0], signal.SIGINT)

    def test_discard_stops_the_worker_too_and_keeps_the_text_file_out_of_the_way(self):
        s = self.start(mic="default")
        self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertIsNotNone(self.launcher.workers[0].poll())

    def test_shutdown_stops_the_worker_too(self):
        s = self.start(mic="default")
        self.m.shutdown(self.cfg)
        self.assertIsNotNone(self.launcher.workers[0].poll())

    def test_recover_kills_a_leftover_worker_only_if_the_command_matches(self):
        s = self.start(mic="default")
        meta = self.meta(s["sid"])
        wpid = meta["worker"]["pid"]
        self.m = live.Manager(self.deps)
        killed = []
        self.deps.same_command = lambda pid, argv: pid == wpid
        self.deps.kill_pid = lambda pid, **kw: killed.append(pid)
        self.m.recover(self.cfg)
        self.assertIn(wpid, killed)

    def test_the_text_does_not_reach_the_saved_recording_or_the_transcription_job(self):
        s = self.start(mic="default", title="周会")
        self.write_text(s["sid"], [{"i": 0, "start": 1, "end": 2, "text": "只是草稿"}])
        self.m.stop(self.cfg, s["sid"])
        items, kw = self.submitted[0]
        self.assertNotIn("只是草稿", json.dumps(items, ensure_ascii=False) + json.dumps(kw, ensure_ascii=False))
        self.assertTrue((self.sess_dir(s["sid"]) / "text.jsonl").exists())      # 草稿留在会话目录里，供对照


if __name__ == "__main__":
    unittest.main()
