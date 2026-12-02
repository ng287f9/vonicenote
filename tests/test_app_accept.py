"""真机验收脚本里的纯函数（tools/realtime/accept_p1.py）：怎么在录下来的 PCM 里找“哔”声的位置"""
import array
import sys
import unittest
from pathlib import Path

import helpers as h  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "realtime"))
import accept_p1 as a  # noqa: E402

R = 16000


def tone(sec, level=12000):
    return [level if (i // 20) % 2 else -level for i in range(int(R * sec))]


def silence(sec):
    return [0] * int(R * sec)


class BurstsTest(unittest.TestCase):
    def test_finds_each_separated_burst(self):
        s = array.array("h", silence(1.0) + tone(0.4) + silence(2.0) + tone(5.0) + silence(1.5) + tone(0.4) + silence(1.0))
        b = a.bursts(s)
        self.assertEqual(len(b), 3)
        self.assertAlmostEqual(b[0][0], 1.0, delta=0.03)
        self.assertAlmostEqual(b[1][0], 3.4, delta=0.03)
        self.assertAlmostEqual(b[2][0], 9.9, delta=0.03)
        self.assertAlmostEqual(b[2][1] - b[2][0], 0.4, delta=0.05)

    def test_short_gaps_inside_speech_do_not_split_it(self):
        s = array.array("h", tone(1.0) + silence(0.3) + tone(1.0) + silence(0.3) + tone(1.0))
        self.assertEqual(len(a.bursts(s, min_gap=0.8)), 1)

    def test_quiet_noise_is_ignored_relative_to_the_loudest_part(self):
        noise = [150 if i % 2 else -150 for i in range(R * 2)]
        s = array.array("h", noise + tone(0.4) + noise)
        b = a.bursts(s)
        self.assertEqual(len(b), 1)
        self.assertAlmostEqual(b[0][0], 2.0, delta=0.03)

    def test_a_source_that_heard_nothing_returns_nothing(self):
        self.assertEqual(a.bursts(array.array("h", silence(5))), [])
        self.assertEqual(a.bursts(array.array("h", [200] * (R * 3))), [])       # 整段都很轻：当作没听到
        self.assertEqual(a.bursts(array.array("h")), [])

    def test_first_and_last_bursts_are_the_beeps_with_speech_in_between(self):
        s = array.array("h", silence(2) + tone(0.4) + silence(1.5) + tone(20) + silence(2) + tone(0.4) + silence(2))
        b = a.bursts(s)
        self.assertEqual(len(b), 3)
        self.assertAlmostEqual(b[0][0], 2.0, delta=0.03)
        self.assertAlmostEqual(b[-1][0], 2.4 + 1.5 + 20 + 2, delta=0.03)


class OffsetTest(unittest.TestCase):
    def test_offset_and_drift_from_two_recordings_of_the_same_beeps(self):
        mic = array.array("h", silence(1.0) + tone(0.4) + silence(10) + tone(0.4) + silence(1))
        sysp = array.array("h", silence(1.3) + tone(0.4) + silence(10) + tone(0.4) + silence(1))   # 系统声音晚了 0.3 秒
        r = a.compare_beeps(mic, sysp)
        self.assertAlmostEqual(r["offset_ms"], -300, delta=40)       # 负：system 比 mic 晚出现
        self.assertAlmostEqual(r["drift_ms"], 0, delta=40)

    def test_drift_is_measured_as_the_change_between_first_and_last_beep(self):
        mic = array.array("h", silence(1.0) + tone(0.4) + silence(10) + tone(0.4) + silence(1))
        sysp = array.array("h", silence(1.0) + tone(0.4) + silence(10.05) + tone(0.4) + silence(1))   # 十秒里慢了 50 毫秒
        r = a.compare_beeps(mic, sysp)
        self.assertAlmostEqual(r["drift_ms"], -50, delta=40)
        self.assertAlmostEqual(r["span_s"], 10.4, delta=0.2)

    def test_reports_why_when_a_source_did_not_hear_the_beeps(self):
        heard = array.array("h", silence(1.0) + tone(0.4) + silence(10) + tone(0.4) + silence(1))
        deaf = array.array("h", silence(12))
        r = a.compare_beeps(deaf, heard)
        self.assertIn("mic", r["error"])
        r = a.compare_beeps(heard, deaf)
        self.assertIn("system", r["error"])

    def test_needs_at_least_two_beeps(self):
        one = array.array("h", silence(1.0) + tone(0.4) + silence(1))
        self.assertIn("两个", a.compare_beeps(one, one)["error"])



class OutputSwitchTest(unittest.TestCase):
    """对齐测试要把默认输出临时切到内置扬声器（让麦克风听得到）。不管成败都必须切回去"""

    def make(self, current="瑜的AirPods Pro", fail_set=None):
        calls = []
        state = {"cur": current}

        def run(args):
            calls.append(list(args))
            if args[0] == "get":
                return state["cur"]
            if args[0] == "set":
                if fail_set and args[1] == fail_set:
                    raise RuntimeError("切换失败")
                state["cur"] = args[1]
                return args[1]
            raise AssertionError(args)
        return a.OutputSwitch(run), state, calls

    def test_switches_and_restores_on_normal_exit(self):
        sw, state, calls = self.make()
        with sw.temporarily("MacBook Air扬声器"):
            self.assertEqual(state["cur"], "MacBook Air扬声器")
        self.assertEqual(state["cur"], "瑜的AirPods Pro")

    def test_restores_even_when_the_body_raises(self):
        sw, state, calls = self.make()
        with self.assertRaises(ValueError):
            with sw.temporarily("MacBook Air扬声器"):
                raise ValueError("测试中途出错")
        self.assertEqual(state["cur"], "瑜的AirPods Pro")

    def test_already_on_the_target_changes_nothing(self):
        sw, state, calls = self.make(current="MacBook Air扬声器")
        with sw.temporarily("MacBook Air扬声器"):
            pass
        self.assertEqual([c[0] for c in calls], ["get"])

    def test_a_failed_switch_does_not_run_the_body_and_nothing_changes(self):
        sw, state, calls = self.make(fail_set="MacBook Air扬声器")
        ran = []
        with self.assertRaises(RuntimeError):
            with sw.temporarily("MacBook Air扬声器"):
                ran.append(1)
        self.assertEqual(ran, [])
        self.assertEqual(state["cur"], "瑜的AirPods Pro")

    def test_restore_failure_is_reported_not_swallowed(self):
        sw, state, calls = self.make()
        real = sw.run

        def run(args):
            if args[0] == "set" and args[1] == "瑜的AirPods Pro":
                raise RuntimeError("恢复失败")
            return real(args)
        sw.run = run
        with self.assertRaises(RuntimeError) as cm:
            with sw.temporarily("MacBook Air扬声器"):
                pass
        self.assertIn("瑜的AirPods Pro", str(cm.exception))      # 报错里要写清楚原来是什么，用户才能手动切回去

    def test_exitstack_restores_when_something_between_fails_and_close_twice_is_harmless(self):
        """验收脚本用 ExitStack 保证恢复：中途抛错、或者正常流程里已经 close 过一次，都不会出问题"""
        from contextlib import ExitStack
        sw, state, calls = self.make()
        stack = ExitStack()
        try:
            stack.enter_context(sw.temporarily("MacBook Air扬声器"))
            self.assertEqual(state["cur"], "MacBook Air扬声器")
            raise RuntimeError("播放中途出错")
        except RuntimeError:
            pass
        finally:
            stack.close()
        self.assertEqual(state["cur"], "瑜的AirPods Pro")
        stack.close()                                   # 再关一次：什么都不会发生
        self.assertEqual(state["cur"], "瑜的AirPods Pro")
        self.assertEqual([c for c in calls if c[0] == "set"], [["set", "MacBook Air扬声器"], ["set", "瑜的AirPods Pro"]])


import random  # noqa: E402


def speechlike(seconds, seed=1, rate=R):
    """像说话一样一阵一阵起伏的噪声（包络有结构，互相关才有意义）"""
    rnd = random.Random(seed)
    out, level = [], 0.0
    for i in range(int(seconds * rate)):
        if i % (rate // 6) == 0:                           # 约 6 次/秒换一个目标音量
            level = rnd.choice([0.0, 0.2, 0.5, 0.9, 0.5, 0.1])
        out.append(int(9000 * level * (rnd.random() * 2 - 1)))
    return out


def delayed(sig, sec, noise=0.0, gain=1.0, seed=7, stretch=0.0):
    """把信号延后 sec 秒、乘增益、加底噪；stretch>0：整体拉长（模拟采样钟慢，每秒多出 stretch 秒）"""
    rnd = random.Random(seed)
    if stretch:
        n_out = int(len(sig) * (1 + stretch))
        sig = [sig[min(len(sig) - 1, int(i / (1 + stretch)))] for i in range(n_out)]
    pad = [0] * int(sec * R)
    body = [int(x * gain + noise * 9000 * (rnd.random() * 2 - 1)) for x in pad + sig]
    return array.array("h", [max(-32768, min(32767, x)) for x in body])


class AlignTest(unittest.TestCase):
    def test_finds_a_known_delay_despite_noise_and_lower_volume(self):
        base = speechlike(60)
        system = array.array("h", base)
        mic = delayed(base, 0.30, noise=0.15, gain=0.25)             # mic 比 system 晚 0.3 秒、轻得多、有底噪
        r = a.compare_alignment(mic, system)
        self.assertNotIn("error", r, r)
        self.assertAlmostEqual(r["offset_ms"], 300, delta=30)
        self.assertAlmostEqual(r["drift_ms"], 0, delta=30)

    def test_negative_delay_means_the_mic_is_earlier(self):
        base = speechlike(60, seed=3)
        system = delayed(base, 0.5)
        mic = array.array("h", base)
        r = a.compare_alignment(mic, system)
        self.assertAlmostEqual(r["offset_ms"], -500, delta=30)

    def test_measures_drift_when_one_clock_runs_slow(self):
        base = speechlike(70, seed=5)
        system = array.array("h", base)
        mic = delayed(base, 0.2, noise=0.1, gain=0.4, stretch=0.002)    # 每秒慢 2 毫秒：50 秒里 100 毫秒
        r = a.compare_alignment(mic, system)
        self.assertNotIn("error", r, r)
        self.assertAlmostEqual(r["drift_ms"], 100, delta=40)
        self.assertGreater(r["span_s"], 25)

    def test_unrelated_signals_are_reported_not_guessed(self):
        r = a.compare_alignment(array.array("h", speechlike(60, seed=11)), array.array("h", speechlike(60, seed=12)))
        self.assertIn("error", r)

    def test_a_silent_source_is_reported(self):
        r = a.compare_alignment(array.array("h", [0] * R * 60), array.array("h", speechlike(60)))
        self.assertIn("error", r)
        self.assertIn("mic", r["error"])

    def test_too_short_recordings_are_reported(self):
        r = a.compare_alignment(array.array("h", speechlike(10)), array.array("h", speechlike(10)))
        self.assertIn("太短", r["error"])

    def test_envelope_normalisation_ignores_overall_gain(self):
        x = speechlike(5)
        e1 = a.envelope(array.array("h", x))
        e2 = a.envelope(array.array("h", [v // 4 for v in x]))
        self.assertEqual(len(e1), len(e2))
        self.assertAlmostEqual(sum(e1) / len(e1), 0, places=6)                # 去均值
        self.assertAlmostEqual(sum(v * v for v in e1) / len(e1), 1, places=3)    # 单位方差
        self.assertLess(max(abs(p - q) for p, q in zip(e1, e2)), 0.35)          # 放大缩小 4 倍，形状基本不变

    def test_alignment_does_not_depend_on_how_loud_each_source_is(self):
        """真实情况：system 是直接抓的（很响、很干净），mic 是隔空录的（轻、有底噪）。差 30 倍音量也要找到同一个延迟"""
        base = speechlike(60, seed=9)
        loud = array.array("h", [max(-32768, min(32767, v * 3)) for v in base])
        quiet = delayed([v // 10 for v in base], 0.25, noise=0.02, gain=1.0)
        r = a.compare_alignment(quiet, loud)
        self.assertNotIn("error", r, r)
        self.assertAlmostEqual(r["offset_ms"], 250, delta=30)


if __name__ == "__main__":
    unittest.main()
