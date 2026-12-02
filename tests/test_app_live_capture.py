"""实时转录的录音部分（voicenote/live_capture.py）：设备列表解析、命令构造、进程停止、读音量、混音命令。
外部程序（ffmpeg、ps 等）都用假的。"""
import array
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

import helpers as h  # noqa: F401
from voicenote import live_capture as lc

# 这台 Mac 上 `ffmpeg -f avfoundation -list_devices true -i ""` 的真实输出（节选）
REAL_LIST = """\
[AVFoundation indev @ 0x7752c10140] AVFoundation video devices:
[AVFoundation indev @ 0x7752c10140] [0] FaceTime高清相机
[AVFoundation indev @ 0x7752c10140] [1] Capture screen 0
[AVFoundation indev @ 0x7752c10140] AVFoundation audio devices:
[AVFoundation indev @ 0x7752c10140] [0] “glenn_chou17”的麦克风
[AVFoundation indev @ 0x7752c10140] [1] BlackHole 2ch
[AVFoundation indev @ 0x7752c10140] [2] MacBook Air麦克风
[AVFoundation indev @ 0x7752c10140] [3] Microsoft Teams Audio
[in#0 @ 0x7752c10000] Error opening input: Input/output error
Error opening input file .
Error opening input files: Input/output error
"""


