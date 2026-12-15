"""后台任务队列（审查记录 L4）与配置文件的并发写（L5）"""
import contextlib
import io
import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers as h
from voicenote import config as C
from voicenote.jobs import JobManager  # noqa: F401  （CloseTest 里的 JobManager 要自己控制 close，所以那里仍直接创建）


def item(i):
    return {"id": f"r{i}", "title": f"t{i}", "path": f"/x/{i}.m4a", "recorded": None}


class JobsTest(h.AppTestCase):
    def test_clear_finished_keeps_queued_and_running_jobs(self):
        gate = threading.Event()

        def run(path, cfg, **kw):
            gate.wait(5)
            return str(self.tmp / "out" / "x")

        jm = self.job_manager(run=run)
        jm.submit([item(0), item(1), item(2)])
        try:
            for _ in range(100):
                snap = jm.snapshot()
                if snap and snap[0]["status"] == "running":
                    break
                time.sleep(0.02)
            with jm._lock:
                jm._jobs.insert(0, {"id": 0, "status": "done"})
                jm._jobs.insert(1, {"id": -1, "status": "failed"})
            self.assertEqual(jm.clear_finished(), 2)
            self.assertEqual([j["status"] for j in jm.snapshot()], ["running", "queued", "queued"])
            self.assertEqual(jm.clear_finished(), 0)
        finally:
            gate.set()

    def test_trim_never_drops_active_jobs(self):
        gate = threading.Event()

        def run(path, cfg, **kw):
            gate.wait(10)
            return str(self.tmp / "out" / "x")

        jm = self.job_manager(run=run, keep=3)
        jm.submit([item(i) for i in range(8)])     # 一个运行中，七个排队，远超 keep
        try:
            snap = jm.snapshot()
            self.assertEqual(len(snap), 8)
            self.assertTrue(all(j["status"] in ("queued", "running") for j in snap))
        finally:
            gate.set()

    def test_finished_jobs_are_trimmed_oldest_first(self):
        jm = self.job_manager(run=lambda *a, **k: str(self.tmp / "out" / "x"), keep=2)
        jm.submit([item(0), item(1)])
        for _ in range(100):
            if all(j["status"] == "done" for j in jm.snapshot()):
                break
            time.sleep(0.05)
        jm.submit([item(2)])
        ids = [j["rec_id"] for j in jm.snapshot()]
        self.assertEqual(ids, ["r1", "r2"])

    def test_duplicates_skipped_and_failure_recorded(self):
        gate = threading.Event()

        def run(path, cfg, **kw):
            gate.wait(10)
            raise RuntimeError("boom")

        jm = self.job_manager(run=run)
        with contextlib.redirect_stderr(io.StringIO()):   # 任务失败时会把 traceback 打到 stderr，测试里不需要
            self.assertEqual(len(jm.submit([item(1)])), 1)
            self.assertEqual(jm.submit([item(1)]), [])
            gate.set()
            for _ in range(100):
                if jm.snapshot()[0]["status"] == "failed":
                    break
                time.sleep(0.05)
        j = jm.snapshot()[0]
        self.assertEqual(j["status"], "failed")
        self.assertIn("boom", j["error"])


class ProgressControlsMarkupTest(unittest.TestCase):
    def test_progress_panel_exposes_fold_and_safe_clear_controls(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "voicenote" / "static" / "index.html").read_text(encoding="utf-8")
        js = (root / "voicenote" / "static" / "app.js").read_text(encoding="utf-8")
        css = (root / "voicenote" / "static" / "style.css").read_text(encoding="utf-8")
        self.assertIn('id="jobs-block"', html)
        self.assertIn('aria-controls="jobs-list"', html)
        self.assertIn('id="btn-clear-jobs"', html)
        self.assertIn('["jobs-block", "jobs"]', js)
        self.assertIn('api("DELETE", "/api/jobs/completed")', js)
        self.assertIn('j.status === "queued" || j.status === "running"', js)
        self.assertIn(".block.folded > :not(.block-title)", css)


