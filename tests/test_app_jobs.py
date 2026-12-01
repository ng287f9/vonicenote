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
