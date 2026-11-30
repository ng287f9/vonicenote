"""转写后端：local（faster-whisper + pyannote）、assemblyai、deepgram
每个后端返回 (utterances, language)，utterances = [{speaker, start, end, text}]，时间单位秒"""
import json
import mimetypes
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

from .audio import SR
from .transcript import join_text


# ---------------------------------------------------------------- HTTP 工具
def _http(method, url, headers=None, data=None, timeout=600):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url} 失败：HTTP {e.code} {e.read().decode('utf-8', 'ignore')[:500]}") from None


# ---------------------------------------------------------------- AssemblyAI
def transcribe_assemblyai(src: Path, cfg: dict, language: str, num_speakers=None):
    key = cfg.get("assemblyai_api_key")
    if not key:
        raise RuntimeError("未配置 assemblyai_api_key（或环境变量 ASSEMBLYAI_API_KEY）")
    base = "https://api.assemblyai.com/v2"
    h = {"authorization": key}
    print("  ↑ 上传到 AssemblyAI…")
    up = _http("POST", f"{base}/upload", {**h, "content-type": "application/octet-stream"}, src.read_bytes())
    body = {"audio_url": up["upload_url"], "speaker_labels": True, "punctuate": True, "format_text": True}
    if language == "auto":
        body["language_detection"] = True
    else:
        body["language_code"] = language
    if num_speakers:
        body["speakers_expected"] = int(num_speakers)
    if cfg.get("assemblyai_speech_model"):
        body["speech_model"] = cfg["assemblyai_speech_model"]
    job = _http("POST", f"{base}/transcript", {**h, "content-type": "application/json"},
                json.dumps(body).encode("utf-8"))
    print("  … 等待转写结果")
    max_wait = float(cfg.get("assemblyai_max_wait", 1800))  # P2-2：总超时，默认 30 分钟
    deadline = time.monotonic() + max_wait
    while True:
        res = _http("GET", f"{base}/transcript/{job['id']}", h)
        if res["status"] == "completed":
            break
        if res["status"] == "error":
            raise RuntimeError(f"AssemblyAI 错误：{res.get('error')}")
        if time.monotonic() > deadline:
            raise RuntimeError(f"AssemblyAI 轮询超过 {max_wait:.0f}s 未完成，放弃等待")
        time.sleep(3)
    utts = [{"speaker": u["speaker"], "start": u["start"] / 1000, "end": u["end"] / 1000, "text": u["text"]}
            for u in res.get("utterances") or []]
    return utts, res.get("language_code")


# ---------------------------------------------------------------- Deepgram
def transcribe_deepgram(src: Path, cfg: dict, language: str, num_speakers=None):
    key = cfg.get("deepgram_api_key")
    if not key:
        raise RuntimeError("未配置 deepgram_api_key（或环境变量 DEEPGRAM_API_KEY）")
    params = {"model": cfg.get("deepgram_model", "nova-3"), "diarize": "true", "smart_format": "true",
              "punctuate": "true", "utterances": "true"}
    if language == "auto":
        params["detect_language"] = "true"
    elif language.startswith("zh"):
        params["model"] = cfg.get("deepgram_zh_model", "nova-2")
        params["language"] = "zh-CN" if language == "zh" else language
    else:
        params["language"] = language          # en / multi（英语+欧洲语言混说）等
    url = "https://api.deepgram.com/v1/listen?" + urllib.parse.urlencode(params)
    ctype = mimetypes.guess_type(str(src))[0] or "audio/mp4"
    print("  ↑ 上传到 Deepgram…")
    res = _http("POST", url, {"Authorization": f"Token {key}", "Content-Type": ctype}, src.read_bytes())
    utts = [{"speaker": u.get("speaker", 0), "start": u["start"], "end": u["end"], "text": u["transcript"]}
            for u in res.get("results", {}).get("utterances") or []]
    lang = None
    try:
        lang = res["results"]["channels"][0].get("detected_language")
    except (KeyError, IndexError):
        pass
    return utts, lang or params.get("language")


# ---------------------------------------------------------------- 本地
_PIPE_CACHE = {}  # (diarization_model, hf_token, device) -> pipeline（P2-1：批处理不重复加载）
_WHISPER_CACHE = {}  # (model, compute_type) -> WhisperModel


