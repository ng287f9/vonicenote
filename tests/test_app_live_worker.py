"""实时识别进程（voicenote/live_worker.py）的纯逻辑：切段、读两路 PCM 并对齐混音、音频缓冲、幻觉过滤、主循环。
用假的语音检测器和假的识别器，不需要 numpy / mlx / 模型。真实模型的集成测试在 test_app_live_worker_real.py（没有 mlx 时跳过）。"""
import array
import json
import os
import unittest
from pathlib import Path

import helpers as h
from voicenote import live_worker as w

CS = w.CHUNK_S      # 一个概率对应多少秒（512 样本 / 16 kHz = 0.032）


def probs(pattern):
    """pattern 是 [(秒数, 概率)]，展开成每个 chunk 一个概率"""
    out = []
    for sec, p in pattern:
        out += [p] * round(sec / CS)
    return out


class SegmenterTest(unittest.TestCase):
    def feed_all(self, seg, pattern, t0=0.0):
        out = []
        ps = probs(pattern)
        for i in range(0, len(ps), 16):          # 每 0.5 秒（16 个 chunk）喂一次，和真实一样
            out += seg.feed(ps[i:i + 16], t0 + i * CS)
        return out

    def test_a_pause_of_half_a_second_ends_the_segment(self):
        s = w.Segmenter()
        out = self.feed_all(s, [(1.0, 0.0), (2.0, 0.9), (0.8, 0.0), (1.0, 0.9), (1.0, 0.0)])
        self.assertEqual(len(out), 2)
        (a0, a1), (b0, b1) = out
        self.assertAlmostEqual(a0, 1.0 - w.PAD, delta=0.07)       # 起点前留一点余量
        self.assertAlmostEqual(a1, 3.0 + w.PAD, delta=0.07)
        self.assertAlmostEqual(b0, 3.8 - w.PAD, delta=0.1)
        self.assertGreaterEqual(b0, a1 - 1e-9)                     # 两段不重叠

    def test_a_short_pause_inside_speech_does_not_split(self):
        s = w.Segmenter()
        out = self.feed_all(s, [(1.0, 0.9), (0.3, 0.0), (1.0, 0.9), (1.5, 0.0)])
        self.assertEqual(len(out), 1)

    def test_very_short_noise_is_dropped(self):
        s = w.Segmenter()
        out = self.feed_all(s, [(1.0, 0.0), (0.2, 0.9), (2.0, 0.0)])
        self.assertEqual(out, [])

    def test_long_speech_is_cut_at_the_maximum_length(self):
        s = w.Segmenter(max_len=15.0)
        out = self.feed_all(s, [(40.0, 0.9), (1.0, 0.0)])
        self.assertGreaterEqual(len(out), 3)
        for a, b in out:
            self.assertLessEqual(b - a, 15.0 + 2 * w.PAD + 0.1)
        for (a0, a1), (b0, b1) in zip(out, out[1:]):
            self.assertGreaterEqual(b0, a1 - 1e-9)

    def test_nothing_is_lost_at_the_cut_the_next_segment_starts_where_the_last_ended(self):
        s = w.Segmenter(max_len=10.0)
        out = self.feed_all(s, [(25.0, 0.9), (1.0, 0.0)])
        covered = sum(b - a for a, b in out)
        self.assertGreater(covered, 24.0)

    def test_hysteresis_a_dip_between_the_two_thresholds_keeps_speech_going(self):
        s = w.Segmenter()
        out = self.feed_all(s, [(1.0, 0.9), (2.0, 0.42), (1.0, 0.9), (1.5, 0.0)])      # 0.42：低于开始阈值、高于结束阈值
        self.assertEqual(len(out), 1)

    def test_flush_closes_the_open_segment(self):
        s = w.Segmenter()
        out = self.feed_all(s, [(1.0, 0.0), (3.0, 0.9)])
        self.assertEqual(out, [])
        out = s.flush(4.0)
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0][1], 4.0, delta=0.3)
        self.assertEqual(s.flush(4.5), [])

    def test_chunks_arriving_in_different_sizes_give_the_same_result(self):
        pat = [(1.0, 0.0), (2.0, 0.9), (0.8, 0.0), (1.0, 0.9), (1.0, 0.0)]
        a = self.feed_all(w.Segmenter(), pat)
        s = w.Segmenter()
        b, ps = [], probs(pat)
        for i in range(0, len(ps), 7):
            b += s.feed(ps[i:i + 7], i * CS)
        self.assertEqual(len(a), len(b))
        for x, y in zip(a, b):
            self.assertAlmostEqual(x[0], y[0], places=6)
            self.assertAlmostEqual(x[1], y[1], places=6)


def write_pcm(path, samples, mode="wb"):
    with open(path, mode) as f:
        f.write(array.array("h", samples).tobytes())


