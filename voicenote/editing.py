"""校核工具：无损清单隐藏、批量操作与先预览再提交的重新转录。

不调用 pipeline.process：它会覆盖旧转写稿和声纹。所有识别都在临时文件上运行，
仅确认预览后通过 store._commit 写入一条可撤销历史，不修改原音频或学习词库。
"""
import copy
import hashlib
import json
import math
import re
import secrets
import tempfile
import threading
import time
import wave
from pathlib import Path

from . import config as C, history as H, library, store, transcript as T

_PLANS = {}
_PLAN_LOCK = threading.Lock()
_ASR_LOCK = threading.Lock()
PLAN_TTL = 3600
MAX_PLANS = 8


def _ignored_path():
    return C.CONFIG_PATH.parent / "ignored-recordings.json"


def ignored_ids():
    path = _ignored_path()
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return set(data.get("ids", []))


def hide_recordings(cfg, ids, confirm=False, restore=False):
    if confirm is not True:
        raise ValueError("请先确认清除清单（不会删除音频）")
    if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids):
        raise ValueError("录音编号必须是字符串列表")
    path = _ignored_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with T.file_lock(path.with_suffix(".lock")):
        hidden = ignored_ids()
        if restore:
            changed = len(hidden)
            hidden.clear()
        else:
            pending = {r["id"] for r in library.scan(cfg)["items"] if not r["transcript_id"]}
            requested = set(ids)
            if not requested.issubset(pending):
                raise store.Stale("清单已变化，请刷新后重试")
            changed = len(requested - hidden)
            hidden.update(requested)
        T.write_atomic(path, json.dumps({"ids": sorted(hidden)}, ensure_ascii=False))
    return {"changed": changed}


def _fingerprint(data):
    # 不把纯校对标记视为内容变化；正文、时间、说话人或版本变化则严格拒绝覆盖。
    material = {"rev": data.get("rev", 0), "speakers": data["speakers"],
                "utterances": [{k: u.get(k) for k in ("id", "start", "end", "speaker", "text")}
                               for u in data["utterances"]]}
    return hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _select(data, ids):
    if not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids):
        raise ValueError("请先选择句子")
    found = {u["id"] for u in data["utterances"]}
    if not set(ids).issubset(found):
        raise store.Stale("所选句子已变动，请刷新后重试")
    return set(ids)


def _remember(cfg, tid, before, after, label, changes):
    token = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _PLAN_LOCK:
        for key in list(_PLANS):
            if _PLANS[key]["expires"] < now:
                del _PLANS[key]
        if len(_PLANS) >= MAX_PLANS:
            del _PLANS[next(iter(_PLANS))]
        _PLANS[token] = {"expires": now + PLAN_TTL, "root": str(Path(cfg["output_dir"]).resolve()),
                         "tid": tid, "fingerprint": _fingerprint(before), "after": after, "label": label}
    return {"token": token, "changes": changes, "label": label,
            "old_count": len(before["utterances"]), "new_count": len(after["utterances"])}


def apply_plan(cfg, tid, token, confirm=False):
    if confirm is not True:
        raise ValueError("请确认应用预览结果")
    if not isinstance(token, str):
        raise ValueError("缺少预览编号")
    with _PLAN_LOCK:
        plan = _PLANS.get(token)
    if not plan or plan["expires"] < time.monotonic():
        raise store.Stale("预览已失效，请重新预览")
    if plan["tid"] != tid or plan["root"] != str(Path(cfg["output_dir"]).resolve()):
        raise ValueError("预览不属于当前转写稿或资料库")
    with store._tlock(tid):
        d, current = store._load_for_edit(cfg, tid)
        if _fingerprint(current) != plan["fingerprint"]:
            raise store.Stale("预览后转写稿已被修改，未覆盖任何内容，请重新预览")
        after = copy.deepcopy(plan["after"])
        after["title"] = current.get("title", after.get("title", ""))
        reviewed = {u["id"]: u["text"] for u in current["utterances"] if u.get("proofread")}
        for u in after["utterances"]:
            if reviewed.get(u["id"]) == u["text"]:
                u["proofread"] = True
        store._commit(d, after, plan["label"], H.snapshot(current))
        result = {"data": store.get(cfg, tid), "undo_seq": H.peek(d, "undo")[0]}
    with _PLAN_LOCK:
        _PLANS.pop(token, None)
    return result


def delete_selected(cfg, tid, ids, rev, confirm=False):
    if confirm is not True:
        raise ValueError("请先确认批量删除句子")
    with store._tlock(tid):
        d, data = store._load_for_edit(cfg, tid)
        if rev != data.get("rev", 0):
            raise store.Stale("转写稿已修改，请刷新后重试")
        selected = _select(data, ids)
        before = H.snapshot(data)
        data["utterances"] = [u for u in data["utterances"] if u["id"] not in selected]
        store._drop_empty_speakers(data)
        # 声纹与说话人资料保留，撤销后可完整找回。
        store._commit(d, data, f"批量删除 {len(selected)} 句", before)
        return {"data": store.get(cfg, tid), "deleted": len(selected), "undo_seq": H.peek(d, "undo")[0]}


