"""转写稿的读取与修改：改说话人、改文字。所有修改都会同时：
  1. 写回 transcript.json（并重新生成 .md / .txt），rev 加 1
  2. 记入学习记录（learning.py）
  3. 改说话人时，把该说话人的声纹存进声纹库，下次自动认出
"""
import re
import threading
from pathlib import Path

from . import learning
from . import transcript as T

_LOCK = threading.RLock()
_ID_OK = re.compile(r"^[\w\-. ]+$")
MAX_TEXT = 20000


class NotFound(KeyError):
    pass


def resolve_dir(cfg, tid: str) -> Path:
    """把界面传来的转写稿 id 解析成目录；id 只允许普通文件名字符，防止路径穿越"""
    if not tid or not _ID_OK.match(tid) or tid.startswith("."):
        raise NotFound(f"找不到转写稿：{tid}")
    d = Path(cfg["output_dir"]) / tid
    if not (d / "transcript.json").is_file():
        raise NotFound(f"找不到转写稿：{tid}")
    return d


def list_transcripts(cfg) -> list:
    root = Path(cfg["output_dir"])
    out = []
    if not root.exists():
        return out
    for d in root.iterdir():
        if not (d / "transcript.json").is_file():
            continue
        try:
            data = T.load(d)
        except (OSError, ValueError):
            continue
        out.append({
            "id": d.name, "title": data.get("title", d.name),
            "recorded": data.get("recorded") or data.get("created", ""),
            "created": data.get("created", ""), "duration": data.get("duration", 0),
            "language": data.get("language"),
            "speakers": [T.display_name(data, s) for s in sorted(data["speakers"], key=T.speaker_order)],
            "edited": int(data.get("rev", 0)) > 0,
        })
    out.sort(key=lambda t: t["recorded"], reverse=True)
    return out


def get(cfg, tid: str) -> dict:
    d = resolve_dir(cfg, tid)
    data = T.load(d)
    data["id"] = d.name
    data["has_audio"] = audio_path(d, data) is not None
    data.setdefault("languages", T.detect_languages(data["utterances"]))
    for s in data["speakers"]:
        data["speakers"][s]["display"] = T.display_name(data, s)
    return data


BROWSER_AUDIO = {".m4a", ".mp3", ".wav", ".aac", ".mp4"}


def audio_path(d: Path, data: dict):
    """网页播放用的音频：优先用转写时存下的压缩副本，其次用原文件（浏览器能播的格式）"""
    copy = d / data.get("audio", "audio.m4a")
    if copy.is_file():
        return copy
    src = Path(data.get("source", ""))
    if src.is_file() and src.suffix.lower() in BROWSER_AUDIO:
        return src
    return None


# ---------------------------------------------------------------- 声纹
def save_voiceprint(cfg, d: Path, data: dict, spk: str, name: str) -> bool:
    """把某个说话人的声纹存到 name 名下。没有声纹数据（发言太短、或没装声纹依赖）时返回 False"""
    npz = Path(d) / "embeddings.npz"
    if not npz.exists():
        return False
    try:
        import numpy as np
        from .voiceprint import VoiceDB
    except ImportError:
        return False
    with np.load(npz) as z:
        if spk not in z.files:
            return False
        vecs = z[spk]
    VoiceDB(cfg["db_path"]).add(name, vecs, data["embedding_model"], str(Path(d).resolve()), spk)
    return True


def _next_speaker_id(data: dict) -> str:
    return f"S{max([T.speaker_order(s) for s in data['speakers']] + [0]) + 1}"


def _find_speaker(data: dict, name: str):
    key = name.lower()
    return next((s for s in sorted(data["speakers"], key=T.speaker_order)
                 if T.display_name(data, s).lower() == key), None)


def _bump(data: dict) -> None:
    data["rev"] = int(data.get("rev", 0)) + 1


def _clean_name(name) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("名字不能为空")
    return T.sanitize_name(name)