class ParseDevicesTest(unittest.TestCase):
    def test_real_output(self):
        self.assertEqual(lc.parse_avfoundation_devices(REAL_LIST),
                         ["“glenn_chou17”的麦克风", "BlackHole 2ch", "MacBook Air麦克风", "Microsoft Teams Audio"])

    def test_video_devices_are_not_returned(self):
        self.assertNotIn("FaceTime高清相机", lc.parse_avfoundation_devices(REAL_LIST))

    def test_sorted_by_index_and_names_keep_brackets_and_spaces(self):
        text = ("[AVFoundation indev @ 0x1] AVFoundation audio devices:\n"
                "[AVFoundation indev @ 0x1] [1] 第二个 [USB] \n"
                "[AVFoundation indev @ 0x1] [0] 第一个\n")
        self.assertEqual(lc.parse_avfoundation_devices(text), ["第一个", "第二个 [USB]"])

    def test_empty_or_garbage(self):
        self.assertEqual(lc.parse_avfoundation_devices(""), [])
        self.assertEqual(lc.parse_avfoundation_devices("command not found: ffmpeg"), [])

    def test_list_is_cached_for_a_few_seconds(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", REAL_LIST)
        lc._DEVICE_CACHE.update(at=0.0, names=[])
        t = [1000.0]
        a = lc.list_audio_devices(run=run, clock=lambda: t[0])
        t[0] += 3
        b = lc.list_audio_devices(run=run, clock=lambda: t[0])
        t[0] += 10
        lc.list_audio_devices(run=run, clock=lambda: t[0])
        self.assertEqual((a, len(calls)), (b, 2))
        self.assertEqual(calls[0][:2], ["ffmpeg", "-hide_banner"])
        lc._DEVICE_CACHE.update(at=0.0, names=[])

    def test_missing_ffmpeg_is_a_readable_error(self):
        lc._DEVICE_CACHE.update(at=0.0, names=[])

        def run(argv, **kw):
            raise FileNotFoundError("ffmpeg")
        with self.assertRaises(lc.CaptureError) as cm:
            lc.list_audio_devices(run=run)
        self.assertIn("ffmpeg", str(cm.exception))


DEVS = ["MacBook Air麦克风", "BlackHole 2ch"]


class ResolveTest(unittest.TestCase):
    def test_mic(self):
        self.assertEqual(lc.resolve_mic(None, DEVS), "")
        self.assertEqual(lc.resolve_mic("none", DEVS), "")
        self.assertEqual(lc.resolve_mic("default", DEVS), "default")
        self.assertEqual(lc.resolve_mic("MacBook Air麦克风", DEVS), "MacBook Air麦克风")

    def test_mic_must_be_a_known_device(self):
        for bad in ("evil; rm -rf ~", "/dev/null", "0", 5, ["x"], "macbook air麦克风"):
            with self.assertRaises(lc.CaptureError, msg=repr(bad)):
                lc.resolve_mic(bad, DEVS)

    def test_system(self):
        self.assertIsNone(lc.resolve_system(None, DEVS))
        self.assertEqual(lc.resolve_system("screencapturekit", DEVS), ("screencapturekit", ""))
        self.assertEqual(lc.resolve_system("device:BlackHole 2ch", DEVS), ("device", "BlackHole 2ch"))

    def test_system_rejects_unknown(self):
        for bad in ("device:nope", "device:", "sck", "screencapturekit; ls", 3):
            with self.assertRaises(lc.CaptureError, msg=repr(bad)):
                lc.resolve_system(bad, DEVS)


class SpecTest(unittest.TestCase):
    def setUp(self):
        self.d = Path("/x/live/20261202-103000-ab12")

    def test_mic_command_is_a_list_with_the_device_as_one_argument(self):
        spec = lc.build_specs(self.d, "MacBook Air麦克风", None)[0]
        self.assertIsInstance(spec.argv, list)
        self.assertEqual(spec.argv[0], "ffmpeg")
        self.assertIn(":MacBook Air麦克风", spec.argv)           # 带空格的设备名是一个参数，不会被拆开
        self.assertEqual(spec.argv[spec.argv.index("-ar") + 1], "16000")
        self.assertEqual(spec.argv[spec.argv.index("-ac") + 1], "1")
        self.assertEqual(spec.argv[spec.argv.index("-f", 8) + 1], "s16le")
        self.assertEqual(spec.argv[-1], str(self.d / "mic.pcm"))
        self.assertIn("-nostdin", spec.argv)

    def test_mic_command_pads_gaps_so_the_file_length_follows_the_wall_clock(self):
        """真机实测（2026-12-02）：ffmpeg 的 avfoundation 输入时间戳比采样钟慢，30 秒只写出 26.2 秒（87%），一小时会少 7 分钟，
        两路混音就会错位。输出端加 aresample=async=1000（时间戳有空洞就用静音补齐）后是 99%。这个滤镜不能丢"""
        spec = lc.build_specs(self.d, "MacBook Air麦克风", None)[0]
        self.assertIn("-af", spec.argv)
        self.assertEqual(spec.argv[spec.argv.index("-af") + 1], "aresample=async=1000")
        self.assertLess(spec.argv.index("-af"), spec.argv.index("-f", spec.argv.index("-i")) + 5)   # 在输出选项里（-i 之后）
        self.assertGreater(spec.argv.index("-af"), spec.argv.index("-i"))
        for kind in (("device", "BlackHole 2ch"),):
            s2 = lc.build_specs(self.d, "", kind)[0]            # 虚拟声卡走的是同一个函数，同样要补
            self.assertIn("aresample=async=1000", s2.argv)

    def test_nasty_device_name_stays_one_argument(self):
        name = 'a"; rm -rf ~ #'
        spec = lc.build_specs(self.d, name, None)[0]
        self.assertIn(":" + name, spec.argv)
        self.assertEqual(len([a for a in spec.argv if "rm -rf" in a]), 1)

    def test_both_sources(self):
        specs = lc.build_specs(self.d, "default", ("screencapturekit", ""), "/home/u/.voicenote/bin/vn-syscapture")
        self.assertEqual([s.name for s in specs], ["mic", "system"])
        self.assertIn(":default", specs[0].argv)
        self.assertEqual(specs[1].argv, ["/home/u/.voicenote/bin/vn-syscapture", str(self.d / "system.pcm")])

    def test_blackhole_system_uses_ffmpeg(self):
        spec = lc.build_specs(self.d, "", ("device", "BlackHole 2ch"))[0]
        self.assertEqual(spec.name, "system")
        self.assertIn(":BlackHole 2ch", spec.argv)
        self.assertEqual(spec.argv[-1], str(self.d / "system.pcm"))

    def test_needs_at_least_one_source_and_the_binary(self):
        with self.assertRaises(lc.CaptureError):
            lc.build_specs(self.d, "", None)
        with self.assertRaises(lc.CaptureError):
            lc.build_specs(self.d, "", ("screencapturekit", ""), "")

    def test_no_shell_anywhere(self):
        for spec in lc.build_specs(self.d, "default", ("screencapturekit", ""), "/bin/vn"):
            self.assertNotIn(spec.argv[0], ("sh", "bash", "zsh"))
            self.assertFalse(any(a in ("-c",) for a in spec.argv))

    def test_caffeinate_keeps_display_and_system_awake_and_follows_the_server(self):
        """显示器休眠时 ScreenCaptureKit 看不到任何显示器，系统声音就录不下去（2026-12-02 实测）：所以 -d 不能少"""
        argv = lc.build_caffeinate_argv(4321)
        self.assertEqual(argv, ["caffeinate", "-d", "-i", "-w", "4321"])
        self.assertIn("-d", argv)
        self.assertIn("-i", argv)


class EnsureSyscaptureTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.cfgdir = Path(self._td.name)
        self.calls = []

    def tearDown(self):
        self._td.cleanup()

    def fake_swiftc(self, code=0, err=""):
        def run(argv, **kw):
            self.calls.append(argv)
            if code == 0:
                Path(argv[argv.index("-o") + 1]).write_bytes(b"\x7fELF")
            return subprocess.CompletedProcess(argv, code, "", err)
        return run

    def test_compiles_once_then_reuses(self):
        run = self.fake_swiftc()
        p1 = lc.ensure_syscapture(self.cfgdir, run=run)
        p2 = lc.ensure_syscapture(self.cfgdir, run=run)
        self.assertEqual(p1, p2)
        self.assertEqual(p1, self.cfgdir / "bin" / "vn-syscapture")
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(p1.is_file())
        self.assertTrue(p1.stat().st_mode & 0o100)             # 可执行
        self.assertEqual(self.calls[0][0], "swiftc")
        self.assertIn("syscapture.swift", self.calls[0][-1])

    def test_recompiles_when_source_is_newer(self):
        import os
        run = self.fake_swiftc()
        p = lc.ensure_syscapture(self.cfgdir, run=run)
        src = lc.syscapture_paths(self.cfgdir)[0]
        old = src.stat().st_mtime - 100
        os.utime(p, (old, old))
        lc.ensure_syscapture(self.cfgdir, run=run)
        self.assertEqual(len(self.calls), 2)

    def test_failed_build_leaves_nothing_behind_and_explains(self):
        with self.assertRaises(lc.CaptureError) as cm:
            lc.ensure_syscapture(self.cfgdir, run=self.fake_swiftc(1, "error: bad"))
        self.assertIn("bad", str(cm.exception))
        self.assertEqual(list((self.cfgdir / "bin").glob("*")), [])

    def test_no_swiftc_says_how_to_install(self):
        def run(argv, **kw):
            raise FileNotFoundError("swiftc")
        with self.assertRaises(lc.CaptureError) as cm:
            lc.ensure_syscapture(self.cfgdir, run=run)
        self.assertIn("xcode-select", str(cm.exception))

    def test_the_swift_source_ships_with_the_package(self):
        src = lc.syscapture_paths(self.cfgdir)[0]
        self.assertTrue(src.is_file(), src)
        text = src.read_text(encoding="utf-8")
        for needle in ("SIGTERM", "SIGINT", "ScreenCaptureKit", "exit(0)", "16000"):
            self.assertIn(needle, text)
        pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("native/*", pyproject)                    # 不在 package-data 里的话，pip 安装后就没有这个文件


class FakeProc:
    """可以设定“收到哪个信号才退出”的假进程"""

    def __init__(self, exits_on=None, pid=100):
        self.pid, self.exits_on, self.sent, self.code = pid, exits_on, [], None

    def poll(self):
        return self.code

    def send_signal(self, sig):
        self.sent.append(sig)
        if sig == self.exits_on:
            self.code = 0


class StopProcessTest(unittest.TestCase):
    def stop(self, proc):
        return lc.stop_process(proc, sleep=lambda s: None)

    def test_clean_exit_on_sigint(self):
        p = FakeProc(signal.SIGINT)
        self.assertEqual(self.stop(p), "SIGINT")
        self.assertEqual(p.sent, [signal.SIGINT])

    def test_escalates_to_sigterm_then_sigkill(self):
        p = FakeProc(signal.SIGTERM)
        self.assertEqual(self.stop(p), "SIGTERM")
        self.assertEqual(p.sent, [signal.SIGINT, signal.SIGTERM])
        p = FakeProc(signal.SIGKILL)
        self.assertEqual(self.stop(p), "SIGKILL")
        self.assertEqual(p.sent, [signal.SIGINT, signal.SIGTERM, signal.SIGKILL])

    def test_already_exited_gets_no_signal(self):
        p = FakeProc()
        p.code = 0
        self.assertEqual(self.stop(p), "已退出")
        self.assertEqual(p.sent, [])

    def test_process_vanishing_during_signal_is_fine(self):
        class Gone(FakeProc):
            def send_signal(self, sig):
                raise ProcessLookupError()
        self.assertEqual(self.stop(Gone()), "SIGINT")

    def test_unkillable_process_is_reported_not_hung(self):
        p = FakeProc(None)
        self.assertIn("仍没退出", self.stop(p))
        self.assertEqual(len(p.sent), 3)


class SameCommandTest(unittest.TestCase):
    def run_ps(self, out, code=0):
        return lambda argv, **kw: subprocess.CompletedProcess(argv, code, out, "")

    def test_matches_only_the_exact_command(self):
        argv = ["ffmpeg", "-i", ":MacBook Air麦克风", "/x/mic.pcm"]
        same = " ".join(argv)
        self.assertTrue(lc.same_command(5, argv, self.run_ps(same + "\n")))
        self.assertFalse(lc.same_command(5, argv, self.run_ps("/usr/bin/python3 other.py\n")))   # pid 被别的程序复用了
        self.assertFalse(lc.same_command(5, argv, self.run_ps("", 1)))                              # 进程不存在
        self.assertFalse(lc.same_command(0, argv, self.run_ps(same)))
        self.assertFalse(lc.same_command(5, [], self.run_ps(same)))

    def test_non_ascii_device_names_survive_a_non_utf8_ps(self):
        """审查发现：ps 在 C locale 下把中文转义成 M-xx，整串比较永远对不上，遗留的录音进程就杀不掉。
        所以只比较 ASCII 部分（可执行文件、选项、含会话目录名的路径）"""
        argv = ["ffmpeg", "-i", ":“glenn_chou17”的麦克风", "-y", "/x/live/20261202-103000-ab12/mic.pcm"]
        escaped = "ffmpeg -i :@M^]M-gM^ZM^DM-iM-:M-&M-eM^EM^K -y /x/live/20261202-103000-ab12/mic.pcm"
        self.assertTrue(lc.same_command(5, argv, self.run_ps(escaped + "\n")))
        other = "ffmpeg -i :@M^]M-g -y /x/live/20261202-999999-ffff/mic.pcm"       # 同样是 ffmpeg，但是另一个会话的文件
        self.assertFalse(lc.same_command(5, argv, self.run_ps(other)))
        self.assertFalse(lc.same_command(5, argv, self.run_ps("/usr/bin/python3 /x/live/20261202-103000-ab12/mic.pcm")))
        self.assertFalse(lc.same_command(5, argv, self.run_ps("ffmpeg -i :x")))

    def test_ascii_signature_drops_non_ascii_and_ps_escapes(self):
        self.assertEqual(lc.ascii_signature("ffmpeg -y /x/mic.pcm"), ["ffmpeg", "-y", "/x/mic.pcm"])
        self.assertEqual(lc.ascii_signature("a 麦克风 b"), ["a", "b"])               # 原样的非 ASCII
        self.assertEqual(lc.ascii_signature("a @M^]M-gM^ZM^D b"), ["a", "b"])      # ps 转义出来的（M-x、M^x）
        self.assertEqual(lc.ascii_signature(""), [])

    def test_module_commands_are_matched_by_what_follows_dash_m_only(self):
        """Homebrew / python.org 的 Python 在 ps 里显示成 .../Python.app/Contents/MacOS/Python（审查实测），和 sys.executable 不一样"""
        argv = ["/opt/homebrew/opt/python@3.11/bin/python3.11", "-m", "voicenote.live_worker", "/x/live/20261202-103000-ab12",
                "--config", "/x/c.json", "--sid", "20261202-103000-ab12"]
        shown = "/opt/homebrew/Cellar/python@3.11/3.11.15/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python -m voicenote.live_worker /x/live/20261202-103000-ab12 --config /x/c.json --sid 20261202-103000-ab12"
        self.assertFalse(lc.same_command(5, argv, self.run_ps(shown)))                  # 整串比较在这种环境下对不上
        self.assertTrue(lc.same_module_command(5, argv, self.run_ps(shown)))
        other = shown.replace("20261202-103000-ab12", "20261202-999999-ffff")
        self.assertFalse(lc.same_module_command(5, argv, self.run_ps(other)))            # 别的会话的识别进程不会误认
        self.assertFalse(lc.same_module_command(5, argv, self.run_ps("/usr/bin/python3 other.py")))
        self.assertFalse(lc.same_module_command(5, ["ffmpeg", "-i", "x"], self.run_ps(shown)))        # 不是 -m 启动的：不适用
        self.assertFalse(lc.same_module_command(0, argv, self.run_ps(shown)))

    def test_ps_failing_to_run_means_not_the_same(self):
        def boom(argv, **kw):
            raise OSError("no ps")
        self.assertFalse(lc.same_command(5, ["x"], boom))


class PcmTest(unittest.TestCase):
    def write(self, td, samples):
        p = Path(td) / "a.pcm"
        p.write_bytes(array.array("h", samples).tobytes())
        return p

    def test_seconds_and_level(self):
        with tempfile.TemporaryDirectory() as td:
            p = self.write(td, [0] * 16000 + [16384] * 8000)     # 1 秒静音 + 0.5 秒半幅
            self.assertAlmostEqual(lc.pcm_seconds(p), 1.5)
            self.assertAlmostEqual(lc.tail_level(p, 0.5), 0.5)
            self.assertEqual(lc.tail_level(p, 0.5 + 0.5), 0.5)   # 最后 1 秒里最大的还是 0.5
            self.assertEqual(lc.level_of(lc.read_tail(p, 1.5)), 0.5)

    def test_tail_is_only_the_end_of_a_big_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = self.write(td, [32767] * 16000 + [0] * 16000)    # 前 1 秒最响，后 1 秒静音
            self.assertEqual(lc.tail_level(p, 0.5), 0.0)
            self.assertGreater(lc.tail_level(p, 1.5), 0.99)

    def test_odd_trailing_byte_while_file_is_growing(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.pcm"
            p.write_bytes(array.array("h", [1000, 2000]).tobytes() + b"\x01")   # 写到一半的样本
            self.assertEqual(list(lc.read_tail(p, 1)), [1000, 2000])

    def test_missing_or_empty_file(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(lc.pcm_seconds(Path(td) / "nope.pcm"), 0.0)
            self.assertEqual(lc.tail_level(Path(td) / "nope.pcm"), 0.0)
            (Path(td) / "e.pcm").write_bytes(b"")
            self.assertEqual(lc.tail_level(Path(td) / "e.pcm"), 0.0)

    def test_negative_peaks_count(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(lc.tail_level(self.write(td, [-32768, 5]), 1), 1.0)


class MixTest(unittest.TestCase):
    def test_single_source(self):
        argv = lc.build_mix_argv([("/x/mic.pcm", 0)], "/x/out.m4a.part")
        self.assertEqual(argv[0], "ffmpeg")
        self.assertEqual(argv.count("-i"), 1)
        g = argv[argv.index("-filter_complex") + 1]
        self.assertIn("anull", g)
        self.assertNotIn("amix", g)
        self.assertIn("alimiter", g)
        self.assertEqual(argv[-1], "/x/out.m4a.part")

    def test_two_sources_with_delay_and_no_normalisation(self):
        argv = lc.build_mix_argv([("/x/mic.pcm", 0), ("/x/system.pcm", 312.6)], "/x/o.m4a")
        self.assertEqual(argv.count("-i"), 2)
        g = argv[argv.index("-filter_complex") + 1]
        self.assertIn("[1:a]adelay=313[a1]", g)       # 四舍五入到毫秒
        self.assertIn("[0:a]anull[a0]", g)
        self.assertIn("amix=inputs=2:normalize=0:duration=longest", g)
        self.assertLess(g.index("amix"), g.index("alimiter"))   # 先相加再限幅

    def test_negative_delay_is_clamped_to_zero(self):
        g = lc.build_mix_argv([("/a", -50), ("/b", 0)], "/o")
        self.assertNotIn("adelay=-", " ".join(g))

    def test_inputs_are_declared_as_raw_pcm(self):
        argv = lc.build_mix_argv([("/x/a.pcm", 0)], "/o.m4a")
        i = argv.index("-i")
        self.assertEqual(argv[i - 6:i], ["-f", "s16le", "-ar", "16000", "-ac", "1"])

    def test_one_or_two_inputs_only(self):
        for n in (0, 3):
            with self.assertRaises(lc.CaptureError):
                lc.build_mix_argv([("/x", 0)] * n, "/o")

    def test_encode_reports_ffmpeg_failure(self):
        def run(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, "", "Invalid data found")
        with self.assertRaises(lc.CaptureError) as cm:
            lc.encode_mix([("/x", 0)], "/o", run=run)
        self.assertIn("Invalid data", str(cm.exception))

    def test_probe_duration(self):
        ok = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "61.234\n", "")   # noqa: E731
        self.assertAlmostEqual(lc.probe_duration("/x.m4a", run=ok), 61.234)
        for bad in ("", "N/A\n"):
            with self.assertRaises(lc.CaptureError):
                lc.probe_duration("/x.m4a", run=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, bad, ""))


if __name__ == "__main__":
    unittest.main()
