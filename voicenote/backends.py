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

from . import hardware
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
_PIPE_ERRORS = {}  # (同上) -> (失败原因, 时间)；刚失败过的直接说原因，不再去网络撞一遍
_FAIL_TTL = 300.0
_WHISPER_CACHE = {}  # (model, device, compute_type, cpu_threads) -> WhisperModel


def load_diarization_pipeline(cfg):
    import torch

    hardware.import_pyannote()          # 顺便把“torchcodec 没装好”的无关警告压掉
    from pyannote.audio import Pipeline

    name, tok = cfg["diarization_model"], cfg.get("hf_token") or None
    if not tok and "community-1" in str(name):
        # speaker-diarization-community-1 在 Hugging Face 上是 gated 的：没填 token 一定加载不了。
        # 直接给出结论，别让每次转写都去网络上撞一次（每次白等几十秒）。
        raise RuntimeError(f"{name} 需要 Hugging Face token（它是要同意条款的 gated 模型）："
                           f"在设置里填 hf_token，或换一个不需要授权的说话人分离模型")
    device = hardware.resolve_device(cfg)
    key = (name, tok, device)
    if key in _PIPE_CACHE:
        return _PIPE_CACHE[key]
    failed = _PIPE_ERRORS.get(key)
    if failed and time.monotonic() - failed[1] < _FAIL_TTL:
        raise RuntimeError(failed[0])      # 刚失败过：直接说原因，不再去网络上重试
    try:
        p = Pipeline.from_pretrained(name, token=tok)
    except TypeError:
        p = Pipeline.from_pretrained(name, use_auth_token=tok)
    except Exception as e:
        _PIPE_ERRORS[key] = (f"{type(e).__name__}: {e}", time.monotonic())
        raise
    if p is None:
        msg = f"无法加载 {name}：请在 Hugging Face 上接受该模型条款，并在配置中填写 hf_token"
        _PIPE_ERRORS[key] = (msg, time.monotonic())
        raise RuntimeError(msg)
    hardware.tune_torch(cfg)
    p.to(hardware.torch_device(cfg))
    _PIPE_CACHE[key] = p
    return p


def _single_speaker(wav: np.ndarray) -> list:
    """不区分说话人时的一整段：所有词都归给 SPEAKER_00。模型下不下来也能继续转写"""
    return [(0.0, len(wav) / SR, "SPEAKER_00")]


def diarize(wav: np.ndarray, cfg, num_speakers=None, min_speakers=None, max_speakers=None, info=None):
    """说话人分离。auto（默认）下模型不可用（没 token、条款没接受、断网）就退化为不区分，
    让转写照常出结果；配置成 on 时失败就报错，配置成 off 时不做分离。
    info（dict，可选）收到这次实际发生了什么：diarization = ok / off / unavailable，不可用时附 diarization_error"""
    info = info if info is not None else {}
    if not hardware.diarization_enabled(cfg):
        info["diarization"] = "off"
        return _single_speaker(wav)
    mode = str((cfg or {}).get("diarization") or "auto").strip().lower()
    try:
        pipe = load_diarization_pipeline(cfg)
    except Exception as e:
        if mode == "on":
            raise
        print(f"  ⚠ {e}")
        print("  ⚠ 说话人分离不可用，这次不区分说话人（文字照常转写；配好 hf_token 后重新转写即可）")
        info["diarization"], info["diarization_error"] = "unavailable", str(e)
        return _single_speaker(wav)
    info["diarization"] = "ok"
    import torch

    kw = {}
    if num_speakers:
        kw["num_speakers"] = int(num_speakers)
    if min_speakers:
        kw["min_speakers"] = int(min_speakers)
    if max_speakers:
        kw["max_speakers"] = int(max_speakers)
    hardware.tune_torch(cfg)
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


