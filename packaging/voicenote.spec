# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（文件夹版：VoiceNote/VoiceNote.exe + 依赖目录）。

要点：
- 前端静态文件要一起打进去（gui.py 从 `Path(__file__).parent/'static'` 读）
- CTranslate2 需要的 cuBLAS / cuDNN 的 DLL 在 site-packages/nvidia/*/bin，不是 Python 模块，
  PyInstaller 不会自动收集；按原目录结构放进 nvidia/<子包>/bin，hardware.ensure_cuda_dlls() 冻结后会去那里找
- 子进程（job_runner / hardware_probe）在冻结后靠 `--voicenote-internal=` 再启同一个 exe，见 voicenote/frozen.py
"""
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent
site_pkgs = Path(sys.prefix) / "Lib" / "site-packages"

datas = [
    (str(ROOT / "voicenote" / "static"), "voicenote/static"),
    (str(ROOT / "config.example.json"), "."),
]
datas += collect_data_files("pyannote")
datas += collect_data_files("faster_whisper")   # 含 assets/silero_vad_v6.onnx：VAD 要用，漏了会转写失败
datas += collect_data_files("ctranslate2")

binaries = []
for sub in ("cublas", "cudnn", "cuda_nvrtc"):
    d = site_pkgs / "nvidia" / sub / "bin"
    if d.is_dir():
        for f in sorted(d.glob("*.dll")):
            binaries.append((str(f), f"nvidia/{sub}/bin"))

# 随包的 ffmpeg：audio.py 冻结后会在 _MEIPASS/.runtime/ffmpeg 下找它
runtime_ffmpeg = ROOT / ".runtime" / "ffmpeg"
if runtime_ffmpeg.is_dir():
    for f in sorted(runtime_ffmpeg.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(ROOT).parent.as_posix()
        if f.suffix.lower() in (".exe", ".dll"):
            binaries.append((str(f), rel))
        else:
            datas.append((str(f), rel))

hiddenimports = (
    collect_submodules("faster_whisper")
    + collect_submodules("ctranslate2")
    + collect_submodules("pyannote")
    + collect_submodules("onnxruntime")
    + [
        "torchcodec",
        "torchaudio",
        "sklearn.utils._typedefs",
        "sklearn.utils._cython_blas",
        "voicenote.job_runner",
        "voicenote.hardware_probe",
        "voicenote.frozen",
    ]
)

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "PySide6",
        "PyQt5",
        "PyQt6",
        "IPython",
        "pytest",
        "matplotlib.backends._backend_tk",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VoiceNote",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="VoiceNote",
)