class ReaderTest(h.AppTestCase):
    def reader(self, delays, **kw):
        d = self.tmp / "s"
        d.mkdir(exist_ok=True)
        return w.Reader(d, delays, clock=kw.pop("clock", lambda: 0.0), **kw), d

    def test_one_source_is_cut_into_half_second_blocks(self):
        r, d = self.reader({"mic": 0.0})
        write_pcm(d / "mic.pcm", [100] * 20000)                    # 1.25 秒
        blocks = r.read_blocks()
        self.assertEqual([round(t, 2) for t, _ in blocks], [0.0, 0.5])      # 只给整块；剩下的 0.25 秒等下次
        self.assertEqual(len(blocks[0][1]), 8000)
        write_pcm(d / "mic.pcm", [100] * 4000, "ab")
        blocks = r.read_blocks()
        self.assertEqual([round(t, 2) for t, _ in blocks], [1.0])

    def test_two_sources_are_added_and_the_later_one_is_delayed(self):
        r, d = self.reader({"mic": 0.0, "system": 0.5})                # system 比 mic 晚 0.5 秒
        write_pcm(d / "mic.pcm", [1000] * 16000)                       # 1 秒
        write_pcm(d / "system.pcm", [200] * 8000)                      # 0.5 秒（对应混音时间线的 0.5–1.0 秒）
        blocks = r.read_blocks()
        self.assertEqual(len(blocks), 2)
        self.assertEqual(set(blocks[0][1]), {1000})                    # 0–0.5 秒：只有 mic（system 还没开始）
        self.assertEqual(set(blocks[1][1]), {1200})                    # 0.5–1.0 秒：两路相加

    def test_sum_is_clipped_not_wrapped(self):
        r, d = self.reader({"mic": 0.0, "system": 0.0})
        write_pcm(d / "mic.pcm", [30000] * 8000)
        write_pcm(d / "system.pcm", [30000] * 8000)
        (t, b), = r.read_blocks()
        self.assertEqual(set(b), {32767})
        write_pcm(d / "mic.pcm", [-30000] * 8000, "ab")
        write_pcm(d / "system.pcm", [-30000] * 8000, "ab")
        (t, b), = r.read_blocks()
        self.assertEqual(set(b), {-32768})

    def test_waits_for_the_slower_source(self):
        r, d = self.reader({"mic": 0.0, "system": 0.0})
        write_pcm(d / "mic.pcm", [1] * 16000)
        write_pcm(d / "system.pcm", [1] * 8000)                        # system 只到 0.5 秒
        self.assertEqual(len(r.read_blocks()), 1)
        write_pcm(d / "system.pcm", [1] * 8000, "ab")
        self.assertEqual(len(r.read_blocks()), 1)

    def test_a_stalled_source_does_not_block_the_other_forever(self):
        clock = {"t": 0.0}
        r, d = self.reader({"mic": 0.0, "system": 0.0}, clock=lambda: clock["t"], stall_s=3.0)
        write_pcm(d / "mic.pcm", [5] * 8000)
        write_pcm(d / "system.pcm", [5] * 8000)
        self.assertEqual(len(r.read_blocks()), 1)
        write_pcm(d / "mic.pcm", [5] * 16000, "ab")                    # mic 继续；system 不动了
        self.assertEqual(r.read_blocks(), [])                          # 刚停：先等
        clock["t"] = 4.0
        blocks = r.read_blocks()
        self.assertEqual(len(blocks), 2)                               # 过了 3 秒：不再等 system，用 mic 的
        self.assertEqual(set(blocks[0][1]), {5})

    def test_a_source_marked_dead_is_not_waited_for(self):
        r, d = self.reader({"mic": 0.0, "system": 0.0})
        write_pcm(d / "mic.pcm", [5] * 16000)
        write_pcm(d / "system.pcm", [5] * 8000)
        r.mark_dead("system")
        self.assertEqual(len(r.read_blocks()), 2)

    def test_a_source_that_never_started_is_waited_for_a_while_then_given_up(self):
        """system 的文件一直不存在（比如那一路启动失败）：先等（不凭残缺的一路就开始混，免得另一路补上时前面已经切错了），
        等了 stall_s×3 秒还没有，就只用 mic 继续，不会一直卡住"""
        clock = {"t": 0.0}
        r, d = self.reader({"mic": 0.0, "system": 0.0}, clock=lambda: clock["t"], stall_s=3.0)
        self.assertEqual(r.read_blocks(), [])                          # 什么文件都没有：什么都不给，也不报错
        write_pcm(d / "mic.pcm", [1] * 8000)
        self.assertEqual(r.read_blocks(), [])                          # 只有 mic：先等
        clock["t"] = 5.0
        self.assertEqual(r.read_blocks(), [])
        clock["t"] = 10.0                                              # 超过 9 秒：放弃等 system
        self.assertEqual(len(r.read_blocks()), 1)

    def test_missing_files_give_nothing_and_do_not_crash(self):
        r, d = self.reader({"mic": 0.0})
        self.assertEqual(r.read_blocks(), [])
        write_pcm(d / "mic.pcm", [1] * 8000)
        self.assertEqual(len(r.read_blocks()), 1)

    def test_odd_byte_while_the_file_is_being_written_is_ignored(self):
        r, d = self.reader({"mic": 0.0})
        (d / "mic.pcm").write_bytes(array.array("h", [7] * 8000).tobytes() + b"\x01")
        self.assertEqual(len(r.read_blocks()), 1)

    def test_flush_returns_the_partial_tail(self):
        r, d = self.reader({"mic": 0.0})
        write_pcm(d / "mic.pcm", [9] * 12000)
        r.read_blocks()
        tail = r.flush()
        self.assertEqual(len(tail), 1)
        self.assertAlmostEqual(tail[0][0], 0.5)
        self.assertEqual(len(tail[0][1]), 4000)
        self.assertEqual(r.flush(), [])

    def test_end_time_tracks_what_has_been_returned(self):
        r, d = self.reader({"mic": 0.0})
        self.assertEqual(r.end_time, 0.0)
        write_pcm(d / "mic.pcm", [1] * 24000)
        r.read_blocks()
        self.assertAlmostEqual(r.end_time, 1.5)