def _load_whisper(cfg, device, compute_type):
    """按 (模型, 设备, 精度, 线程数) 缓存 WhisperModel；有 GPU 时连批处理管道一起缓存"""
    from faster_whisper import WhisperModel

    threads = hardware.cpu_threads(cfg) if device == "cpu" else 1
    wkey = (cfg["whisper_model"], device, compute_type, threads)
    entry = _WHISPER_CACHE.get(wkey)
    if entry is not None:
        return entry
    model = WhisperModel(cfg["whisper_model"], device=device, compute_type=compute_type,
                         cpu_threads=threads, num_workers=1)
    batched = None
    if device == "cuda":
        try:
            from faster_whisper import BatchedInferencePipeline
            batched = BatchedInferencePipeline(model=model)
        except Exception:   # 老版本没有批处理：逐段解码也能跑
            batched = None
    entry = (model, batched)
    _WHISPER_CACHE[wkey] = entry
    return entry


def _decode(engine, wav_path, kw, multilingual):
    """跑一次解码并返回 (词列表, info)。`multilingual` 这些参数只有新版本支持，不支持就退回老调用"""
    last = None
    options = [{**kw, "multilingual": multilingual}, dict(kw)] if multilingual is not None else [dict(kw)]
    for opts in options:
        try:
            segments, info = engine.transcribe(str(wav_path), **opts)
            return list(segments), info          # list() 才会真正开始解码，出错在这里能抓到
        except TypeError as e:                   # 这版没有 multilingual 之类的参数
            last = e
    raise last


def transcribe_local(wav_path: Path, wav: np.ndarray, cfg: dict, language: str,
                     num_speakers=None, min_speakers=None, max_speakers=None, initial_prompt=None, run_info=None):
    """run_info（dict，可选）收到这次**实际**发生了什么，而不是配置里想要什么：
    device = Whisper 真正用的设备（GPU 失败退回 CPU 后是 cpu）、fell_back = 退回的原因、
    diarization = ok / off / unavailable。流水线据此写进转写稿，并把降级告诉用户。"""
    run_info = run_info if run_info is not None else {}
    device = hardware.whisper_device(cfg)           # CTranslate2 只认 cpu / cuda；mps 是 PyTorch 的设备，不能传给它
    compute_type = hardware.whisper_compute_type(cfg, device)
    batch_size = hardware.whisper_batch_size(cfg, device)
    run_info["device"] = device
    print(f"  · 本地转写（{cfg['whisper_model']}，{hardware.summary(cfg)}）…")

    kw = dict(language=None if language == "auto" else language, word_timestamps=True,
              vad_filter=True, beam_size=5)
    if language.startswith("zh"):  # 中文提示可以让 Whisper 输出简体字，而不是繁体
        initial_prompt = "以下是普通话的句子。" + (initial_prompt or "")
    if initial_prompt:  # 学到的术语和人名，让 Whisper 一开始就倾向写对
        kw["initial_prompt"] = initial_prompt
    multilingual = language == "auto"   # faster-whisper ≥1.1：逐段识别语言，适合中英混说

    try:
        model, batched = _load_whisper(cfg, device, compute_type)
        if batched is not None and batch_size:
            try:
                segments, info = _decode(batched, wav_path, {**kw, "batch_size": batch_size}, multilingual)
            except Exception as e:   # 批处理在个别音频上会失败（OOM 等）：退回逐段解码，不掉结果
                print(f"  ⚠ 批处理转写失败（{type(e).__name__}: {e}），改用逐段解码")
                batch_size = 0
                segments, info = _decode(model, wav_path, kw, multilingual)
        else:
            segments, info = _decode(model, wav_path, kw, multilingual)
    except Exception as e:
        if device == "cpu":
            raise
        # GPU 不可用（缺 cuDNN / cuBLAS、显存被占、驱动不匹配）：退回 CPU 也要把这条录完
        print(f"  ⚠ GPU 转写不可用（{type(e).__name__}: {e}），改用 CPU")
        run_info["device"], run_info["fell_back"] = "cpu", f"{type(e).__name__}: {e}"
        model, _ = _load_whisper(cfg, "cpu", "int8")
        segments, info = _decode(model, wav_path, kw, multilingual)

    words = [(w.start, w.end, w.word) for s in segments for w in (s.words or [])]
    print("  · 本地说话人分离（pyannote）…")
    turns = diarize(wav, cfg, num_speakers, min_speakers, max_speakers, info=run_info)
    return assign_words(words, turns), info.language
