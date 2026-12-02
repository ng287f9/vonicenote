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

    def test_the_response_says_where_the_returned_segments_start(self):
        """审查必须改 5：两个请求用同一个 since 发出时，第二个响应的段客户端会再追加一遍。响应里带 from，客户端按它去重"""
        s = self.start(mic="default")
        self.write_text(s["sid"], [{"i": i, "start": i, "end": i + 1, "text": f"句{i}"} for i in range(5)])
        out = self.m.summary(self.cfg, s["sid"], since=2)["session"]
        self.assertEqual(out["from"], 2)
        self.assertEqual([x["i"] for x in out["segments"]], [2, 3, 4])
        out = self.m.summary(self.cfg, s["sid"], since=99)["session"]
        self.assertEqual((out["from"], out["segments"]), (5, []))                 # 超过了就从末尾算

    def test_since_none_means_no_text_at_all(self):
        """审查必须改 6：面板没打开时前端不需要文字，不要每秒把整份文字发回去（6 小时约 550 KB）"""
        s = self.start(mic="default")
        self.write_text(s["sid"], [{"i": i, "start": i, "end": i + 1, "text": "x" * 50} for i in range(200)])
        out = self.m.summary(self.cfg, s["sid"], since=None)["session"]
        self.assertEqual(out["segments"], [])
        self.assertEqual(out["next"], 200)                                          # 但要告诉有多少行，前端接着请求时知道从哪开始
        self.assertEqual(self.m.summary(self.cfg, sess=self.m._active[s["sid"]], since=None)["session"]["segments"], [])

    def test_text_of_a_finished_session_can_still_be_read_after_a_restart(self):
        s = self.start(mic="default")
        self.write_text(s["sid"], [{"i": 0, "start": 1, "end": 2, "text": "留着"}])
        self.m.stop(self.cfg, s["sid"])
        m2 = live.Manager(self.deps)
        out = m2.summary(self.cfg, s["sid"], since=0)["session"]
        self.assertEqual([x["text"] for x in out["segments"]], ["留着"])


class StuckProcessTest(TextCase):
    """识别进程和录音进程停不下来时，后果不一样：录音进程还在写 PCM，这时编码会截断数据，必须拒绝；
    识别进程只是在算文字，卡住了也不该阻止保存录音（最高原则：识别进程不能影响录音）"""

    def stuck(self, which):
        target = self.launcher.workers[0] if which == "worker" else self.launcher.procs[0]
        orig = self.deps.stop_process

        def stop(proc, sleep=None):
            if proc is target:
                return "SIGKILL（仍没退出）"
            return orig(proc, sleep=sleep)
        self.deps.stop_process = stop

    def test_a_stuck_worker_does_not_block_saving_the_recording(self):
        s = self.start(mic="default", title="周会")
        self.stuck("worker")
        res = self.m.stop(self.cfg, s["sid"])
        self.assertTrue(Path(res["path"]).is_file())
        self.assertEqual(self.meta(s["sid"])["state"], "done")
        self.assertEqual(self.holds, ["hold", "release"])
        self.assertTrue(any("辅助进程" in e["op"] and "worker" in e["msg"] and "不影响保存录音" in e["msg"] for e in self.errors()), self.errors())

    def test_a_stuck_recorder_still_blocks_saving(self):
        s = self.start(mic="default")
        self.stuck("mic")
        with self.assertRaises(live.LiveError) as cm:
            self.m.stop(self.cfg, s["sid"])
        self.assertIn("mic", str(cm.exception))
        self.assertTrue((self.sess_dir(s["sid"]) / "mic.pcm").exists())
        self.assertEqual(self.encodes, [])

    def test_a_worker_that_raises_while_being_stopped_does_not_block_saving_either(self):
        s = self.start(mic="default")
        orig = self.deps.stop_process

        def stop(proc, sleep=None):
            if proc is self.launcher.workers[0]:
                raise RuntimeError("信号都发不出去")
            return orig(proc, sleep=sleep)
        self.deps.stop_process = stop
        res = self.m.stop(self.cfg, s["sid"])
        self.assertTrue(Path(res["path"]).is_file())

    def test_a_stuck_worker_does_not_block_discard_or_shutdown_either(self):
        s = self.start(mic="default")
        self.stuck("worker")
        self.m.discard(self.cfg, s["sid"], confirm=True)
        self.assertEqual(self.meta(s["sid"])["state"], "discarded")
        s2 = self.start(mic="default")
        orig = self.deps.stop_process
        self.deps.stop_process = lambda proc, sleep=None: "SIGKILL（仍没退出）" if proc is self.launcher.workers[-1] else orig(proc, sleep=sleep)
        self.assertEqual(self.m.shutdown(self.cfg), [s2["sid"]])


