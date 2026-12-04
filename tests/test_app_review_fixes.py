"""分支审查里发现的问题的回归测试：转写时记录“实际发生了什么”、预计用时的设备分类、权限、安装脚本。

没有 numpy 的环境（CI）里，需要 numpy 的用例会自己跳过；其余只用标准库。
"""
import contextlib
import io
import json
import re
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import helpers as h

try:
    import numpy as np
except ImportError:
    np = None

from voicenote import hardware, jobs, permissions

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- 转写时实际用了什么
class FakeWhisper:
    def __init__(self, device, fail_on_cuda=None):
        self.device, self.fail = device, fail_on_cuda

    def transcribe(self, path, **kw):
        if self.device == "cuda" and self.fail:
            raise RuntimeError(self.fail)
        word = types.SimpleNamespace(start=0.0, end=1.0, word=" hi")
        return [types.SimpleNamespace(words=[word])], types.SimpleNamespace(language="en")


@unittest.skipIf(np is None, "没装 numpy")
class TranscribeRunInfoTest(unittest.TestCase):
    CFG = {"whisper_model": "m", "whisper_compute_type": "auto", "whisper_batch_size": 0, "whisper_cpu_threads": 0}

    def run_local(self, resolved, fail_on_cuda=None, diarization="ok"):
        from voicenote import backends
        calls, info = [], {}

        def loader(cfg, device, compute_type):
            calls.append((device, compute_type))
            return FakeWhisper(device, fail_on_cuda), None

        def fake_diarize(wav, cfg, n=None, mn=None, mx=None, info=None):
            info["diarization"] = diarization
            return [(0.0, 2.0, "S")]

        with mock.patch.object(hardware, "resolve_device", return_value=resolved), \
                mock.patch.object(backends, "_load_whisper", loader), \
                mock.patch.object(backends, "diarize", fake_diarize), \
                contextlib.redirect_stdout(io.StringIO()):
            backends.transcribe_local(Path("x.wav"), np.zeros(16000, dtype=np.float32), dict(self.CFG), "auto",
                                      run_info=info)
        return calls, info

    def test_gpu_run_is_reported_as_gpu(self):
        calls, info = self.run_local("cuda")
        self.assertEqual(calls, [("cuda", "float16")])
        self.assertEqual(info["device"], "cuda")
        self.assertNotIn("fell_back", info)

    def test_fallback_to_cpu_is_reported_with_the_reason(self):
        """原来的缺陷：显卡失败退回 CPU 之后，转写稿里还是记着 cuda，预计用时的历史就被搅乱了"""
        calls, info = self.run_local("cuda", fail_on_cuda="Library cublas64_12.dll is not found")
        self.assertEqual(calls, [("cuda", "float16"), ("cpu", "int8")])
        self.assertEqual(info["device"], "cpu")
        self.assertIn("cublas64_12.dll", info["fell_back"])

    def test_mps_is_never_handed_to_ctranslate2(self):
        """CTranslate2 只认 cpu / cuda：macOS 上 auto 解析成 mps 时，Whisper 必须直接走 CPU（不能先报错再退回）"""
        calls, info = self.run_local("mps")
        self.assertEqual(calls, [("cpu", "int8")])
        self.assertEqual(info["device"], "cpu")
        self.assertNotIn("fell_back", info)

    def test_diarization_outcome_is_passed_through(self):
        _, info = self.run_local("cpu", diarization="unavailable")
        self.assertEqual(info["diarization"], "unavailable")

    def test_diarize_reports_why_it_was_skipped(self):
        from voicenote import backends
        wav = np.zeros(16000, dtype=np.float32)
        info = {}
        with mock.patch.object(backends, "load_diarization_pipeline", side_effect=RuntimeError("需要 token")), \
                contextlib.redirect_stdout(io.StringIO()):
            turns = backends.diarize(wav, {"diarization": "auto"}, info=info)
        self.assertEqual(turns, [(0.0, 1.0, "SPEAKER_00")])
        self.assertEqual((info["diarization"], info["diarization_error"]), ("unavailable", "需要 token"))
        off = {}
        backends.diarize(wav, {"diarization": "off"}, info=off)
        self.assertEqual(off["diarization"], "off")
        with mock.patch.object(backends, "load_diarization_pipeline", side_effect=RuntimeError("x")), \
                self.assertRaises(RuntimeError):
            backends.diarize(wav, {"diarization": "on"}, info={})     # on：必须用，失败就报错


