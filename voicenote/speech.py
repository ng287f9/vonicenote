"""按人提取发言：文本（带上下文）和音频片段"""
import json
import tempfile
import wave
from pathlib import Path

import numpy as np

from . import transcript as T
from .transcript import my_speech, sanitize_name, speakers_named  # noqa: F401
from .audio import SR, load_wav, to_wav
from .library import resolve_source


def _write_wav(path: Path, samples: np.ndarray):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())


def export_speaker_audio(out_dir: Path, data: dict, name: str, min_dur=1.0, cfg=None) -> dict:
    """把某人的所有发言导出为单独的 wav 片段 + 一个合并文件，供发音评测或回听使用"""
    spks = set(speakers_named(data, name))
    if not spks:
        raise ValueError(f"这段录音里没有被标记为 {name} 的说话人，请先用 voicenote label 标记")
    target = Path(out_dir) / "speakers" / sanitize_name(name)
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "a.wav"
        to_wav(resolve_source(data["source"], cfg), wav_path)
        wav = load_wav(wav_path)
    segs, parts = [], []
    for i, u in enumerate(u for u in data["utterances"] if u["speaker"] in spks):
        if u["end"] - u["start"] < min_dur:
            continue
        clip = wav[int(u["start"] * SR):int(u["end"] * SR)]
        f = target / f"{len(segs) + 1:03d}.wav"
        _write_wav(f, clip)
        segs.append({"file": str(f), "start": u["start"], "end": u["end"], "text": u["text"]})
        parts += [clip, np.zeros(int(0.4 * SR), dtype=np.float32)]
    if not segs:
        raise ValueError(f"{name} 没有长于 {min_dur} 秒的发言")
    merged = target / "all.wav"
    _write_wav(merged, np.concatenate(parts))
    manifest = {"name": name, "language": data.get("language"), "merged": str(merged), "segments": segs}
    (target / "segments.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest