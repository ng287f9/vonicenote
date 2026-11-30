import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np

SR = 16000


def to_wav(src, dst) -> None:
    """任意音频（m4a/qta/mp3/...）→ 16kHz 单声道 16bit wav"""
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
         "-ac", "1", "-ar", str(SR), "-sample_fmt", "s16", str(dst)],
        check=True,
    )


def to_playback(src, dst) -> None:
    """网页播放用的小体积副本（单声道 AAC，约 20MB/小时），iCloud 里的原文件被清理后仍能回听"""
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "24000",
         "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", str(dst)],
        check=True,
    )


def load_wav(path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


def play_clip(src, start: float, end: float, max_len: float = 8.0) -> None:
    """播放某一段（用于标记时辨认是谁）。macOS 用 afplay。"""
    src = Path(src)
    if not src.exists():
        print(f"  ⚠️ 找不到原始录音：{src}")
        return
    dur = min(max(end - start, 0.5), max_len)
    with tempfile.TemporaryDirectory() as td:
        clip = Path(td) / "clip.wav"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
                        "-i", str(src), str(clip)], check=True)
        if shutil.which("afplay"):
            subprocess.run(["afplay", str(clip)])
        else:
            keep = Path(tempfile.gettempdir()) / "voicenote_clip.wav"
            shutil.copy(clip, keep)
            print(f"  （非 macOS，片段已保存到 {keep}）")


def notify(title: str, message: str) -> None:
    if shutil.which("osascript"):
        msg = message.replace('"', "'")
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "{title}"'],
                       capture_output=True)