class AudioStoreTest(unittest.TestCase):
    def test_slice_by_time_and_trim(self):
        st = w.AudioStore()
        st.append(0.0, array.array("h", range(8000)))
        st.append(0.5, array.array("h", range(8000, 16000)))
        s = st.slice(0.25, 0.75)
        self.assertEqual(len(s), 8000)
        self.assertEqual(s[0], 4000)
        self.assertEqual(s[-1], 11999)
        st.trim(0.5)
        self.assertEqual(len(st.slice(0.0, 2.0)), 8000)             # 0.5 秒之前的已经丢了
        self.assertEqual(st.slice(0.0, 2.0)[0], 8000)

    def test_slice_outside_the_range_is_clamped(self):
        st = w.AudioStore()
        st.append(1.0, array.array("h", [1] * 8000))
        self.assertEqual(len(st.slice(0.0, 5.0)), 8000)
        self.assertEqual(len(st.slice(10.0, 11.0)), 0)

    def test_recent_returns_the_last_seconds(self):
        st = w.AudioStore()
        for i in range(10):
            st.append(i * 0.5, array.array("h", [i] * 8000))
        r = st.recent(1.0)
        self.assertEqual(len(r), 16000)
        self.assertEqual(r[-1], 9)


class HallucinationTest(unittest.TestCase):
    def test_normal_speech_is_kept(self):
        self.assertFalse(w.looks_hallucinated("今天我们讨论一下项目计划。", [{"no_speech_prob": 0.05, "avg_logprob": -0.3, "compression_ratio": 1.4}]))

    def test_empty_or_punctuation_only(self):
        for t in ("", "   ", "。。。", "…", "，"):
            self.assertTrue(w.looks_hallucinated(t, []), repr(t))

    def test_probably_no_speech_and_low_confidence(self):
        self.assertTrue(w.looks_hallucinated("谢谢观看", [{"no_speech_prob": 0.9, "avg_logprob": -1.4, "compression_ratio": 1.0}]))

    def test_confident_text_with_some_no_speech_probability_is_kept(self):
        self.assertFalse(w.looks_hallucinated("好的", [{"no_speech_prob": 0.7, "avg_logprob": -0.2, "compression_ratio": 1.0}]))

    def test_repeated_phrase_loop(self):
        self.assertTrue(w.looks_hallucinated("这是这是这是这是这是这是这是这是这是这是", [{"no_speech_prob": 0.1, "avg_logprob": -0.5, "compression_ratio": 4.0}]))
        self.assertTrue(w.looks_hallucinated("Thank you. " * 12, [{"no_speech_prob": 0.1, "avg_logprob": -0.5, "compression_ratio": 5.0}]))

    def test_a_real_repeat_in_speech_is_not_dropped(self):
        self.assertFalse(w.looks_hallucinated("对对对，是的是的。", [{"no_speech_prob": 0.1, "avg_logprob": -0.4, "compression_ratio": 1.8}]))


class EnergyDetector:
    """假的语音检测器：音量大就是语音（0.9），否则 0。接口和真的一样：给最近的音频和要取的新 chunk 数"""

    def probs(self, recent, n):
        out = []
        for i in range(n):
            seg = recent[len(recent) - (n - i) * w.CHUNK: len(recent) - (n - i - 1) * w.CHUNK]
            out.append(0.9 if seg and max(abs(x) for x in seg) > 1000 else 0.0)
        return out


class FakeRecognizer:
    def __init__(self, clock=None, take=0.0):
        self.calls, self.clock, self.take = [], clock, take
        self.fail_on = set()
        self.reply = None

    def transcribe(self, audio, language, prompt):
        self.calls.append((len(audio) / w.RATE, language))
        if self.clock:
            self.clock.t += self.take
        if len(self.calls) in self.fail_on:
            raise RuntimeError("识别坏了")
        if self.reply is not None:
            return self.reply(len(self.calls), audio)
        return f"第{len(self.calls)}句", "zh", [{"no_speech_prob": 0.05, "avg_logprob": -0.3, "compression_ratio": 1.2}]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def sound(sec, level=8000):
    return [level] * int(sec * w.RATE)


def quiet(sec):
    return [0] * int(sec * w.RATE)


class WorkerCase(h.AppTestCase):
    def make(self, delays=None, **kw):
        from voicenote import live
        self.sdir = self.tmp / "live" / "20261202-103000-ab12"
        self.sdir.mkdir(parents=True)
        self.meta = {"sid": self.sdir.name, "state": "recording", "language": "zh", "started_wall": 1000.0,
                     "server_pid": os.getpid(),
                     "sources": {"mic": {"first_data": 5.0, "first_data_wall": 1001.0, "exit": None}}}
        live.write_meta(self.sdir, self.meta)
        self.clock = Clock()
        self.rec = FakeRecognizer(clock=self.clock, take=kw.pop("take", 0.0))
        reader = w.Reader(self.sdir, delays or {"mic": 0.0}, clock=self.clock)
        self.worker = w.Worker(self.sdir, {"language": "zh", "live_max_lag": kw.pop("max_lag", 30)}, reader, EnergyDetector(), self.rec,
                               clock=self.clock, sleep=self.clock.sleep, display_offset=1.0, model="m", **kw)
        return self.worker

    def feed(self, samples):
        with open(self.sdir / "mic.pcm", "ab") as f:
            f.write(array.array("h", samples).tobytes())

    def lines(self):
        p = self.sdir / "text.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def run_until_idle(self, limit=200):
        for _ in range(limit):
            if not self.worker.step():
                break

    def set_state(self, state):
        from voicenote import live
        self.meta["state"] = state
        live.write_meta(self.sdir, self.meta)


