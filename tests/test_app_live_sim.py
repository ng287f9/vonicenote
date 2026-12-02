"""tools/realtime/live_sim.py 里不需要模型的部分：把“看到某行文字的时刻”和“这段话说完的时刻”对起来算延迟、取分位数"""
import sys
import unittest
from pathlib import Path

import helpers as h  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "realtime"))
import live_sim as s  # noqa: E402


class PercentileTest(unittest.TestCase):
    def test_basic(self):
        xs = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        self.assertEqual(s.percentile(xs, 50), 5.5)
        self.assertEqual(s.percentile(xs, 90), 9.1)
        self.assertEqual(s.percentile(xs, 0), 1)
        self.assertEqual(s.percentile(xs, 100), 10)

    def test_unsorted_single_and_empty(self):
        self.assertEqual(s.percentile([9, 1, 5], 50), 5)
        self.assertEqual(s.percentile([7], 90), 7)
        self.assertIsNone(s.percentile([], 50))


class LatencyTest(unittest.TestCase):
    def test_latency_is_seen_time_minus_the_time_the_phrase_ended(self):
        """段在录音时间线上 end 秒结束；喂音频是 1 倍速：t0 + end 的时刻这段话才“说完”。看到这行是 seen 时刻"""
        t0 = 1000.0
        lines = [{"i": 0, "start": 1.0, "end": 3.2, "text": "a"}, {"i": 1, "start": 5.0, "end": 6.0, "skipped": True},
                 {"i": 2, "start": 8.0, "end": 10.2, "text": "b"}]
        seen = {0: t0 + 3.2 + 2.5, 1: t0 + 6.0 + 0.1, 2: t0 + 10.2 + 4.0}
        r = s.latencies(lines, seen, t0, pad=0.2)
        self.assertEqual(r["n"], 2)                                  # 跳过的不算延迟
        self.assertAlmostEqual(r["values"][0], 2.5 + 0.2, places=3)   # 切段时给终点加了 0.2 秒余量，真正说完的时间要减掉
        self.assertAlmostEqual(r["values"][1], 4.0 + 0.2, places=3)
        self.assertEqual(r["skipped"], 1)
        self.assertAlmostEqual(r["skipped_seconds"], 1.0)

    def test_a_line_that_was_never_seen_is_reported(self):
        r = s.latencies([{"i": 0, "start": 1, "end": 2, "text": "a"}], {}, 0.0, pad=0.2)
        self.assertEqual(r["unseen"], 1)
        self.assertEqual(r["values"], [])

    def test_negative_latency_cannot_happen_and_is_clamped(self):
        r = s.latencies([{"i": 0, "start": 1, "end": 3, "text": "a"}], {0: 2.0}, 0.0, pad=0.5)     # 看到的时刻 2.0 早于说完的时刻 2.5
        self.assertEqual(r["values"], [0.0])


class TextOfTest(unittest.TestCase):
    def test_only_real_text_is_joined(self):
        lines = [{"text": "你好"}, {"skipped": True}, {"text": "世界"}, {"text": ""}]
        self.assertEqual(s.text_of(lines), "你好 世界")


if __name__ == "__main__":
    unittest.main()