class CloseTest(h.AppTestCase):
    """JobManager.close()：让 worker 尽快退出并等它；不打断正在转的那条，也不再开始排队的。
    （没有它，测试结束时 worker 可能还在往临时目录写活动日志，清理目录会遇到 “Directory not empty”）"""

    def test_close_waits_for_the_running_job_and_does_not_start_queued_ones(self):
        gate = threading.Event()
        ran = []

        def run(path, cfg, **kw):
            ran.append(path)
            gate.wait(5)
            return str(self.tmp / "out" / "x")
        jm = self.job_manager(run=run)
        jm.submit([item(1), item(2)])
        for _ in range(100):
            if ran:
                break
            time.sleep(0.02)
        threading.Timer(0.3, gate.set).start()
        t0 = time.time()
        jm.close(timeout=5)
        self.assertGreaterEqual(time.time() - t0, 0.25)        # 等了正在跑的那条
        self.assertEqual(ran, ["/x/1.m4a"])                      # 排队的没有被开始
        self.assertFalse(jm._worker and jm._worker.is_alive())

    def test_close_when_idle_returns_quickly_and_is_repeatable(self):
        jm = self.job_manager(run=lambda *a, **k: str(self.tmp / "out" / "x"))
        jm.submit([item(1)])
        time.sleep(0.4)
        t0 = time.time()
        jm.close(timeout=5)
        jm.close(timeout=5)
        self.assertLess(time.time() - t0, 2.0)                  # 空闲的 worker 在 get(timeout=5) 里：不能等满 5 秒
        self.assertFalse(jm._worker and jm._worker.is_alive())

    def test_submit_after_close_is_refused_not_silently_queued(self):
        jm = self.job_manager(run=lambda *a, **k: str(self.tmp / "out" / "x"))
        jm.close()
        self.assertEqual(jm.submit([item(1)]), [])

    def test_close_with_nothing_ever_submitted(self):
        JobManager(run=lambda *a, **k: "x").close()