class WorkerLoopTest(WorkerCase):
    def test_speech_between_pauses_becomes_text_lines_with_session_times(self):
        wk = self.make()
        self.feed(quiet(1.0) + sound(2.0) + quiet(1.0) + sound(1.5) + quiet(1.0))
        self.run_until_idle()
        L = self.lines()
        self.assertEqual([x["text"] for x in L], ["第1句", "第2句"])
        self.assertEqual([x["i"] for x in L], [0, 1])
        self.assertAlmostEqual(L[0]["start"], 1.0 - w.PAD + 1.0, delta=0.1)       # + display_offset：和页面的计时对得上
        self.assertAlmostEqual(L[0]["end"], 3.0 + w.PAD + 1.0, delta=0.15)
        self.assertEqual(L[0]["lang"], "zh")
        self.assertGreater(L[1]["start"], L[0]["end"] - 1e-6)

    def test_a_backlog_larger_than_the_vad_context_loses_nothing(self):
        """识别一段要几秒，期间音频一直在录：下一次读到的可能是十几秒。检测器一次只看最近 3 秒，
        不分批的话前面的会被漏掉（第一版就这样漏了一整句）"""
        wk = self.make()
        self.feed(quiet(0.5) + sound(1.5) + quiet(1.0) + sound(2.0) + quiet(1.0) + sound(1.0) + quiet(1.0) + sound(1.0) + quiet(1.5))
        self.run_until_idle()
        self.assertEqual(len(self.lines()), 4)
        starts = [x["start"] for x in self.lines()]
        self.assertEqual(starts, sorted(starts))

    def test_recognizer_gets_exactly_the_segment_audio_and_the_session_language(self):
        self.make()
        self.feed(quiet(0.5) + sound(2.0) + quiet(1.5))
        self.run_until_idle()
        (dur, lang), = self.rec.calls
        self.assertAlmostEqual(dur, 2.0 + 2 * w.PAD, delta=0.2)
        self.assertEqual(lang, "zh")

    def test_text_that_was_written_is_never_changed_later(self):
        self.make()
        self.feed(quiet(0.5) + sound(1.5) + quiet(1.0))
        self.run_until_idle()
        first = (self.sdir / "text.jsonl").read_text()
        self.feed(quiet(0.5) + sound(1.5) + quiet(1.0))
        self.run_until_idle()
        self.assertTrue((self.sdir / "text.jsonl").read_text().startswith(first))      # 只追加

    def test_hallucinations_are_not_written(self):
        self.make()
        self.rec.reply = lambda n, a: ("谢谢观看", "zh", [{"no_speech_prob": 0.9, "avg_logprob": -1.5, "compression_ratio": 1.0}])
        self.feed(quiet(0.5) + sound(1.5) + quiet(1.0))
        self.run_until_idle()
        self.assertEqual(self.lines(), [])

    def test_a_recognizer_error_costs_one_segment_not_the_worker(self):
        self.make()
        self.rec.fail_on = {1}
        self.feed(quiet(0.5) + sound(1.5) + quiet(1.0) + sound(1.5) + quiet(1.0))
        self.run_until_idle()
        self.assertEqual([x["text"] for x in self.lines()], ["第2句"])
        st = json.loads((self.sdir / "worker.json").read_text())
        self.assertIn("识别坏了", st["error"])
        self.assertEqual(st["errors"], 1)

    def test_scattered_errors_never_stop_a_long_session(self):
        """开几个小时的会，偶尔一段识别失败是正常的：只有“连续”出错才停，错误之间有成功就从头数"""
        wk = self.make()
        self.rec.fail_on = {1, 3, 5, 7, 9, 11, 13, 15}              # 16 段里错 8 次，但从不连续
        for _ in range(16):
            self.feed(sound(1.0) + quiet(1.0))
        self.run_until_idle(800)
        self.assertFalse(wk.finished)
        self.assertEqual(len(self.lines()), 8)
        self.assertEqual(wk.errors, 8)

    def test_too_many_errors_in_a_row_stops_the_worker_with_a_reason(self):
        wk = self.make()
        self.rec.fail_on = set(range(1, 100))
        for _ in range(8):
            self.feed(sound(1.0) + quiet(1.0))
        self.run_until_idle(500)
        self.assertTrue(wk.finished)
        st = json.loads((self.sdir / "worker.json").read_text())
        self.assertEqual(st["state"], "failed")
        self.assertIn("识别坏了", st["error"])

    def test_heartbeat_is_written_with_progress(self):
        wk = self.make()
        self.feed(quiet(0.5) + sound(1.5) + quiet(1.0))
        self.run_until_idle()
        wk.heartbeat(force=True)
        st = json.loads((self.sdir / "worker.json").read_text())
        self.assertEqual((st["pid"], st["model"], st["state"]), (os.getpid(), "m", "running"))
        self.assertEqual(st["segments"], 1)
        self.assertAlmostEqual(st["processed_to"], 3.0, delta=0.6)
        self.assertAlmostEqual(st["ts"], self.clock.t, delta=1)

    def test_it_waits_instead_of_busy_looping_when_there_is_nothing_to_do(self):
        wk = self.make()
        self.assertFalse(wk.step())            # 没有数据：返回 False，调用方去睡