@unittest.skipIf(np is None, "没装 numpy")
class PipelineReportingTest(unittest.TestCase):
    def test_recorded_device_is_the_actual_one(self):
        from voicenote import pipeline
        with mock.patch.object(hardware, "resolve_device", return_value="cuda"):
            self.assertEqual(pipeline.recorded_device({}, "local", {}), "cuda")
            self.assertEqual(pipeline.recorded_device({}, "local", {"device": "cpu", "fell_back": "x"}), "cpu")
            self.assertEqual(pipeline.recorded_device({}, "assemblyai", {}), "-")      # 云端不在本机算
            self.assertEqual(pipeline.recorded_device({}, "deepgram", {"fell_back": "x"}), "-")

    def test_degradation_is_said_out_loud_and_flagged_as_a_warning(self):
        from voicenote import pipeline
        lines = []
        pipeline.report_run_info({"fell_back": "RuntimeError: cublas missing", "diarization": "unavailable",
                                  "diarization_error": "需要 token"}, lines.append)
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(ln.startswith("⚠") for ln in lines), "以 ⚠ 开头才会被记成报错")
        self.assertIn("cublas missing", lines[0])
        self.assertIn("需要 token", lines[1])

    def test_a_clean_run_says_nothing(self):
        from voicenote import pipeline
        lines = []
        pipeline.report_run_info({"device": "cuda", "diarization": "ok"}, lines.append)
        self.assertEqual(lines, [])


# ---------------------------------------------------------------- 预计用时按设备分类
class JobDeviceTest(h.AppTestCase):
    def write_probe(self, **info):
        from voicenote import config as C
        (C.CONFIG_PATH.parent / "hardware.json").write_text(json.dumps(info), encoding="utf-8")

    def test_auto_resolves_to_the_probed_device(self):
        """原来的缺陷：配置是 auto，转写稿里记的是 cuda，永远对不上，“同设备的历史”一条也找不到"""
        self.assertEqual(jobs._device_of({"device": "auto"}, "local"), "auto")          # 还没探测过
        self.write_probe(device="cuda", whisper_device="cuda")
        self.assertEqual(jobs._device_of({"device": "auto"}, "local"), "cuda")
        self.assertEqual(jobs._device_of({"device": "cpu"}, "local"), "cpu")            # 写死的就是写死的
        self.assertEqual(jobs._device_of({"device": "mps"}, "local"), "cpu")
        self.assertEqual(jobs._device_of({"device": "auto"}, "assemblyai"), "-")

    def test_old_probe_does_not_override_new_device_selection(self):
        self.write_probe(device="cpu", whisper_device="cpu", gpu="RTX 3060 Ti")
        self.assertEqual(jobs._device_of({"device": "auto"}, "local"), "cuda")
        self.assertEqual(jobs._device_of({"device": "cuda"}, "local"), "cuda")
        self.assertEqual(jobs._device_of({"device": "cpu"}, "local"), "cpu")

    def test_estimate_uses_history_from_the_same_device(self):
        self.write_probe(device="cuda", whisper_device="cuda")
        jobs.record_speed(200, 100, "local", "cpu")          # 以前在 CPU 上：2 倍
        jobs.record_speed(10, 100, "local", "cuda")          # 现在在显卡上：0.1 倍
        ratio, known = jobs.estimate({"device": "auto"}, "local")
        self.assertEqual((ratio, known), (0.1, True))        # 用显卡的历史，并且不是“粗估”


class WindowsWriteRetryTest(h.AppTestCase):
    def test_retry_keeps_edit_after_sharing_violation(self):
        from voicenote import transcript
        target = self.tmp / "glossary.json"
        transient = PermissionError("file is busy")
        transient.winerror = 32
        replace = transcript.os.replace
        def delayed_replace(source, destination):
            if stub.call_count == 1:
                raise transient
            replace(source, destination)

        with mock.patch.object(transcript.os, "replace", side_effect=delayed_replace) as stub:
            transcript.write_atomic(target, "new")
        self.assertEqual(stub.call_count, 2)
        self.assertEqual(target.read_text(encoding="utf-8"), "new")


# ---------------------------------------------------------------- 配置文件权限
@unittest.skipUnless(sys.platform == "win32", "icacls 只在 Windows 上")
class WindowsAclTest(h.AppTestCase):
    def test_only_me_system_and_administrators_can_read_the_file(self):
        f = self.tmp / "secret.json"
        f.write_text("{}", encoding="utf-8")
        self.assertTrue(permissions.restrict(f))
        self.assertEqual(permissions._windows_allowed_sids(f),
                         {permissions._windows_user_sid(), "S-1-5-18", "S-1-5-32-544"})
        self.assertTrue(permissions.is_private(f))
        subprocess.run(["icacls", str(f), "/grant", "*S-1-1-0:R"], capture_output=True, check=True)
        self.assertFalse(permissions.is_private(f))

    def test_directory_grants_are_inherited_by_new_files(self):
        d = self.tmp / "private-dir"
        d.mkdir()
        self.assertTrue(permissions.restrict(d, directory=True))
        child = d / "secret.json"
        child.touch()
        self.assertEqual(permissions._windows_allowed_sids(child), permissions._windows_allowed_sids(d))
        self.assertTrue(permissions.is_private(child))