class ConfigTest(h.AppTestCase):
    def test_concurrent_save_config_keeps_every_key(self):
        def work(k):
            for i in range(10):
                C.save_config({f"k{k}_{i}": i})
        ts = [threading.Thread(target=work, args=(k,)) for k in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        saved = json.loads(C.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len([k for k in saved if k.startswith("k")]), 40)
        from voicenote.permissions import is_private
        self.assertTrue(is_private(C.CONFIG_PATH))   # 里面有 API key：POSIX 看 600，Windows 看 ACL

    def test_env_does_not_leak_into_tests(self):
        self.assertFalse(self.cfg.get("llm_api_key"))


class JobTimingTest(h.AppTestCase):
    """转录进度里的“预计用时”：按这台机器最近几次的实际速度估，没有历史就用默认值"""

    def test_default_ratio_without_history(self):
        from voicenote import jobs
        self.assertEqual(jobs.estimate_ratio(self.cfg), jobs.DEFAULT_RATIO)

    def test_median_of_recent_runs(self):
        from voicenote import jobs
        for secs in (2000, 3000, 2400):          # 录音 1000 秒：比值 2.0 / 3.0 / 2.4
            jobs.record_speed(secs, 1000)
        self.assertAlmostEqual(jobs.estimate_ratio(self.cfg), 2.4)

    def test_recent_runs_win_over_old_ones(self):
        from voicenote import jobs
        for _ in range(jobs.KEEP_SPEEDS):
            jobs.record_speed(5000, 1000)        # 以前慢（比值 5）
        for _ in range(jobs.KEEP_SPEEDS):
            jobs.record_speed(1000, 1000)        # 现在快（比值 1，比如换了设备）
        self.assertAlmostEqual(jobs.estimate_ratio(self.cfg), 1.0)
        self.assertLessEqual(len(jobs.load_speeds(self.cfg)), jobs.KEEP_SPEEDS)

    def test_junk_samples_are_ignored(self):
        from voicenote import jobs
        jobs.record_speed(5, 10)                 # 录音太短，固定开销占大头
        jobs.record_speed(0.2, 1000)             # 快得不正常（没真的转）
        jobs.record_speed(90000, 1000)           # 慢得离谱（比如电脑睡眠了）
        jobs.record_speed(100, None)             # 不知道时长
        self.assertEqual(jobs.load_speeds(self.cfg), [])

    def test_backends_are_estimated_separately(self):
        from voicenote import jobs
        jobs.record_speed(2000, 1000, "local")
        jobs.record_speed(100, 1000, "assemblyai")
        self.assertAlmostEqual(jobs.estimate_ratio(self.cfg, "local"), 2.0)
        self.assertAlmostEqual(jobs.estimate_ratio(self.cfg, "assemblyai"), 0.1)

    def test_bootstraps_from_the_activity_log(self):
        """已有的转录记录（操作日志里的“转录完成”）直接拿来用，不用从零开始"""
        from voicenote import activity, jobs
        activity.log(self.cfg, "转录完成", "00:10:39，88 句，1 位说话人，引擎 local", target="x", secs=1490.2)
        activity.log(self.cfg, "转录完成", "00:00:05，1 句，1 位说话人，引擎 local", target="太短", secs=3.0)
        activity.log(self.cfg, "转录完成", "完成", target="旧格式", secs=0.0)
        got = jobs.load_speeds(self.cfg)
        self.assertEqual(len(got), 1)
        self.assertAlmostEqual(got[0]["ratio"], 1490.2 / 639, places=2)

    def test_snapshot_estimates_and_queue_wait(self):
        from voicenote import jobs
        gate = threading.Event()

        def run(path, cfg, **kw):
            gate.wait(10)
            return str(self.tmp / "out" / "x")

        jm = self.job_manager(run=run)
        a = dict(item(0), duration=600.0)
        b = dict(item(1), duration=300.0)
        jm.submit([a, b])
        try:
            for _ in range(100):
                if jm.snapshot()[0]["status"] == "running":
                    break
                time.sleep(0.02)
            snap = jm.snapshot(self.cfg)
            r = jobs.DEFAULT_RATIO
            self.assertEqual(snap[0]["est_secs"], round(600 * r))
            self.assertEqual(snap[1]["est_secs"], round(300 * r))
            self.assertAlmostEqual(snap[1]["wait_secs"], 600 * r, delta=5)   # 第二条要等第一条剩下的时间
            self.assertNotIn("wait_secs", snap[0])
        finally:
            gate.set()
            for _ in range(200):   # 等后台线程把两条都做完（它们收尾时还会写日志），再清理临时目录
                if all(j["status"] in ("done", "failed") for j in jm.snapshot()):
                    break
                time.sleep(0.02)
            time.sleep(0.1)

    def test_unknown_duration_has_no_estimate(self):
        jm = self.job_manager(run=lambda *a, **k: str(self.tmp / "out" / "x"))
        jm.submit([item(0)])
        for _ in range(100):
            if jm.snapshot()[0]["status"] == "done":
                break
            time.sleep(0.02)
        self.assertIsNone(jm.snapshot(self.cfg)[0]["est_secs"])

    def test_finished_job_feeds_the_next_estimate(self):
        from voicenote import jobs
        def run(path, cfg, **kw):
            time.sleep(0.15)
            return str(self.tmp / "out" / "x")
        jm = self.job_manager(run=run)
        jm.submit([dict(item(0), duration=1.0)])   # 1 秒的录音：太短，不记
        for _ in range(100):
            if jm.snapshot()[0]["status"] == "done":
                break
            time.sleep(0.02)
        self.assertEqual(jobs.load_speeds(self.cfg), [])

    def test_probe_duration_without_ffprobe_or_file(self):
        from voicenote import jobs
        self.assertIsNone(jobs._probe_duration(self.tmp / "不存在.m4a"))


class JobEtaDeviceTest(h.AppTestCase):
    """换了设备（cpu ↔ cuda）速度差很多：预计只拿同设备的历史；没有就标明是粗估"""

    def test_other_device_history_is_not_used_when_same_device_has_some(self):
        from voicenote import jobs
        jobs.record_speed(2300, 1000, "local", "cpu")
        jobs.record_speed(600, 1000, "local", "cuda")
        self.assertEqual(jobs.estimate(dict(self.cfg, device="cuda")), (0.6, True))
        self.assertEqual(jobs.estimate(dict(self.cfg, device="cpu")), (2.3, True))

    def test_no_history_for_this_device_is_marked_rough(self):
        from voicenote import jobs
        jobs.record_speed(2300, 1000, "local", "cpu")
        ratio, known = jobs.estimate(dict(self.cfg, device="cuda"))
        self.assertFalse(known)                       # 只有 cpu 的历史：能给个数，但要说明是粗估
        self.assertAlmostEqual(ratio, 2.3)

    def test_no_history_at_all_uses_the_default_and_is_rough(self):
        from voicenote import jobs
        self.assertEqual(jobs.estimate(self.cfg), (jobs.DEFAULT_RATIO, False))

    def test_old_records_without_device_count_as_cpu(self):
        import json as _json
        from voicenote import jobs
        p = jobs._speed_path(); p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_json.dumps({"speeds": [{"ratio": 2.5, "secs": 2500, "audio": 1000, "backend": "local"}]}))
        self.assertEqual(jobs.estimate(dict(self.cfg, device="cpu")), (2.5, True))
        self.assertFalse(jobs.estimate(dict(self.cfg, device="cuda"))[1])

    def test_activity_log_history_counts_as_cpu(self):
        from voicenote import activity, jobs
        activity.log(self.cfg, "转录完成", "00:10:39，88 句，1 位说话人，引擎 local", target="x", secs=1490.2)
        self.assertTrue(jobs.estimate(dict(self.cfg, device="cpu"))[1])
        self.assertFalse(jobs.estimate(dict(self.cfg, device="cuda"))[1])

    def test_cloud_backends_ignore_device(self):
        from voicenote import jobs
        jobs.record_speed(100, 1000, "assemblyai", "-")
        self.assertEqual(jobs.estimate(dict(self.cfg, device="cuda"), "assemblyai"), (0.1, True))
        self.assertEqual(jobs.estimate(dict(self.cfg, device="cpu"), "assemblyai"), (0.1, True))

    def test_finished_job_records_the_device_it_ran_on(self):
        from voicenote import jobs
        self.write_config(device="cuda")
        def run(path, cfg, **kw):
            time.sleep(0.05)
            return str(self.tmp / "out" / "x")
        jm = JobManager(run=run)
        jm.submit([dict(item(0), duration=100.0)])
        for _ in range(200):
            if jm.snapshot()[0]["status"] == "done":
                break
            time.sleep(0.02)
        time.sleep(0.1)
        self.assertEqual(jm.snapshot()[0]["device"], "cuda")

    def test_snapshot_flags_rough_estimates_and_keeps_the_jobs_own_device(self):
        gate = threading.Event()
        def run(path, cfg, **kw):
            gate.wait(10)
            return str(self.tmp / "out" / "x")
        from voicenote import jobs
        jobs.record_speed(2300, 1000, "local", "cpu")
        self.write_config(device="cuda")
        jm = JobManager(run=run)
        jm.submit([dict(item(0), duration=600.0)])
        try:
            for _ in range(100):
                if jm.snapshot()[0]["status"] == "running":
                    break
                time.sleep(0.02)
            snap = jm.snapshot(self.cfg)[0]
            self.assertTrue(snap["est_rough"])        # 只有 cpu 的历史，这条在 cuda 上跑：粗估
            self.write_config(device="cpu")           # 任务运行中又改了配置：这条任务的预估不能跟着变
            snap2 = jm.snapshot(self.cfg)[0]
            self.assertTrue(snap2["est_rough"])
            self.assertEqual(snap2["device"], "cuda")
        finally:
            gate.set()
            for _ in range(200):
                if all(j["status"] in ("done", "failed") for j in jm.snapshot()):
                    break
                time.sleep(0.02)
            time.sleep(0.15)