class WorkerLagTest(WorkerCase):
    def test_when_recognition_is_slower_than_speech_old_segments_are_skipped_not_queued_forever(self):
        wk = self.make(take=10.0, max_lag=15)
        for _ in range(12):                    # 12 段、每段说 1.5 秒；识别一段要 10 秒（假时钟）
            self.feed(sound(1.5) + quiet(1.0))
        self.run_until_idle(500)
        L = self.lines()
        skipped = [x for x in L if x.get("skipped")]
        done = [x for x in L if not x.get("skipped")]
        self.assertTrue(skipped, "识别比说话慢得多，应该有被跳过的段")
        self.assertTrue(done, "至少识别了一部分")
        self.assertEqual([x["i"] for x in L], list(range(len(L))))          # 编号连续
        for x in skipped:
            self.assertTrue(x["end"] > x["start"])
            self.assertNotIn("text", x)
        st = json.loads((self.sdir / "worker.json").read_text())
        self.assertGreater(st["skipped_seconds"], 3)

    def test_the_maximum_segment_length_comes_from_the_config(self):
        wk = self.make()
        self.assertEqual(wk.seg.max_len, 10.0)
        from voicenote import live
        wk2 = w.Worker(self.sdir, {"language": "zh", "live_max_segment": 6}, wk.reader, EnergyDetector(), self.rec)
        self.assertEqual(wk2.seg.max_len, 6.0)

    def test_nothing_is_skipped_when_recognition_keeps_up(self):
        self.make(take=1.0, max_lag=15)
        for _ in range(6):
            self.feed(sound(1.5) + quiet(1.0))
        self.run_until_idle(300)
        self.assertEqual([x for x in self.lines() if x.get("skipped")], [])
        self.assertEqual(len(self.lines()), 6)

    def test_lag_is_reported(self):
        wk = self.make(take=3.0, max_lag=60)
        for _ in range(4):
            self.feed(sound(1.5) + quiet(1.0))
        wk.step()
        wk.heartbeat(force=True)
        st = json.loads((self.sdir / "worker.json").read_text())
        self.assertIn("lag", st)
        self.assertGreaterEqual(st["lag"], 0)


class WorkerEndTest(WorkerCase):
    def test_when_the_session_stops_the_open_segment_is_flushed_and_the_worker_finishes(self):
        wk = self.make()
        self.feed(quiet(0.5) + sound(2.0))             # 话还没说完就结束了
        self.run_until_idle()
        self.assertEqual(self.lines(), [])             # 还在说：没切
        self.set_state("stopping")
        wk.check_session(force=True)
        self.run_until_idle()
        self.assertEqual([x["text"] for x in self.lines()], ["第1句"])
        self.assertTrue(wk.finished)
        self.assertEqual(json.loads((self.sdir / "worker.json").read_text())["state"], "finished")

    def test_every_non_recording_state_ends_the_worker(self):
        for state in ("stopping", "finalizing", "saved", "done", "interrupted", "failed", "discarded"):
            wk = self.make()
            self.feed(quiet(0.5) + sound(1.0) + quiet(1.0))
            self.set_state(state)
            wk.check_session(force=True)
            self.run_until_idle()
            self.assertTrue(wk.finished, state)
            import shutil
            shutil.rmtree(self.sdir)

    def test_unreadable_meta_does_not_end_the_worker_right_away(self):
        wk = self.make()
        (self.sdir / "meta.json").write_text("{坏的")
        wk.check_session(force=True)
        self.assertFalse(wk.finished)
        for _ in range(wk.META_FAILS):
            wk.check_session(force=True)
        self.assertTrue(wk.finished)                   # 连续读不了才算（写 meta 的瞬间可能读到半截）

    def test_a_dead_server_ends_the_worker(self):
        wk = self.make()
        wk.server_alive = lambda: False
        wk.check_session(force=True)
        self.assertTrue(wk.finished)

    def test_a_source_whose_process_exited_is_not_waited_for(self):
        wk = self.make(delays={"mic": 0.0, "system": 0.0})
        self.meta["sources"]["system"] = {"first_data": 5.0, "first_data_wall": 1001.0, "exit": 1}
        from voicenote import live
        live.write_meta(self.sdir, self.meta)
        self.feed(quiet(0.5) + sound(1.5) + quiet(1.0))            # system 文件根本没有
        wk.check_session(force=True)
        self.run_until_idle()
        self.assertEqual(len(self.lines()), 1)

    def test_flush_deadline_stops_processing_pending_segments(self):
        wk = self.make(take=10.0)
        for _ in range(6):
            self.feed(sound(1.5) + quiet(1.0))
        self.run_until_idle(3)
        self.set_state("stopping")
        wk.check_session(force=True)
        self.run_until_idle(100)
        self.assertTrue(wk.finished)
        self.assertLess(len(self.rec.calls), 6)         # 结束时只给 FINISH_S 秒收尾，没处理完的就算了（完整转写里有）