# ---------------------------------------------------------------- 修改
def rename_speaker(cfg, tid: str, spk: str, new_name: str) -> dict:
    """把整个说话人（这个人的所有发言）改名。新名字如果已经是本稿里另一位说话人，就合并成一个人。"""
    new_name = _clean_name(new_name)
    with _LOCK:
        d = resolve_dir(cfg, tid)
        data = T.load(d)
        if spk not in data["speakers"]:
            raise NotFound(f"没有说话人 {spk}")
        old_name = T.display_name(data, spk)
        stored = save_voiceprint(cfg, d, data, spk, new_name)
        other = _find_speaker(data, new_name)
        merged = None
        if other and other != spk:
            for u in data["utterances"]:
                if u["speaker"] == spk:
                    u["speaker"] = other
            del data["speakers"][spk]
            data["speakers"][other].update(name=T.display_name(data, other), confirmed=True)
            merged = other
        else:
            m = data["speakers"][spk]
            m.clear()
            m.update(name=new_name, confirmed=True)
        _bump(data)
        T.save(d, data)
        learning.learn_speaker(cfg, "speaker_rename", transcript=d.name, speaker=spk, **{"from": old_name},
                               to=new_name, merged_into=merged, voiceprint_saved=stored)
    return {"data": get(cfg, tid), "voiceprint_saved": stored, "merged_into": merged}


def reassign_utterance(cfg, tid: str, index: int, new_name: str) -> dict:
    """只改某一句话的说话人"""
    new_name = _clean_name(new_name)
    with _LOCK:
        d = resolve_dir(cfg, tid)
        data = T.load(d)
        u = _utt(data, index)
        old_spk = u["speaker"]
        old_name = T.display_name(data, old_spk)
        spk = _find_speaker(data, new_name)
        if spk == old_spk:
            return {"data": get(cfg, tid)}
        if spk is None and sum(1 for x in data["utterances"] if x["speaker"] == old_spk) == 1:
            # 这位说话人只有这一句话：直接给他起名，比“新建一个再删掉旧的”更合理，声纹也跟着走
            return rename_speaker(cfg, tid, old_spk, new_name)
        if spk is None:
            spk = _next_speaker_id(data)
            data["speakers"][spk] = {"name": new_name, "confirmed": True}
        u["speaker"] = spk
        if not any(x["speaker"] == old_spk for x in data["utterances"]):
            del data["speakers"][old_spk]  # 原说话人已经没有发言了
        _bump(data)
        T.save(d, data)
        learning.learn_speaker(cfg, "speaker_reassign", transcript=d.name, index=index,
                               **{"from": old_name}, to=new_name, text=u["text"][:200])
    return {"data": get(cfg, tid)}


def edit_utterance(cfg, tid: str, index: int, text: str) -> dict:
    """修改一句话的文字。第一次修改时保留识别出的原文（asr），并把改动记入学习记录"""
    if not isinstance(text, str):
        raise ValueError("text 必须是字符串")
    text = re.sub(r"\s*\n\s*", " ", text).strip()
    if not text:
        raise ValueError("文字不能为空")
    if len(text) > MAX_TEXT:
        raise ValueError("文字太长")
    with _LOCK:
        d = resolve_dir(cfg, tid)
        data = T.load(d)
        u = _utt(data, index)
        before = u["text"]
        if text == before:
            return {"data": get(cfg, tid), "learned": []}
        u.setdefault("asr", before)
        u["text"] = text
        u["edited"] = True
        u.pop("auto_fixed", None)  # 用户已经亲自确认过这句话
        _bump(data)
        T.save(d, data)
        pairs = learning.learn_text_edit(cfg, d.name, index, T.display_name(data, u["speaker"]), before, text)
    return {"data": get(cfg, tid), "learned": [[p["wrong"], p["right"]] for p in pairs]}


def rename_title(cfg, tid: str, title: str) -> dict:
    """修改录音名称（只改显示名，不动 iCloud 里的原文件）"""
    if not isinstance(title, str):
        raise ValueError("名称必须是文字")
    title = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", title)).strip()
    if not title:
        raise ValueError("录音名称不能为空")
    if len(title) > 120:
        raise ValueError("录音名称太长（最多 120 字）")
    with _LOCK:
        d = resolve_dir(cfg, tid)
        data = T.load(d)
        if data.get("title") != title:
            data["title"] = title  # 不影响内容，所以不增加 rev，已生成的摘要不会被标为过期
            T.save(d, data)
    return {"data": get(cfg, tid)}


def _utt(data: dict, index) -> dict:
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(data["utterances"]):
        raise NotFound("没有这一句")
    return data["utterances"][index]