def load_diarization_pipeline(cfg):
    import torch
    from pyannote.audio import Pipeline

    name, tok = cfg["diarization_model"], cfg.get("hf_token") or None
    key = (name, tok, cfg.get("device", "cpu"))
    if key in _PIPE_CACHE:
        return _PIPE_CACHE[key]
    try:
        p = Pipeline.from_pretrained(name, token=tok)
    except TypeError:
        p = Pipeline.from_pretrained(name, use_auth_token=tok)
    if p is None:
        raise RuntimeError(f"无法加载 {name}：请在 Hugging Face 上接受该模型条款，并在配置中填写 hf_token")
    p.to(torch.device(cfg.get("device", "cpu")))
    _PIPE_CACHE[key] = p
    return p


def diarize(wav: np.ndarray, cfg, num_speakers=None, min_speakers=None, max_speakers=None):
    import torch

    pipe = load_diarization_pipeline(cfg)
    kw = {}
    if num_speakers:
        kw["num_speakers"] = int(num_speakers)
    if min_speakers:
        kw["min_speakers"] = int(min_speakers)
    if max_speakers:
        kw["max_speakers"] = int(max_speakers)
    out = pipe({"waveform": torch.from_numpy(wav)[None], "sample_rate": SR}, **kw)
    # pyannote 4 返回 DiarizeOutput；3.x 直接返回 Annotation
    ann = getattr(out, "exclusive_speaker_diarization", None) or getattr(out, "speaker_diarization", out)
    return [(t.start, t.end, spk) for t, _, spk in ann.itertracks(yield_label=True)]


def assign_words(words: list, turns: list, max_gap: float = 1.0) -> list:
    """把带时间戳的词分配给说话人（按时间重叠最大），再合并成发言段"""
    utts = []
    for ws, we, text in words:
        best, best_ov = None, 0.0
        for ts, te, spk in turns:
            ov = min(we, te) - max(ws, ts)
            if ov > best_ov:
                best, best_ov = spk, ov
        if best is None and turns:  # 落在空隙里：取最近的
            mid = (ws + we) / 2
            best = min(turns, key=lambda t: min(abs(mid - t[0]), abs(mid - t[1])))[2]
        best = best if best is not None else "SPEAKER_00"
        if utts and utts[-1]["speaker"] == best and ws - utts[-1]["end"] <= max_gap:
            utts[-1]["end"] = we
            utts[-1]["text"] += text
        else:
            utts.append({"speaker": best, "start": ws, "end": we, "text": text})
    for u in utts:
        u["text"] = " ".join(u["text"].split()) if not any("\u4e00" <= c <= "\u9fff" for c in u["text"]) \
            else join_text("", u["text"].strip())
    return utts


def transcribe_local(wav_path: Path, wav: np.ndarray, cfg: dict, language: str,
                     num_speakers=None, min_speakers=None, max_speakers=None, initial_prompt=None):
    from faster_whisper import WhisperModel

    print(f"  · 本地转写（{cfg['whisper_model']}）…")
    wkey = (cfg["whisper_model"], cfg["whisper_compute_type"])
    global _WHISPER_CACHE
    model = _WHISPER_CACHE.get(wkey)
    if model is None:
        model = WhisperModel(cfg["whisper_model"], device="cpu", compute_type=cfg["whisper_compute_type"])
        _WHISPER_CACHE[wkey] = model
    kw = dict(language=None if language == "auto" else language, word_timestamps=True,
              vad_filter=True, beam_size=5)
    if language.startswith("zh"):  # 中文提示可以让 Whisper 输出简体字，而不是繁体
        initial_prompt = "以下是普通话的句子。" + (initial_prompt or "")
    if initial_prompt:  # 学到的术语和人名，让 Whisper 一开始就倾向写对
        kw["initial_prompt"] = initial_prompt
    try:  # faster-whisper ≥1.1：逐段识别语言，适合中英混说
        segments, info = model.transcribe(str(wav_path), multilingual=(language == "auto"), **kw)
    except TypeError:
        segments, info = model.transcribe(str(wav_path), **kw)
    words = [(w.start, w.end, w.word) for s in segments for w in (s.words or [])]
    print("  · 本地说话人分离（pyannote）…")
    turns = diarize(wav, cfg, num_speakers, min_speakers, max_speakers)
    return assign_words(words, turns), info.language