class SegmenterQuietCutTest(unittest.TestCase):
    """审查必须改 7：满了最长长度要强制切时，别在固定的第 N 秒硬切（会把正在说的词劈开、识别成别的字），
    在最近几秒里最安静的地方切"""

    def feed(self, seg, pat):
        out, ps = [], probs(pat)
        for i in range(0, len(ps), 16):
            out += seg.feed(ps[i:i + 16], i * CS)
        return out

    def test_the_forced_cut_lands_on_the_quietest_moment_in_the_last_seconds(self):
        s = w.Segmenter(max_len=10.0)
        # 一直在说，但 7.0–7.2 秒之间概率掉到 0.38（词与词之间的小缝，高于“结束”阈值 0.35 所以不算停顿）
        out = self.feed(s, [(7.0, 0.95), (0.2, 0.38), (6.0, 0.95), (1.0, 0.0)])
        self.assertGreaterEqual(len(out), 2)
        first_end = out[0][1] - w.PAD
        self.assertAlmostEqual(first_end, 7.1, delta=0.25)           # 切在小缝里，不是第 10 秒
        for (a0, a1), (b0, b1) in zip(out, out[1:]):
            self.assertGreaterEqual(b0, a1 - 1e-9)                    # 不重叠

    def test_nothing_is_lost_across_a_quiet_cut(self):
        s = w.Segmenter(max_len=10.0)
        out = self.feed(s, [(7.0, 0.95), (0.2, 0.38), (13.0, 0.95), (1.0, 0.0)])
        covered = 0.0
        last = None
        for a, b in out:
            covered += b - a
            if last is not None:
                self.assertLessEqual(a - last, 0.02, "两段之间不能留空档")
            last = b
        self.assertGreater(covered, 20.0)

    def test_without_any_dip_it_still_cuts_at_the_maximum_length(self):
        s = w.Segmenter(max_len=10.0)
        out = self.feed(s, [(25.0, 0.95), (1.0, 0.0)])
        for a, b in out[:-1]:
            self.assertLessEqual(b - a, 10.0 + 2 * w.PAD + 0.1)
        self.assertGreaterEqual(len(out), 3)

    def test_the_cut_never_makes_a_segment_shorter_than_the_minimum(self):
        s = w.Segmenter(max_len=10.0, min_speech=0.3)
        out = self.feed(s, [(0.1, 0.95), (0.2, 0.38), (14.0, 0.95), (1.0, 0.0)])         # 缝在最开头
        for a, b in out:
            self.assertGreaterEqual(b - a, 0.3)


class WorkerResumeTest(WorkerCase):
    """审查必须改 1 和 4：识别进程被重启后要接着做，不是从头重放；上一个进程被打断时可能留下半行"""

    def prior_run(self, n_segments=4):
        wk = self.make()
        for _ in range(n_segments):
            self.feed(sound(1.0) + quiet(1.0))
        self.run_until_idle()
        wk.heartbeat(force=True)
        return wk

    def test_a_restarted_worker_continues_after_the_old_one_instead_of_replaying(self):
        old = self.prior_run(4)
        before = self.lines()
        self.assertEqual(len(before), 4)
        # 新进程：同一个会话目录，同样的音频；再录了两段
        self.feed(sound(1.0) + quiet(1.0) + sound(1.0) + quiet(1.0))
        new = w.Worker(self.sdir, {"language": "zh"}, w.Reader(self.sdir, {"mic": 0.0}, clock=self.clock), EnergyDetector(), self.rec,
                       clock=self.clock, sleep=self.clock.sleep, display_offset=1.0, model="m")
        new.resume()
        self.run_until_idle_of(new)
        after = self.lines()
        self.assertEqual(after[:4], before)                          # 旧的一行没动
        self.assertEqual([x["i"] for x in after], list(range(len(after))))     # 编号连续，不回退
        self.assertEqual(len(after), 6)                              # 只多了两句
        self.assertFalse([x for x in after if x.get("skipped")], "不能因为重放而产生一堆“跳过”")
        starts = [x["start"] for x in after]
        self.assertEqual(starts, sorted(starts))

    def run_until_idle_of(self, wk, limit=300):
        for _ in range(limit):
            if not wk.step():
                break

    def test_a_half_written_last_line_is_closed_before_appending(self):
        self.prior_run(2)
        with open(self.sdir / "text.jsonl", "ab") as f:
            f.write('{"i": 2, "start": 9, "en'.encode())            # 上一个进程被 kill 时留下的半行
        self.feed(sound(1.0) + quiet(1.0))
        new = w.Worker(self.sdir, {"language": "zh"}, w.Reader(self.sdir, {"mic": 0.0}, clock=self.clock), EnergyDetector(), self.rec,
                       clock=self.clock, sleep=self.clock.sleep, display_offset=1.0, model="m")
        new.resume()
        self.run_until_idle_of(new)
        raw = (self.sdir / "text.jsonl").read_text(encoding="utf-8")
        good = [json.loads(x) for x in raw.splitlines() if x.strip().startswith("{") and x.strip().endswith("}")]
        self.assertEqual(len(good), 3)                               # 半行没有吞掉新文字
        self.assertEqual(good[-1]["i"], 2)

    def test_resume_with_nothing_on_disk_starts_from_the_beginning(self):
        wk = self.make()
        wk.resume()
        self.assertEqual((wk.n_lines, wk.reader.pos), (0, 0))

    def test_resume_survives_garbage_files(self):
        wk = self.make()
        (self.sdir / "text.jsonl").write_text("乱七八糟\n[1,2]\n", encoding="utf-8")
        (self.sdir / "worker.json").write_text("{坏的", encoding="utf-8")
        wk.resume()
        self.assertEqual(wk.n_lines, 0)

    def test_reader_returns_a_bounded_number_of_blocks_per_call(self):
        """审查：积压很多时（比如重启、模型加载期间）不能一次读出几百块，内存和耗时都按整个积压增长"""
        wk = self.make()
        self.feed(sound(1.0) * 1 + quiet(120.0))
        blocks = wk.reader.read_blocks()
        self.assertLessEqual(len(blocks), w.MAX_BLOCKS_PER_READ)
        self.assertGreater(len(wk.reader.read_blocks()), 0)          # 剩下的下次再读


