"""测试基类的清理（tests/helpers.py）：后台线程在测试结束后还在往临时目录写文件（比如转录队列的 worker 完成一条任务时写活动日志），
清理临时目录就会遇到 “Directory not empty”。GitHub Actions 上（慢、核少）这会让随便哪个测试偶发失败（2026-12-02 抓到）。
修法：后台资源登记 stop_later / job_manager，tearDown 先停它们再删目录；停不下来就让测试明确失败，而不是悄悄吞掉。"""
import threading
import time
import unittest

import helpers as h
from voicenote import activity


class _Writer:
    """一个一直往 logs 里写的后台线程（模拟 worker 在测试结束时还在写活动日志）"""

    def __init__(self, cfg, stoppable=True):
        self.cfg, self.stop, self.stoppable = cfg, threading.Event(), stoppable
        self.started = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="test-writer")
        self.thread.start()
        self.started.wait(2)

    def run(self):
        self.started.set()
        while not self.stop.is_set():
            activity.log(self.cfg, "后台线程", "还在写")
            time.sleep(0.001)

    def close(self):
        if self.stoppable:
            self.stop.set()
            self.thread.join(5)


class RegisteredWriterTest(h.AppTestCase):
    def test_a_registered_background_writer_is_stopped_before_the_directory_is_removed(self):
        w = _Writer(self.cfg)
        self.stop_later(w.close, "写日志的线程")
        # 测试到这里结束，但线程还在写：tearDown 必须先停它，再删目录，不能失败


class RealJobManagerTest(h.AppTestCase):
    def test_job_manager_finishing_a_job_right_at_the_end_does_not_break_cleanup(self):
        """真实的情形：任务在测试结束的瞬间完成并写活动日志"""
        gate = threading.Event()
        jm = self.job_manager(run=lambda path, cfg, **kw: gate.wait(5) and str(self.tmp / "out" / "x"))
        jm.submit([{"id": "r1", "title": "t", "path": "/x/1.m4a", "recorded": None}])
        for _ in range(100):
            if jm.snapshot()[0]["status"] == "running":
                break
            time.sleep(0.01)
        threading.Timer(0.05, gate.set).start()      # 任务马上要完成并写日志；测试已经结束了


class StuckThreadIsReportedTest(unittest.TestCase):
    """停不下来的后台资源：不能悄悄吞掉，tearDown 要让测试明确失败，并说清楚是谁"""

    def test_a_closer_that_raises_makes_teardown_fail_with_its_label(self):
        class Case(h.AppTestCase):
            def runTest(self):
                self.stop_later(lambda: (_ for _ in ()).throw(RuntimeError("关不掉")), "某个后台任务")

        res = unittest.TestResult()
        Case().run(res)
        # tearDown 里抛的是 AssertionError，unittest 把它记在 failures 里（不是 errors）
        self.assertEqual(len(res.failures), 1, (res.failures, res.errors))
        self.assertIn("某个后台任务", res.failures[0][1])
        self.assertIn("关不掉", res.failures[0][1])

    def test_a_thread_that_does_not_exit_makes_teardown_fail(self):
        block = threading.Event()

        class Case(h.AppTestCase):
            def runTest(self):
                t = threading.Thread(target=block.wait, daemon=True, name="卡住的线程")
                t.start()
                self.background_threads = [t]

        h_join = threading.Thread.join

        def quick_join(self_, timeout=None):
            return h_join(self_, 0.1)
        threading.Thread.join = quick_join       # 别真的等 5 秒
        try:
            res = unittest.TestResult()
            Case().run(res)
        finally:
            threading.Thread.join = h_join
            block.set()
        self.assertEqual(len(res.failures), 1, (res.failures, res.errors))
        self.assertIn("卡住的线程", res.failures[0][1])

    def test_closers_run_in_reverse_order(self):
        order = []

        class Case(h.AppTestCase):
            def runTest(self):
                self.stop_later(lambda: order.append("先登记的"))
                self.stop_later(lambda: order.append("后登记的"))

        Case().run(unittest.TestResult())
        self.assertEqual(order, ["后登记的", "先登记的"])


if __name__ == "__main__":
    unittest.main()