class TickIsolationTest(TextCase):
    """审查必须改 2：识别进程出什么问题都不能让 tick 抛异常，否则 max_hours 和“磁盘快满”的自动结束都被跳过"""

    def test_a_malformed_worker_json_never_breaks_tick_and_the_auto_stop_still_works(self):
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=True, live_max_hours=1)
        s = self.start(mic="default")
        for bad in ('[1]', '{"ts": null}', '{"ts": "x"}', '{"lag": "high", "ts": 1e12}', '"字符串"', 'null', '{"lag": {"a": 1}}'):
            (self.sess_dir(s["sid"]) / "worker.json").write_text(bad)
            sess = self.m._active[s["sid"]]
            self.clock.t += 1
            self.m.tick(self.cfg, sess)                      # 不能抛
            out = self.m.summary(self.cfg, sess=sess)["session"]      # summary 也不能抛
            self.assertEqual(out["state"], "recording", bad)
        (self.sess_dir(s["sid"]) / "worker.json").write_text('[1]')
        self.clock.t += 3600
        self.m.tick(self.cfg, self.m._active[s["sid"]])
        self.assertEqual(self.meta(s["sid"])["state"], "done")       # 6 小时上限照样生效

    def test_an_exception_inside_supervision_is_contained_and_logged(self):
        s = self.start(mic="default")
        sess = self.m._active[s["sid"]]
        orig = self.m._supervise_worker
        self.m._supervise_worker = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("监督出错"))
        self.free = 0.1e9
        self.clock.t += 1
        self.m.tick(self.cfg, sess)                              # 照样往下做：磁盘快满的自动结束
        self.m._supervise_worker = orig
        self.assertEqual(self.meta(s["sid"])["state"], "done")
        self.assertTrue(any("监督出错" in e["msg"] for e in self.errors()), self.errors())


class StopSpeedTest(TextCase):
    """审查建议 1：识别进程要几秒才响应 SIGINT（正在识别），录音进程之后才轮到它，每次“结束”白等几秒。
    所以结束时先给识别进程发信号，再去停录音进程，两边同时在停"""

    def test_every_process_gets_stopped_when_they_are_stopped_in_parallel(self):
        """并行停：谁先被调用由线程调度决定，不能断言顺序；确定的性质是每一个进程都被停了、都收到了 SIGINT"""
        s = self.start(mic="default", system="screencapturekit")
        procs = list(self.m._active[s["sid"]].procs.values())
        self.assertGreaterEqual(len(procs), 4)                    # mic、system、caffeinate、worker
        self.m.stop(self.cfg, s["sid"])
        for p in procs:
            self.assertIsNotNone(p.poll())
            self.assertEqual(p.sent[0], signal.SIGINT)

    def test_stopping_a_slow_worker_does_not_delay_the_recorders(self):
        """识别进程要 2 秒才退出；录音进程不应该在它后面再等 2 秒"""
        s = self.start(mic="default")
        w = self.launcher.workers[0]
        started = {}
        orig = self.deps.stop_process

        def stop(proc, sleep=None):
            if proc is w:
                started["w"] = self.clock.t
                import time as _t
                _t.sleep(0.5)
                return orig(proc, sleep=sleep)
            started["rec"] = self.clock.t
            started["rec_real"] = __import__("time").time()
            return orig(proc, sleep=sleep)
        self.deps.stop_process = stop
        import time
        t0 = time.time()
        self.m.stop(self.cfg, s["sid"])
        self.assertLess(started["rec_real"] - t0, 0.4)           # 录音进程没有等识别进程的 0.5 秒