class JobsApiTest(h.AppTestCase):
    def test_api_reports_server_clock_and_estimates(self):
        import http.client
        import json as _json
        from voicenote import gui
        srv = gui.make_server(0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_address[1]
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", "/api/jobs", headers={"Host": f"127.0.0.1:{port}"})
            data = _json.loads(c.getresponse().read())
            c.close()
            self.assertIn("now", data)
            self.assertAlmostEqual(data["now"], time.time(), delta=5)
            self.assertIsInstance(data["jobs"], list)
        finally:
            srv.shutdown()
            srv.server_close()


class JobRunnerTest(h.AppTestCase):
    """转写放在子进程里跑：子进程退出时模型占的内存全部还给系统。
    （实测在服务器进程里清缓存收不回：清空后仍占 3.6 GB，8 分钟录音后进程一直占 6 GB）"""

    class FakeProc:
        def __init__(self, lines, code=0):
            self.stdout = iter(lines)
            self.code = code
            self.argv = None

        def wait(self, timeout=None):
            return self.code

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def run_default(self, proc, **kw):
        from voicenote import jobs
        captured = {}

        def popen(argv, **kwargs):
            captured["argv"] = argv
            return proc

        progress = kw.pop("progress", None)
        with mock.patch.object(jobs.subprocess, "Popen", popen):
            out = jobs._default_run("/x/a.m4a", self.cfg, progress=progress, **kw)
        return out, captured["argv"]

    def test_progress_and_the_result_come_back_from_the_subprocess(self):
        seen = []
        proc = self.FakeProc(['@@progress "转码音频…"\n', "一些噪声\n", '@@progress "✔ 完成"\n', '@@result {"out": "/out/t1"}\n'])
        out, argv = self.run_default(proc, backend="local", language="zh", title="会议", progress=seen.append)
        self.assertEqual(out, "/out/t1")
        self.assertEqual(seen, ["转码音频…", "✔ 完成"])
        self.assertIn("voicenote.job_runner", argv)
        opts = json.loads(argv[-1])
        self.assertEqual(opts["path"], "/x/a.m4a")
        self.assertEqual((opts["backend"], opts["language"], opts["title"]), ("local", "zh", "会议"))
        self.assertEqual(opts["config"], str(C.CONFIG_PATH))

    def test_an_error_from_the_subprocess_is_raised_with_its_message(self):
        proc = self.FakeProc(['@@result {"error": "没有可播放的音频"}\n'])
        with self.assertRaises(RuntimeError) as ctx:
            self.run_default(proc)
        self.assertIn("没有可播放的音频", str(ctx.exception))

    def test_a_subprocess_that_dies_without_a_result_says_so_and_shows_the_tail(self):
        proc = self.FakeProc(["Traceback (most recent call last):\n", "MemoryError\n"], code=1)
        with self.assertRaises(RuntimeError) as ctx:
            self.run_default(proc)
        self.assertIn("MemoryError", str(ctx.exception))

    def test_a_nonzero_exit_after_a_result_is_still_a_failure(self):
        proc = self.FakeProc(['@@result {"out": "/out/t1"}\n'], code=3)
        with self.assertRaises(RuntimeError) as ctx:
            self.run_default(proc)
        self.assertIn("3", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
