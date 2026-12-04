import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

SR = 16000

# ffmpeg / ffprobe 的查找结果（找不到时缓存 None，避免每次都去翻目录）
_TOOLS = {}

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # 不要弹出黑框


def _run(args, **kw):
    """跑一个外部命令。Windows 上不弹出控制台窗口（网页界面是后台进程，弹窗会闪）"""
    return subprocess.run(list(args), check=kw.pop("check", True),
                          creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0, **kw)


def _candidate_dirs() -> list:
    """可能放着 ffmpeg 的目录：环境变量 → 程序目录里的 .runtime → 用户目录 → 常见安装位置"""
    out = []
    env = os.environ.get("VOICENOTE_FFMPEG")
    if env:
        p = Path(env).expanduser()
        out.append(p if p.is_dir() else p.parent)
    here = Path(__file__).resolve().parents[1]
    for base in (here / ".runtime", here / "runtime"):
        out += [base / "ffmpeg" / "bin", base / "ffmpeg"]
        ff = base / "ffmpeg"
        if ff.is_dir():
            out += sorted((d / "bin" for d in ff.glob("ffmpeg-*") if d.is_dir()), reverse=True)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        ff = Path(local) / "VoiceNote" / "runtime" / "ffmpeg"
        out += [ff / "bin"] + sorted((d / "bin" for d in ff.glob("ffmpeg-*") if d.is_dir()), reverse=True)
    for p in ("C:/ffmpeg/bin", "C:/Program Files/ffmpeg/bin"):
        out.append(Path(p))
    return out


def tool(name: str):
    """ffmpeg / ffprobe 的可执行文件路径；找不到返回 None。先看 PATH，再看随程序下载的那一份"""
    if name in _TOOLS:
        return _TOOLS[name]
    found = shutil.which(name)
    if not found:
        exe = name + (".exe" if os.name == "nt" else "")
        for d in _candidate_dirs():
            cand = Path(d) / exe
            if cand.is_file():
                found = str(cand)
                break
    _TOOLS[name] = found
    return found


def ffmpeg() -> str:
    exe = tool("ffmpeg")
    if not exe:
        raise RuntimeError("找不到 ffmpeg：请把 ffmpeg 放进 PATH，或运行 setup-windows.ps1 下载到程序目录的 .runtime 下")
    return exe


def ffprobe():
    return tool("ffprobe")


def to_wav(src, dst) -> None:
    """任意音频（m4a/qta/mp3/...）→ 16kHz 单声道 16bit wav"""
    _run([ffmpeg(), "-y", "-loglevel", "error", "-i", str(src),
          "-ac", "1", "-ar", str(SR), "-sample_fmt", "s16", str(dst)])


def to_playback(src, dst) -> None:
    """网页播放用的小体积副本（单声道 AAC，约 20MB/小时），iCloud 里的原文件被清理后仍能回听"""
    _run([ffmpeg(), "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "24000",
          "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", str(dst)])


def load_wav(path):
    """读成 float32 的 [-1, 1]。numpy 在这里才导入：只查 ffmpeg 路径的地方（doctor、单元测试）不该被它拖住"""
    import numpy as np
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


def play_clip(src, start: float, end: float, max_len: float = 8.0) -> None:
    """播放某一段（用于标记时辨认是谁）。macOS 用 afplay，Windows 用系统默认播放器。"""
    src = Path(src)
    if not src.exists():
        print(f"  ⚠️ 找不到原始录音：{src}")
        return
    dur = min(max(end - start, 0.5), max_len)
    with tempfile.TemporaryDirectory() as td:
        clip = Path(td) / "clip.wav"
        _run([ffmpeg(), "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
              "-i", str(src), str(clip)])
        player = shutil.which("afplay")
        if player:
            _run([player, str(clip)], check=False)
            return
        if os.name == "nt":
            keep = Path(tempfile.gettempdir()) / "voicenote_clip.wav"
            shutil.copy(clip, keep)     # 临时目录马上要删，先复制到固定位置再交给播放器
            try:
                os.startfile(str(keep))     # noqa: S606  Windows 专用，打不开就算了
                return
            except OSError:
                pass
        keep = Path(tempfile.gettempdir()) / "voicenote_clip.wav"
        shutil.copy(clip, keep)
        print(f"  （没有可用的播放命令，片段已保存到 {keep}）")


def notify(title: str, message: str) -> None:
    if sys.platform == "darwin" and shutil.which("osascript"):
        msg = message.replace('"', "'")
        _run(["osascript", "-e", f'display notification "{msg}" with title "{title}"'],
             capture_output=True, check=False)