class GraceTest(TextCase):
    """审查建议 14：结束时先把状态写成 stopping 让识别进程自己收尾（把已经切好的最后一两句也写出来），最多等 WORKER_GRACE_S 秒，
    不行再发信号。否则 worker 里“会话结束后收尾”的代码在生产里永远走不到，用户点结束的瞬间看到的最后一两句会没了"""

    def test_the_session_is_marked_stopping_on_disk_before_any_process_is_signalled(self):
        s = self.start(mic="default")
        seen = {}
        orig = self.deps.stop_process

        def spy(proc, sleep=None):
            seen.setdefault("state", self.meta(s["sid"])["state"])
            return orig(proc, sleep=sleep)
        self.deps.stop_process = spy
        self.m.stop(self.cfg, s["sid"])
        self.assertEqual(seen["state"], "stopping")

    def test_a_worker_that_finishes_on_its_own_within_the_grace_period_is_not_signalled(self):
        s = self.start(mic="default")
        w = self.launcher.workers[0]
        orig_sleep = self.deps.sleep

        def sleep(sec):
            w.code = 0                      # 识别进程自己收尾退出了
            orig_sleep(sec)
        self.deps.sleep = sleep
        self.m.stop(self.cfg, s["sid"])
        self.assertEqual(w.sent, [])        # 没发过信号

    def test_a_worker_that_does_not_finish_in_time_is_signalled_and_the_wait_is_bounded(self):
        s = self.start(mic="default")
        w = self.launcher.workers[0]
        t0 = self.clock.t
        self.m.stop(self.cfg, s["sid"])
        self.assertIn(signal.SIGINT, w.sent)
        self.assertLessEqual(self.clock.t - t0, live.WORKER_GRACE_S + 6)      # 假时钟：等的时间有上限

    def test_no_worker_means_no_waiting(self):
        self.write_config(live_dir=str(self.tmp / "live"), upload_dir=str(self.tmp / "up"), live_text=False)
        s = self.start(mic="default")
        t0 = self.clock.t
        self.m.stop(self.cfg, s["sid"])
        self.assertLess(self.clock.t - t0, 1.0)


class SourcesWhitelistTest(TextCase):
    def test_only_mic_and_system_names_are_ever_read_as_pcm_files(self):
        from voicenote import live_worker as w
        r = w.Reader(self.tmp, {"mic": 0.0, "../../etc/passwd": 0.0, "system": 0.0, "x.y": 0.0})
        self.assertEqual(sorted(r.delay), ["mic", "system"])


class HungWorkerTest(TextCase):
    """审查建议 2：识别进程挂住（进程活着，但很久没有心跳）：只提示不够，它一直占着 GPU 和内存。过了 60 秒杀掉按重启流程处理"""

    def test_a_worker_without_heartbeat_for_a_minute_is_killed_and_restarted_once(self):
        s = self.start(mic="default")
        self.write_worker(s["sid"], ts=self.clock.t)
        self.tick(s["sid"], 1)
        self.assertEqual(len(self.launcher.workers), 1)
        self.tick(s["sid"], 70)                                   # 70 秒没有新心跳
        w0 = self.launcher.workers[0]
        self.assertIsNotNone(w0.poll(), "挂住的识别进程应该被杀掉")
        self.assertEqual(len(self.launcher.workers), 2)          # 重启了一次
        self.assertEqual(self.meta(s["sid"])["worker"]["restarts"], 1)

    def test_a_worker_that_is_still_loading_gets_more_time(self):
        """加载模型要十几秒（冷启动更久）：state=loading 的心跳是新鲜的就不算挂住"""
        s = self.start(mic="default")
        self.write_worker(s["sid"], state="loading", ts=self.clock.t)
        self.tick(s["sid"], 30)
        self.assertEqual(len(self.launcher.workers), 1)


class WorkerCommandLineTest(TextCase):
    def test_the_command_line_has_an_ascii_session_id_so_recovery_can_tell_sessions_apart(self):
        """审查建议 6：主目录是中文时，会话目录这一词在 ascii_signature 里被丢掉，不同会话的识别进程命令行就一样了"""
        s = self.start(mic="default")
        argv = self.launcher.workers[0].argv
        self.assertIn("--sid", argv)
        self.assertEqual(argv[argv.index("--sid") + 1], s["sid"])
        from voicenote import live_capture as lc
        a = lc.ascii_signature(" ".join(argv).replace(str(self.sess_dir(s["sid"])), "/Users/张三/live/" + s["sid"]))
        self.assertIn(s["sid"], a)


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
        self.deps.same_command = lambda pid, argv: False
        self.deps.same_module_command = lambda pid, argv: pid == wpid          # 识别进程用“只比较 -m 之后的参数”的核对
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
