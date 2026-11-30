"""按人提取发言：文本（带上下文）和音频片段"""
import json
import tempfile
import wave
from pathlib import Path

import numpy as np

from . import transcript as T
from .audio import SR, load_wav, to_wav


def speakers_named(data: dict, name: str) -> list:
    return [s for s in data["speakers"] if T.display_name(data, s).lower() == name.lower()]


def my_speech(data: dict, name: str, with_context=True) -> list:
    spks = set(speakers_named(data, name))
    out = []
    for i, u in enumerate(data["utterances"]):
        if u["speaker"] not in spks:
            continue
        item = {"time": T.fmt_ts(u["start"]), "start": u["start"], "end": u["end"], "text": u["text"]}
        if with_context and i > 0 and data["utterances"][i - 1]["speaker"] not in spks:
            prev = data["utterances"][i - 1]
            item["context"] = f"{T.display_name(data, prev['speaker'])}: {prev['text']}"
        out.append(item)
    return out


def _write_wav(path: Path, samples: np.ndarray):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())


def sanitize_name(name: str) -> str:
    """姓名只保留 安全字符（字母数字/下标/中文/空格/点/横线），其余换下划线，防路径注入"""
    import re
    return re.sub(r"[^\w\u4e00-\u9fff\-. ]+", "_", name).strip() or "unknown"


def export_speaker_audio(out_dir: Path, data: dict, name: str, min_dur=1.0) -> dict:
    """把某人的所有发言导出为单独的 wav 片段 + 一个合并文件，供发音评测或回听使用"""
    spks = set(speakers_named(data, name))
    if not spks:
        raise ValueError(f"这段录音里没有被标记为 {name} 的说话人，请先用 voicenote label 标记")
    target = Path(out_dir) / "speakers" / sanitize_name(name)
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "a.wav"
        to_wav(data["source"], wav_path)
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