class WorkerRobustnessTest(WorkerCase):
    def test_a_full_disk_while_writing_text_does_not_crash_the_worker(self):
        wk = self.make()
        real = open

        def deny(path, mode="r", *a, **k):
            if str(path).endswith("text.jsonl") and "a" in mode:
                raise OSError(28, "No space left on device")
            return real(path, mode, *a, **k)
        import builtins
        builtins.open = deny
        try:
            self.feed(sound(1.0) + quiet(1.0) + sound(1.0) + quiet(1.0))
            self.run_until_idle()
        finally:
            builtins.open = real
        self.assertFalse(wk.finished)                                # 还活着
        self.assertIn("No space", wk.last_error)
        self.feed(sound(1.0) + quiet(1.0))                           # 磁盘有空间了，接着写
        self.run_until_idle()
        self.assertGreaterEqual(len(self.lines()), 1)

    def test_persistent_write_failures_end_the_worker_with_a_reason_instead_of_a_traceback(self):
        wk = self.make()
        real = open
        import builtins

        def deny(path, mode="r", *a, **k):
            if str(path).endswith("text.jsonl") and "a" in mode:
                raise OSError(28, "No space left on device")
            return real(path, mode, *a, **k)
        builtins.open = deny
        try:
            for _ in range(12):
                self.feed(sound(1.0) + quiet(1.0))
            self.run_until_idle(500)
        finally:
            builtins.open = real
        self.assertTrue(wk.finished)
        st = json.loads((self.sdir / "worker.json").read_text())
        self.assertEqual(st["state"], "failed")
        self.assertIn("No space", st["error"])

    def test_an_unexpected_exception_in_a_step_is_caught_by_run_and_ends_in_failed(self):
        wk = self.make()

        def boom(*a, **k):
            raise ValueError("检测器坏了")
        wk.detector.probs = boom
        self.feed(sound(1.0) + quiet(1.0))
        wk.run()                                                      # 不能抛出来
        self.assertTrue(wk.finished)
        st = json.loads((self.sdir / "worker.json").read_text())
        self.assertEqual(st["state"], "failed")
        self.assertIn("检测器坏了", st["error"])

    def test_config_values_are_clamped_to_sane_ranges(self):
        for cfg, seg, lag in (({"live_max_segment": 500, "live_max_lag": 99999}, 40.0, 300.0),
                              ({"live_max_segment": 0.1, "live_max_lag": 0}, 3.0, 5.0),
                              ({"live_max_segment": "abc", "live_max_lag": None}, 10.0, 30.0)):
            wk = w.Worker(self.tmp, dict(cfg, language="zh"), None, None, None)
            self.assertEqual((wk.seg.max_len, wk.max_lag), (seg, lag), cfg)

    def test_the_audio_buffer_stays_bounded_over_a_long_session(self):
        wk = self.make(max_lag=30)
        for _ in range(60):                                           # 60 × 5 秒 = 5 分钟
            self.feed(quiet(5.0))
            wk.step()
        self.assertLessEqual(len(wk.store.buf) / w.RATE, w.KEEP_S + 1)
        self.assertLessEqual(len(wk.pending), 2)

    def test_the_tail_of_the_recording_that_is_not_a_whole_block_is_recognised_at_the_end(self):
        wk = self.make()
        self.feed(quiet(0.5) + sound(0.8))                            # 说到一半录音就结束：最后不足一块的 0.3 秒也要在
        self.run_until_idle()
        self.set_state("stopping")
        wk.check_session(force=True)
        self.run_until_idle()
        self.assertEqual(len(self.lines()), 1)

    def test_server_alive_uses_a_real_process_check(self):
        wk = self.make()
        wk._server_pid = os.getpid()
        self.assertTrue(wk.server_alive())
        import subprocess
        import sys
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        wk._server_pid = p.pid
        self.assertFalse(wk.server_alive())                           # 已经结束并回收的 pid


class HallucinationMoreTest(unittest.TestCase):
    """审查建议 4：真实的 mlx 在静音 / 噪声 / 极短的“嗯”上编出来的东西"""

    def test_a_very_low_confidence_text_is_dropped_even_if_no_speech_prob_is_low(self):
        self.assertTrue(w.looks_hallucinated("할 Maishan", [{"no_speech_prob": 0.0, "avg_logprob": -5.38, "compression_ratio": 1.0}]))

    def test_numbers_only_from_a_very_short_clip_are_dropped(self):
        self.assertTrue(w.looks_hallucinated("1. 2. 3. 4. 5. 6. 7. 8. 9. 10. 11. 18.", [{"no_speech_prob": 0.1, "avg_logprob": -0.8, "compression_ratio": 2.18}], duration=1.0))
        self.assertTrue(w.looks_hallucinated("1", [{"no_speech_prob": 0.0, "avg_logprob": -0.9, "compression_ratio": 1.0}], duration=0.6))

    def test_real_numbers_in_real_speech_are_kept(self):
        self.assertFalse(w.looks_hallucinated("预算是 15 万，下周三交付。", [{"no_speech_prob": 0.02, "avg_logprob": -0.3, "compression_ratio": 1.3}], duration=4.0))
        self.assertFalse(w.looks_hallucinated("2026", [{"no_speech_prob": 0.02, "avg_logprob": -0.3, "compression_ratio": 1.0}], duration=3.0))

    def test_ordinary_short_replies_are_kept(self):
        for t in ("好的", "谢谢", "是的", "嗯", "Thank you.", "Yes.", "Okay."):
            self.assertFalse(w.looks_hallucinated(t, [{"no_speech_prob": 0.05, "avg_logprob": -0.4, "compression_ratio": 1.0}], duration=1.2), t)


