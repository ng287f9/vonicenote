#!/usr/bin/env python3
"""实时转录选型测速：拿一份已经校对过的转写稿的原音，按停顿切段，逐段识别，量速度和错误率。

用法（在项目 venv 里，需要已安装 mlx-whisper）：
  .venv/bin/python tools/realtime/bench_live.py --transcript "0720_20261201" --model mlx-community/whisper-large-v3-turbo
  .venv/bin/python tools/realtime/bench_live.py --transcript "1101_20261201" --start 150 --dur 60 --model mlx-community/whisper-small-mlx

--transcript 是转写稿目录名里的一段文字（要能唯一匹配）；音频用那份转写稿的 audio.m4a。
错误率：中文按字、其他按词的编辑距离，参考文本是转写稿里的句子。参考稿经过人工校对和大模型整理，
所以绝对数字偏高，只适合横向比较不同模型 / 设备。只读：不会修改转写稿。
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

SR = 16000


# ---------------------------------------------------------------- 纯函数（有单元测试）
def tokens(text: str) -> list:
    """中文按字，其余按词；统一全角 / 半角、大小写，去掉标点"""
    s = unicodedata.normalize("NFKC", text).lower()
    if re.search(r"[\u4e00-\u9fff]", s):
        return [c for c in s if c.isalnum()]
    return re.findall(r"[a-zäöüß0-9']+", s)


def error_rate(ref: str, hyp: str) -> float:
    """编辑距离 / 参考长度。参考为空时返回 0（没有可比的）"""
    r, h = tokens(ref), tokens(hyp)
    if not r:
        return 0.0
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            prev, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
    return d[len(h)] / len(r)


def pick_window(utts: list, start: float, dur: float):
    """选 [start, start+dur] 里完整落在范围内的句子，返回 (实际起点, 实际终点, 参考文字)。没有句子返回 None"""
    inside = [u for u in utts if u["start"] >= start and u["end"] <= start + dur]
    if not inside:
        return None
    return min(u["start"] for u in inside), max(u["end"] for u in inside), " ".join(u["text"] for u in inside)


def summarize(times: list, speech_seconds: float) -> dict:
    """每段耗时的统计。speed = 语音时长 / 识别总耗时（>1 表示比实时快）"""
    total = sum(times)
    return {"segments": len(times), "mean": total / len(times) if times else 0.0, "max": max(times) if times else 0.0,
            "total": total, "speed": speech_seconds / total if total else 0.0}


def find_transcript(root: Path, key: str) -> Path:
    hits = [d for d in root.iterdir() if key in d.name and (d / "transcript.json").is_file()]
    if len(hits) != 1:
        raise SystemExit(f"--transcript {key!r} 匹配到 {len(hits)} 份转写稿：{[d.name for d in hits][:5]}（需要唯一匹配）")
    return hits[0]


# ---------------------------------------------------------------- 需要模型的部分（懒加载）
def load_audio(src: Path, start: float, end: float):
    import numpy as np
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "a.raw"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(start), "-to", str(end), "-i", str(src),
                        "-ac", "1", "-ar", str(SR), "-f", "s16le", str(wav)], check=True)
        return np.frombuffer(wav.read_bytes(), np.int16).astype(np.float32) / 32768


def vad_segments(audio, min_silence_ms=500, max_speech_s=15, pad_ms=200):
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    ts = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=min_silence_ms,
                                                 max_speech_duration_s=max_speech_s, speech_pad_ms=pad_ms))
    return [(t["start"], t["end"]) for t in ts]


def make_recognizer(model: str):
    import mlx_whisper
    mlx_whisper.transcribe(__import__("numpy").zeros(SR * 2, "float32"), path_or_hf_repo=model)   # 预热（含加载）

    def run(chunk, language):
        r = mlx_whisper.transcribe(chunk, path_or_hf_repo=model, language=None if language == "auto" else language,
                                   condition_on_previous_text=False)
        return r["text"]
    return run


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--transcript", required=True, help="转写稿目录名里的一段文字（唯一匹配）")
    ap.add_argument("--start", type=float, default=120, help="从第几秒之后开始找（默认 120）")
    ap.add_argument("--dur", type=float, default=60, help="取多长（秒，默认 60）")
    ap.add_argument("--model", action="append", help="mlx 模型（可重复），默认 large-v3-turbo")
    ap.add_argument("--language", default="auto")
    ap.add_argument("--root", default=str(Path("~/VoiceNotes/transcripts").expanduser()))
    a = ap.parse_args(argv)
    models = a.model or ["mlx-community/whisper-large-v3-turbo"]

    d = find_transcript(Path(a.root), a.transcript)
    data = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
    win = pick_window(data["utterances"], a.start, a.dur)
    if not win:
        raise SystemExit("这个范围里没有完整的句子，换个 --start")
    s0, s1, ref = win
    audio = load_audio(d / "audio.m4a", s0, s1)
    segs = vad_segments(audio)
    speech = sum(e - s for s, e in segs) / SR
    print(f"转写稿 {d.name}\n片段 {s0:.0f}–{s1:.0f}s（{len(audio) / SR:.0f}s），VAD 切成 {len(segs)} 段，语音共 {speech:.0f}s")
    for model in models:
        run = make_recognizer(model)
        times, hyp = [], []
        for s, e in segs:
            t = time.time()
            hyp.append(run(audio[s:e], a.language))
            times.append(time.time() - t)
        st = summarize(times, speech)
        print(f"{model.split('/')[-1]}: 每段平均 {st['mean']:.2f}s、最慢 {st['max']:.2f}s；"
              f"{speech:.0f}s 语音共用 {st['total']:.1f}s（{st['speed']:.1f}x 实时）；错误率 {error_rate(ref, ' '.join(hyp)):.0%}")


if __name__ == "__main__":
    sys.exit(main())
