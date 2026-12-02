"""tools/realtime/bench_live.py 里不需要模型的部分：错误率、选范围、统计、找转写稿"""
import sys
import tempfile
import unittest
from pathlib import Path

import helpers as h  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "realtime"))
import bench_live as b  # noqa: E402


class ErrorRateTest(unittest.TestCase):
    def test_identical_is_zero(self):
        self.assertEqual(b.error_rate("我们需要等它的反馈", "我们需要等它的反馈"), 0.0)
        self.assertEqual(b.error_rate("Hello world", "hello  WORLD"), 0.0)

    def test_chinese_is_counted_per_character_and_ignores_punctuation(self):
        self.assertEqual(b.error_rate("你好，世界。", "你好世界"), 0.0)
        self.assertAlmostEqual(b.error_rate("你好世界", "你好地球"), 0.5)       # 两个字不同 / 4
        self.assertAlmostEqual(b.error_rate("你好世界", "你好"), 0.5)           # 少两个字
        self.assertAlmostEqual(b.error_rate("你好", "你好世界啊"), 1.5)         # 多出来的也算错，可以超过 100%

    def test_other_languages_are_counted_per_word(self):
        self.assertAlmostEqual(b.error_rate("we replace the final flight", "we replaced the final flight"), 0.2)
        self.assertAlmostEqual(b.error_rate("a b c d", ""), 1.0)

    def test_fullwidth_and_case_are_normalised(self):
        self.assertEqual(b.error_rate("ＤＳＧ report", "dsg REPORT"), 0.0)

    def test_empty_reference_does_not_divide_by_zero(self):
        self.assertEqual(b.error_rate("", "随便什么"), 0.0)
        self.assertEqual(b.error_rate("，。", "abc"), 0.0)


class WindowTest(unittest.TestCase):
    UTTS = [{"start": 100, "end": 110, "text": "太早"}, {"start": 125, "end": 135, "text": "第一句"},
            {"start": 140, "end": 150, "text": "第二句"}, {"start": 170, "end": 190, "text": "跨出范围"}]

    def test_only_whole_sentences_inside_the_range(self):
        s, e, ref = b.pick_window(self.UTTS, 120, 60)   # 范围 120–180
        self.assertEqual((s, e, ref), (125, 150, "第一句 第二句"))

    def test_none_when_nothing_fits(self):
        self.assertIsNone(b.pick_window(self.UTTS, 300, 60))
        self.assertIsNone(b.pick_window([], 0, 60))


class SummaryTest(unittest.TestCase):
    def test_speed_is_speech_seconds_over_recognition_time(self):
        st = b.summarize([2.0, 4.0, 3.0], 27.0)
        self.assertEqual((st["segments"], st["max"], st["total"]), (3, 4.0, 9.0))
        self.assertAlmostEqual(st["mean"], 3.0)
        self.assertAlmostEqual(st["speed"], 3.0)      # 27 秒语音用了 9 秒 = 3 倍实时

    def test_empty_does_not_crash(self):
        self.assertEqual(b.summarize([], 0)["speed"], 0.0)


class FindTranscriptTest(unittest.TestCase):
    def test_needs_a_unique_match(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for n in ("2026-12-01_0720_a", "2026-12-01_1101_b", "no-json"):
                (root / n).mkdir()
                if n != "no-json":
                    (root / n / "transcript.json").write_text("{}")
            self.assertEqual(b.find_transcript(root, "0720").name, "2026-12-01_0720_a")
            for key in ("2026-12-01", "nope", "no-json"):   # 匹配到多份 / 没有 / 目录里没有 transcript.json
                with self.assertRaises(SystemExit):
                    b.find_transcript(root, key)


if __name__ == "__main__":
    unittest.main()
