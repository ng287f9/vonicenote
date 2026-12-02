"""后台任务队列（审查记录 L4）与配置文件的并发写（L5）"""
import contextlib
import io
import json
import threading
import time
import unittest

import helpers as h
from voicenote import config as C
from voicenote.jobs import JobManager


def item(i):
    return {"id": f"r{i}", "title": f"t{i}", "path": f"/x/{i}.m4a", "recorded": None}


class JobsTest(h.AppTestCase):
    def test_trim_never_drops_active_jobs(self):
        gate = threading.Event()

        def run(path, cfg, **kw):
            gate.wait(10)
            return str(self.tmp / "out" / "x")

        jm = JobManager(run=run, keep=3)
        jm.submit([item(i) for i in range(8)])     # 一个运行中，七个排队，远超 keep
        try:
            snap = jm.snapshot()
            self.assertEqual(len(snap), 8)
            self.assertTrue(all(j["status"] in ("queued", "running") for j in snap))
        finally:
            gate.set()

    def test_finished_jobs_are_trimmed_oldest_first(self):
        jm = JobManager(run=lambda *a, **k: str(self.tmp / "out" / "x"), keep=2)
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

        jm = JobManager(run=run)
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


class HoldTest(h.AppTestCase):
    """实时录音期间暂停开始新的转录任务（避免和实时识别抢 GPU / 内存）；正在转的那条不受影响"""

    def wait_for(self, jm, status, n=1, secs=5):
        end = time.time() + secs
        while time.time() < end:
            if sum(1 for j in jm.snapshot() if j["status"] == status) >= n:
                return True
            time.sleep(0.02)
        return False

    def test_held_queue_does_not_start_new_jobs_until_released(self):
        ran = []
        jm = JobManager(run=lambda path, cfg, **kw: ran.append(path) or str(self.tmp / "out" / "x"))
        jm.hold()
        jm.submit([item(1), item(2)])
        time.sleep(0.6)
        self.assertEqual(ran, [])
        self.assertEqual([j["status"] for j in jm.snapshot()], ["queued", "queued"])
        jm.release()
        self.assertTrue(self.wait_for(jm, "done", 2))
        self.assertEqual(ran, ["/x/1.m4a", "/x/2.m4a"])

    def test_running_job_is_not_interrupted_by_hold(self):
        gate = threading.Event()
        jm = JobManager(run=lambda path, cfg, **kw: gate.wait(10) and str(self.tmp / "out" / "x"))
        jm.submit([item(1)])
        self.assertTrue(self.wait_for(jm, "running"))
        jm.hold()
        jm.submit([item(2)])
        gate.set()
        self.assertTrue(self.wait_for(jm, "done", 1))
        time.sleep(0.6)
        st = {j["rec_id"]: j["status"] for j in jm.snapshot()}
        self.assertEqual(st, {"r1": "done", "r2": "queued"})   # 第二条在等
        jm.release()
        self.assertTrue(self.wait_for(jm, "done", 2))

    def test_hold_with_empty_queue_then_submit_then_release(self):
        jm = JobManager(run=lambda *a, **k: str(self.tmp / "out" / "x"))
        jm.hold()
        jm.submit([item(1)])
        time.sleep(0.3)
        self.assertEqual(jm.snapshot()[0]["status"], "queued")
        jm.release()
        self.assertTrue(self.wait_for(jm, "done"))

    def test_hold_is_counted_so_two_holders_need_two_releases(self):
        jm = JobManager(run=lambda *a, **k: str(self.tmp / "out" / "x"))
        jm.hold(); jm.hold()
        jm.submit([item(1)])
        jm.release()
        time.sleep(0.6)
        self.assertEqual(jm.snapshot()[0]["status"], "queued")
        jm.release()
        self.assertTrue(self.wait_for(jm, "done"))

    def test_extra_release_never_goes_negative(self):
        jm = JobManager(run=lambda *a, **k: str(self.tmp / "out" / "x"))
        jm.release(); jm.release()
        jm.hold()
        jm.submit([item(1)])
        time.sleep(0.4)
        self.assertEqual(jm.snapshot()[0]["status"], "queued")   # 多余的 release 不能让后面的 hold 失效
        jm.release()
        self.assertTrue(self.wait_for(jm, "done"))

    def test_idle_worker_blocked_in_get_still_respects_a_later_hold(self):
        """审查发现：上一条任务做完后，线程空闲地卡在 queue.get 里；这时 hold 再 submit，线程拿到任务就直接跑了"""
        ran = []
        jm = JobManager(run=lambda path, cfg, **kw: ran.append(path) or str(self.tmp / "out" / "x"))
        jm.submit([item(1)])
        self.assertTrue(self.wait_for(jm, "done"))
        time.sleep(0.5)                       # 线程现在空闲，阻塞在 get 里
        jm.hold()
        jm.submit([item(2)])
        time.sleep(1.0)
        self.assertEqual(ran, ["/x/1.m4a"])
        self.assertEqual([j["status"] for j in jm.snapshot()], ["done", "queued"])
        jm.release()
        self.assertTrue(self.wait_for(jm, "done", 2))
        self.assertEqual(ran, ["/x/1.m4a", "/x/2.m4a"])

    def test_order_is_kept_for_jobs_that_were_put_back(self):
        ran = []
        jm = JobManager(run=lambda path, cfg, **kw: ran.append(path) or str(self.tmp / "out" / "x"))
        jm.submit([item(0)])
        self.assertTrue(self.wait_for(jm, "done"))
        time.sleep(0.5)
        jm.hold()
        jm.submit([item(1), item(2), item(3)])
        time.sleep(0.8)
        jm.release()
        self.assertTrue(self.wait_for(jm, "done", 4))
        self.assertEqual(ran, [f"/x/{i}.m4a" for i in range(4)])

    def test_snapshot_says_whether_held(self):
        jm = JobManager(run=lambda *a, **k: "x")
        self.assertFalse(jm.held())
        jm.hold()
        self.assertTrue(jm.held())
        jm.release()
        self.assertFalse(jm.held())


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
        self.assertEqual(C.CONFIG_PATH.stat().st_mode & 0o777, 0o600)

    def test_env_does_not_leak_into_tests(self):
        self.assertFalse(self.cfg.get("llm_api_key"))


if __name__ == "__main__":
    unittest.main()