def replace_preview(cfg, tid, find, replacement, match_case=False):
    if not isinstance(find, str) or not find or len(find) > 1000:
        raise ValueError("查找文本不能为空，且不能超过 1000 字")
    if not isinstance(replacement, str) or len(replacement) > 10000:
        raise ValueError("替换文本不能超过 10000 字")
    if type(match_case) is not bool:
        raise ValueError("区分大小写必须是布尔值")
    with store._tlock(tid):
        _, before = store._load_for_edit(cfg, tid)
    after = copy.deepcopy(before)
    pattern = re.compile(re.escape(find), 0 if match_case else re.IGNORECASE)
    changes = []
    for i, u in enumerate(after["utterances"]):
        old = u["text"]
        new, n = pattern.subn(lambda _: replacement, old)
        if not n or old == new:
            continue
        if not new.strip():
            raise ValueError("替换会产生空句子，请用批量删除移除整句")
        changes.append({"index": i + 1, "before": old, "after": new, "count": n})
        u["text"], u["edited"] = new, True
    return _remember(cfg, tid, before, after, "全文查找替换", changes)


def _recognize(path, cfg, preserve_speakers=True):
    from . import audio, backends, learning
    language = cfg.get("language", "auto")
    backend = cfg.get("backend", "local")
    if backend == "local":
        wav = audio.load_wav(path)
        local_cfg = {**cfg, "diarization": "off"} if preserve_speakers else cfg
        utts, _ = backends.transcribe_local(path, wav, local_cfg, language,
                                            initial_prompt=learning.initial_prompt(cfg) or None)
    elif backend == "deepgram":
        utts, _ = backends.transcribe_deepgram(path, cfg, language)
    elif backend == "assemblyai":
        utts, _ = backends.transcribe_assemblyai(path, cfg, language)
    else:
        raise ValueError("未知转写引擎")
    return learning.apply_to_utterances(cfg, utts)


def _clip(wav_path, target, start, end):
    with wave.open(str(wav_path), "rb") as src:
        rate, total = src.getframerate(), src.getnframes()
        lo, hi = max(0, int(start * rate)), min(total, int(end * rate))
        if hi <= lo:
            raise ValueError("句子的时间范围没有有效音频")
        src.setpos(lo)
        with wave.open(str(target), "wb") as dst:
            dst.setparams(src.getparams())
            dst.writeframes(src.readframes(hi - lo))


def _to_wav(source, target):
    from .audio import to_wav
    to_wav(source, target)


def retranscribe_preview(cfg, tid, ids=None):
    with store._tlock(tid):
        d, before = store._load_for_edit(cfg, tid)
        source = library.resolve_source(before.get("source"), cfg)
        if not source.is_file():
            source = store.audio_path(d, before, cfg)
        if source is None or not source.is_file():
            raise ValueError("没有原音频或播放副本，无法重新转录")
        selected = None if ids is None else _select(before, ids)
    # 与其它重新转录操作互斥，避免重复载入 GPU 模型。普通转录队列由接口层检查。
    if not _ASR_LOCK.acquire(blocking=False):
        raise ValueError("另一个重新转录任务正在执行，请稍后重试")
    try:
        after = copy.deepcopy(before)
        changes = []
        with tempfile.TemporaryDirectory(prefix="voicenote-review-") as tmp:
            full = Path(tmp) / "full.wav"
            _to_wav(source, full)
            if selected is not None:
                for i, u in enumerate(after["utterances"]):
                    if u["id"] not in selected:
                        continue
                    clip = Path(tmp) / "clip.wav"
                    _clip(full, clip, float(u["start"]), float(u["end"]))
                    recognized = _recognize(clip, cfg)
                    text = ""
                    for part in recognized:
                        text = T.join_text(text, part.get("text", "").strip())
                    if not text.strip():
                        raise ValueError(f"第 {i + 1} 句没有识别出文字，未修改任何句子")
                    changes.append({"index": i + 1, "before": u["text"], "after": text})
                    u["text"] = text
                    for flag in ("proofread", "edited", "llm_fixed", "llm_tidy", "auto_fixed", "asr"):
                        u.pop(flag, None)
            else:
                old = before["utterances"]
                recognized = _recognize(full, cfg, preserve_speakers=bool(old))
                if not old:
                    after["speakers"] = {}
                with wave.open(str(full), "rb") as wav:
                    duration = wav.getnframes() / wav.getframerate()
                new_utts = []
                for part in recognized:
                    start, end = float(part["start"]), float(part["end"])
                    text = part.get("text", "").strip()
                    if not math.isfinite(start + end) or not (0 <= start < min(end, duration) and end <= duration + 0.5):
                        raise ValueError("识别结果时间范围无效，未修改原稿")
                    if not text:
                        continue
                    if old:
                        ref = max(old, key=lambda u: (max(0, min(end, u["end"]) - max(start, u["start"])),
                                                     -abs(start - u["start"])))
                        speaker = ref["speaker"]
                    else:
                        speaker = part.get("speaker") or "S1"
                        after["speakers"].setdefault(speaker, {"name": "", "confirmed": False})
                    new_utts.append({"id": T.take_id(after), "start": start, "end": min(end, duration),
                                     "speaker": speaker, "text": text})
                    changes.append({"index": len(new_utts), "start": start, "end": min(end, duration), "after": text})
                if not new_utts:
                    raise ValueError("没有识别出文字，原稿保持不变")
                after["utterances"] = new_utts
        label = "整条录音重新转录" if selected is None else f"重新转录 {len(selected)} 句"
        result = _remember(cfg, tid, before, after, label, changes)
        if selected is None:
            result["original"] = [{k: u[k] for k in ("start", "end", "text")} for u in before["utterances"]]
        return result
    finally:
        _ASR_LOCK.release()