# ---------------------------------------------------------------- 安装脚本
class InstallerStaticTest(unittest.TestCase):
    """安装脚本的真正验证是实际跑一遍（见 PR 说明）；这里守住几条曾经出过问题的、可以静态检查的点"""

    SCRIPT = ROOT / "install-windows.ps1"

    def test_script_has_a_utf8_bom(self):
        """Windows PowerShell 5.1（用户文档里写的 `powershell`）把没有 BOM 的 UTF-8 当成 GBK 读，整个脚本解析失败"""
        self.assertEqual(self.SCRIPT.read_bytes()[:3], b"\xef\xbb\xbf")

    @unittest.skipUnless(sys.platform == "win32", "只在 Windows 上有 Windows PowerShell")
    def test_script_parses_under_windows_powershell(self):
        cmd = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
               f"'{self.SCRIPT}',[ref]$null,[ref]$e); if ($e.Count) {{ $e | ForEach-Object {{ $_.Message }}; exit 1 }}")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_dependency_install_pins_torch_so_it_cannot_be_replaced_by_the_cpu_build(self):
        """实测：`uv pip install -e .[local]` 解析 pyannote.audio 的依赖时，把装好的 2.9.1+cu126 换成了
        PyPI 上的 2.15.0+cpu，显卡用不上，脚本却不报错"""
        text = self.SCRIPT.read_text(encoding="utf-8-sig")
        self.assertRegex(text, r'Install-Packages -Packages \(@\("\.\[local,window\]"[^\n]+\) \+ \$torchPins\)')
        self.assertIn("-Index $torchIndex", text)

    def test_script_does_not_use_pip_unconditionally(self):
        """uv 建的虚拟环境里没有 pip"""
        text = self.SCRIPT.read_text(encoding="utf-8-sig")
        self.assertIn("uv pip", text)
        self.assertNotRegex(text, r"(?m)^\s*& \$py -m pip install")

    def test_header_matches_what_is_installed(self):
        text = self.SCRIPT.read_text(encoding="utf-8-sig")
        self.assertIn("cu126", text)
        self.assertNotIn("12.4", text)

    def test_launcher_is_ascii(self):
        """cmd.exe 按控制台代码页读 .cmd，UTF-8 的中文会变成乱码"""
        (ROOT / "voicenote.cmd").read_bytes().decode("ascii")


if __name__ == "__main__":
    unittest.main()

# ---------------------------------------------------------------- 打包成 exe 后的子进程入口
class FrozenLaunchTest(unittest.TestCase):
    """冻结后 `sys.executable` 是 exe 自己，`-m voicenote.job_runner` 不再成立，必须换成内部开关"""

    def test_unfrozen_uses_module_flag(self):
        from voicenote import frozen
        with mock.patch.object(frozen.sys, "frozen", False, create=True):
            argv = frozen.module_argv("job_runner", "{}")
        self.assertEqual(argv[1:], ["-m", "voicenote.job_runner", "{}"])

    def test_frozen_reinvokes_the_exe_with_an_internal_flag(self):
        from voicenote import frozen
        with mock.patch.object(frozen.sys, "frozen", True, create=True):
            argv = frozen.module_argv("hardware_probe")
        self.assertEqual(argv[0], frozen.sys.executable)
        self.assertEqual(argv[1:], ["--voicenote-internal=hardware_probe"])

    def test_dispatch_ignores_ordinary_command_lines(self):
        from voicenote import frozen
        self.assertFalse(frozen.dispatch_internal([]))
        self.assertFalse(frozen.dispatch_internal(["doctor"]))
        self.assertFalse(frozen.dispatch_internal(["gui", "--port", "8799"]))

    def test_dispatch_refuses_unknown_modules(self):
        from voicenote import frozen
        with self.assertRaises(SystemExit) as ctx:
            frozen.dispatch_internal(["--voicenote-internal=os;rm"])
        self.assertIn("未知", str(ctx.exception))

# ---------------------------------------------------------------- 打包配置
class PackagingSpecTest(unittest.TestCase):
    SPEC = ROOT / "packaging" / "voicenote.spec"

    def test_bundles_frontend_and_whisper_assets(self):
        """静态文件、faster_whisper 的 VAD 模型（silero_vad_v6.onnx）漏了，打出来的 exe 一用就失败"""
        text = self.SPEC.read_text(encoding="utf-8")
        self.assertIn("voicenote/static", text)
        self.assertIn('collect_data_files("faster_whisper")', text)
        self.assertIn("nvidia", text)          # cuBLAS / cuDNN 的 DLL
        self.assertIn(".runtime", text)        # ffmpeg

    def test_launcher_dispatches_internal_subprocesses(self):
        text = (ROOT / "packaging" / "launcher.py").read_text(encoding="utf-8")
        self.assertIn("dispatch_internal", text)
        self.assertIn("freeze_support", text)