try:
    import numpy as _np
except ImportError:
    _np = None


@unittest.skipUnless(_np, "没装 numpy")
class SileroAdaptTest(unittest.TestCase):
    """审查必须改 8：faster-whisper 1.1.x 的 VAD 模型要二维输入，1.2.x 要一维。检测器在加载时就探测并适配，不行就报清楚是版本问题"""

    class Model1D:
        def __call__(self, audio):
            assert audio.ndim == 1, "Input should be a 1D array"
            return _np.full((audio.shape[0] // 512, 1), 0.9, dtype="float32")

    class Model2D:
        def __call__(self, audio, num_samples=512, context_size_samples=64):
            assert audio.ndim == 2, "Input should be a 2D array with size (batch_size, num_samples)"
            return _np.full((audio.shape[0], audio.shape[1] // 512), 0.9, dtype="float32")

    class ModelBroken:
        def __call__(self, audio):
            raise RuntimeError("模型文件坏了")

    def make(self, model):
        det = w.SileroDetector.__new__(w.SileroDetector)
        det.np, det.model, det.dim = _np, model, None
        det.adapt()
        return det

    def test_one_dimensional_models_work(self):
        det = self.make(self.Model1D())
        self.assertEqual(det.dim, 1)
        self.assertEqual(det.probs(array.array("h", [1000] * 2048), 3), [_np.float32(0.9)] * 3 and [float(_np.float32(0.9))] * 3)

    def test_two_dimensional_models_work_too(self):
        det = self.make(self.Model2D())
        self.assertEqual(det.dim, 2)
        out = det.probs(array.array("h", [1000] * 2048), 3)
        self.assertEqual(len(out), 3)
        self.assertAlmostEqual(out[0], 0.9, places=5)

    def test_a_model_that_works_neither_way_is_reported_clearly_at_load_time(self):
        with self.assertRaises(RuntimeError) as cm:
            self.make(self.ModelBroken())
        self.assertIn("语音检测", str(cm.exception))
        self.assertIn("faster-whisper", str(cm.exception))


class NiceTest(h.AppTestCase):
    def test_the_worker_lowers_its_own_priority_so_recording_wins_when_the_cpu_is_busy(self):
        """录音优先：识别抢 CPU 时，录音进程不能被拖累。真的起一个子进程跑 main()（缺会话目录时它很快退出），看它自己的 nice 值"""
        import subprocess
        import sys
        code = ("import os, sys\n"
                "sys.path.insert(0, %r)\n"
                "from voicenote import live_worker as w\n"
                "before = os.nice(0)\n"
                "try:\n"
                "    w.main([%r])\n"
                "except BaseException:\n"
                "    pass\n"
                "print('NICE', before, os.nice(0))\n") % (str(Path(__file__).resolve().parents[1]), str(self.tmp / "nope"))
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).stdout
        before, after = [int(x) for x in out.split("NICE")[1].split()]
        self.assertTrue(after > before or after == 19, out)            # 已经在 19（上限）的话没法再低了；否则必须比启动时更低


class LoadingHeartbeatTest(h.AppTestCase):
    """审查建议 3：模型加载要十几秒，期间页面一直“没有任何反应”。main() 要先写一个 state=loading 的心跳"""

    def test_main_writes_a_loading_heartbeat_before_anything_slow(self):
        from voicenote import live
        d = self.tmp / "live" / "20261202-103000-ab12"
        d.mkdir(parents=True)
        live.write_meta(d, {"sid": d.name, "state": "recording", "language": "zh", "started_wall": 1000.0, "server_pid": os.getpid(),
                            "sources": {"mic": {"first_data": 5.0, "first_data_wall": 1001.0, "exit": None}}})
        cfgp = self.tmp / "c.json"
        cfgp.write_text(json.dumps({"live_dir": str(self.tmp / "live"), "learning_dir": str(self.tmp / "l"), "log_dir": str(self.tmp / "logs")}))
        seen = {}

        class Boom(Exception):
            pass

        def fake_recognizer(model):
            seen["during"] = json.loads((d / "worker.json").read_text())
            raise Boom("没装 mlx")
        orig = w.MlxRecognizer
        w.MlxRecognizer = fake_recognizer
        try:
            code = w.main([str(d), "--config", str(cfgp)])
        finally:
            w.MlxRecognizer = orig
        self.assertEqual(seen["during"]["state"], "loading")
        self.assertEqual(code, 3)
        final = json.loads((d / "worker.json").read_text())
        self.assertEqual(final["state"], "failed")
        self.assertIn("没装 mlx", final["error"])


if __name__ == "__main__":
    unittest.main()
