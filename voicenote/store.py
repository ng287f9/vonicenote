"""转写稿的读取与修改：改说话人、改文字、合并 / 拆分 / 删除句子。所有修改都会同时：
  0. 先把改之前的样子存进 history/，可以撤销、重做（history.py）
  1. 写回 transcript.json（并重新生成 .md / .txt），rev 加 1
  2. 记入学习记录（learning.py）
  3. 改说话人时，把该说话人的声纹存进声纹库，下次自动认出

并发规则（审查记录 H1 / M2）：
- 句子一律按“句子编号 id”定位，不按“第几句”。浏览器里的页面可能已经过期（开了两个标签页、AI 核对改了断句……），
  按位置会改到别的句子。修改请求还带上“我看到的这句话是什么样”，对不上就抛 Stale（HTTP 409），让界面刷新。
- 每份转写稿一把锁；很慢的计算（大模型、逐句声纹）在锁外做，回来先核对版本号 rev，再在锁内提交。
"""
import copy
import json
import re
import threading
import time
from pathlib import Path

from . import history as H
from . import activity, learning, library, llm, proofread, tidy
from . import transcript as T

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
_ID_OK = re.compile(r"^[\w\-. ]+$")
MAX_TEXT = 20000


def _tlock(tid: str) -> threading.RLock:
    """这份转写稿的锁（可重入）。不同转写稿互不影响，一份在做慢操作时，别的照常使用"""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(tid, threading.RLock())


class NotFound(KeyError):
    pass


class Stale(Exception):
    """界面上看到的和服务器上的对不上（别处改过了）。界面应该刷新，而不是硬改"""


class MergeConflict(Exception):
    """改名的新名字已经是本稿里另一位说话人：合并后无法再分开，所以要用户确认"""

    def __init__(self, info: dict):
        self.info = info
        super().__init__(f"本稿里已有「{info['name']}」（{'已确认' if info['confirmed'] else '自动识别'}）")


def resolve_dir(cfg, tid: str) -> Path:
    """把界面传来的转写稿 id 解析成目录；id 只允许普通文件名字符，防止路径穿越"""
    if not tid or not _ID_OK.match(tid) or tid.startswith("."):
        raise NotFound(f"找不到转写稿：{tid}")
    d = Path(cfg["output_dir"]) / tid
    if not (d / "transcript.json").is_file():
        raise NotFound(f"找不到转写稿：{tid}")
    return d


_LIST_CACHE = {}   # transcript.json 路径 → (mtime_ns, size, 列表里要显示的那一条)。没改过的不用重新解析


def list_transcripts(cfg) -> list:
    root = Path(cfg["output_dir"])
    out = []
    if not root.exists():
        return out
    alive = set()
    for d in root.iterdir():
        f = d / "transcript.json"
        try:
            st = f.stat()
        except OSError:
            continue
        key = str(f)
        alive.add(key)
        hit = _LIST_CACHE.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            out.append(hit[2])
            continue
        try:
            data = T.load(d)
        except (OSError, ValueError):
            continue
        entry = {
            "id": d.name, "title": data.get("title", d.name),
            "recorded": data.get("recorded") or data.get("created", ""),
            "created": data.get("created", ""), "duration": data.get("duration", 0),
            "language": data.get("language"),
            "speakers": [T.display_name(data, s) for s in sorted(data["speakers"], key=T.speaker_order)],
            "edited": int(data.get("rev", 0)) > 0,
        }
        _LIST_CACHE[key] = (st.st_mtime_ns, st.st_size, entry)
        out.append(entry)
    for key in [k for k in _LIST_CACHE if k not in alive and k.startswith(str(root))]:
        del _LIST_CACHE[key]
    out.sort(key=lambda t: t["recorded"], reverse=True)
    return out


def get(cfg, tid: str) -> dict:
    with _tlock(tid):
        d = resolve_dir(cfg, tid)
        data = T.load(d)
        T.ensure_ids(data)
        moved = T.merge_same_name_speakers(data)  # 旧版本或命令行标记留下的“两个同名的人”，打开时自动并成一个
        if moved:
            key = library.source_reference(d, cfg)
            for old, keep in moved.items():     # 声纹库里它们的声纹也改记到留下的那位名下，不留“幽灵”行
                _db_rekey(cfg, key, old, keep)
            learning.log_event(cfg, "speakers_merged", transcript=d.name, moved=moved)
            T.save(d, data)
        data["history"] = H.status(d)
    data["id"] = d.name
    data["has_audio"] = audio_path(d, data, cfg) is not None
    data.setdefault("languages", T.detect_languages(data["utterances"]))
    for s in data["speakers"]:
        data["speakers"][s]["display"] = T.display_name(data, s)
    return data


BROWSER_AUDIO = {".m4a", ".mp3", ".wav", ".aac", ".mp4"}


def audio_path(d: Path, data: dict, cfg=None):
    """网页播放用的音频：优先用转写时存下的压缩副本，其次用原文件（浏览器能播的格式）"""
    copy_ = d / data.get("audio", "audio.m4a")
    if copy_.is_file():
        return copy_
    from .library import resolve_source
    src = resolve_source(data.get("source", ""), cfg)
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
    with VoiceDB(cfg["db_path"]) as db:      # 用完就关：Windows 上没关的连接会一直占着 db 文件
        db.add(name, vecs, data["embedding_model"], library.source_reference(d, cfg), spk)
    return True


def _next_speaker_id(data: dict) -> str:
    return f"S{max([T.speaker_order(s) for s in data['speakers']] + [0]) + 1}"


def _find_speaker(data: dict, name: str):
    key = T.name_key(name)
    return next((s for s in sorted(data["speakers"], key=T.speaker_order)
                 if T.name_key(T.display_name(data, s)) == key), None)


def _bump(data: dict) -> None:
    data["rev"] = int(data.get("rev", 0)) + 1


def _commit(d: Path, data: dict, label: str, before: dict, db=None, learned=None, files=None) -> None:
    """保存一次修改：先记下“改之前的样子”（供撤销），再写文件。before 是修改之前取的快照"""
    H.push(d, label, before, db=db, learned=learned, files=files)
    _bump(data)
    T.save(d, data)


def _db_capture(cfg, pairs):
    """声纹库里这些 (录音, 说话人) 现在的内容；没装声纹依赖时返回 None"""
    try:
        from .voiceprint import VoiceDB
    except ImportError:
        return None
    with VoiceDB(cfg["db_path"]) as db:
        return {"pairs": [list(p) for p in pairs], "rows": db.export_rows(pairs)}


def _db_apply(cfg, db) -> None:
    if not db:
        return
    try:
        from .voiceprint import VoiceDB
    except ImportError:
        return
    with VoiceDB(cfg["db_path"]) as vdb:
        vdb.replace_rows([tuple(p) for p in db["pairs"]], db["rows"])


def _db_rekey(cfg, source: str, old: str, new: str) -> None:
    try:
        from .voiceprint import VoiceDB
    except ImportError:
        return
    with VoiceDB(cfg["db_path"]) as db:
        db.rekey(source, old, new)


def _clean_name(name) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("名字不能为空")
    return T.sanitize_name(name)


def _uid(v) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError("句子编号不对")
    return v


def _find(data: dict, uid) -> int:
    """按句子编号找第几句。编号是被合并掉的句子的别名时说明界面过期了；找不到就是没有这一句"""
    uid = _uid(uid)
    for i, u in enumerate(data["utterances"]):
        if u.get("id") == uid:
            return i
    if T.utt_index_by_id(data, uid) is not None:
        raise Stale("这一句已经被合并到别的句子里了，页面已过期，请刷新")
    raise NotFound("没有这一句（可能已经被删掉了）")


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


def _load_for_edit(cfg, tid: str):
    d = resolve_dir(cfg, tid)
    data = T.load(d)
    T.ensure_ids(data)
    return d, data


# ---------------------------------------------------------------- 修改
def rename_speaker(cfg, tid: str, spk: str, new_name: str, merge: bool = False) -> dict:
    """把整个说话人（这个人的所有发言）改名。

    新名字如果已经是本稿里另一位说话人，默认不动，抛出 MergeConflict 让用户确认：
    合并后两个人的发言再也分不开，声纹也会存到同一个名字下。merge=True 表示用户已确认合并。"""
    new_name = _clean_name(new_name)
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        if spk not in data["speakers"]:
            raise NotFound(f"没有说话人 {spk}")
        other = T.find_same_name(data, spk, new_name)
        if other and not merge:   # 先检查，再存声纹：没确认之前不动声纹库
            meta = data["speakers"][other]
            raise MergeConflict({"speaker": other, "name": T.display_name(data, other),
                                 "confirmed": bool(meta.get("confirmed")), "current": T.display_name(data, spk)})
        if other:
            new_name = T.display_name(data, other)   # 合并时沿用已有的写法（大小写、空格），声纹库里也不会多出一个“新”的人
        old_name = T.display_name(data, spk)
        before = H.snapshot(data)
        key = library.source_reference(d, cfg)
        pairs = [(key, spk)] + ([(key, other)] if other else [])
        db_before = _db_capture(cfg, pairs) if (d / "embeddings.npz").exists() or other else None
        stored = save_voiceprint(cfg, d, data, spk, new_name)
        m = data["speakers"][spk]
        m.clear()
        m.update(name=new_name, confirmed=True)
        merged = None
        if other:
            keep, old = sorted((spk, other), key=T.speaker_order)
            T.merge_speakers(data, old, keep)
            _db_rekey(cfg, key, old, keep)   # 被并掉的那位的声纹改记到留下的名下
            merged = keep
        _commit(d, data, f"把「{old_name}」改名为「{new_name}」" + ("（合并成一个人）" if merged else ""), before, db=db_before)
        learning.learn_speaker(cfg, "speaker_rename", transcript=d.name, speaker=spk, **{"from": old_name},
                               to=new_name, merged_into=merged, voiceprint_saved=stored)
    return {"data": get(cfg, tid), "voiceprint_saved": stored, "merged_into": merged}


def reassign_utterance(cfg, tid: str, uid: int, new_name: str) -> dict:
    """只改某一句话的说话人"""
    new_name = _clean_name(new_name)
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        index = _find(data, uid)
        u = data["utterances"][index]
        old_spk = u["speaker"]
        old_name = T.display_name(data, old_spk)
        spk = _find_speaker(data, new_name)
        if spk == old_spk:   # 选了原来的说话人 = “这一句的发言人是对的”：标为已校对，作为声纹参照
            if not u.get("spk_locked"):
                before = H.snapshot(data)
                u["spk_locked"] = True
                u.pop("spk_auto", None)
                _commit(d, data, f"确认第 {index + 1} 句的发言人是「{old_name}」", before)
            return {"data": get(cfg, tid)}
        if spk is None and sum(1 for x in data["utterances"] if x["speaker"] == old_spk) == 1:
            # 这位说话人只有这一句话：直接给他起名，比“新建一个再删掉旧的”更合理，声纹也跟着走
            return rename_speaker(cfg, tid, old_spk, new_name)
        before = H.snapshot(data)
        if spk is None:
            spk = _next_speaker_id(data)
            data["speakers"][spk] = {"name": new_name, "confirmed": True}
        u["speaker"] = spk
        u["spk_locked"] = True      # 手工指定的，视为已校对
        u.pop("spk_auto", None)
        if not any(x["speaker"] == old_spk for x in data["utterances"]):
            del data["speakers"][old_spk]  # 原说话人已经没有发言了
        _commit(d, data, f"第 {index + 1} 句的说话人改为「{new_name}」", before)
        learning.learn_speaker(cfg, "speaker_reassign", transcript=d.name, index=index,
                               **{"from": old_name}, to=new_name, text=u["text"][:200])
    return {"data": get(cfg, tid)}


def edit_utterance(cfg, tid: str, uid: int, text: str, expect=None) -> dict:
    """修改一句话的文字。第一次修改时保留识别出的原文（asr），并把改动记入学习记录。

    expect：界面上这句话原来的文字。服务器上已经不是这样（别处改过 / AI 核对改过）就抛 Stale，不覆盖。"""
    if not isinstance(text, str):
        raise ValueError("text 必须是字符串")
    text = re.sub(r"\s*\n\s*", " ", text).strip()
    if not text:
        raise ValueError("文字不能为空")
    if len(text) > MAX_TEXT:
        raise ValueError("文字太长")
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        index = _find(data, uid)
        u = data["utterances"][index]
        before = u["text"]
        if expect is not None and not _same(str(expect), before):
            raise Stale("这句话刚刚在别处被改过了（比如 AI 核对），你的修改没有保存。页面已刷新，请按新的内容再改。")
        if text == before:
            return {"data": get(cfg, tid), "learned": []}
        snap = H.snapshot(data)
        # 大模型改过的地方，你又改了回去：说明那样改不对，记下来，以后核对时不再这样改；
        # 而且不能反过来把“大模型的输出”学成错写法（审查记录 H3）
        fix = u.get("llm_fixed") if isinstance(u.get("llm_fixed"), dict) else None
        undone = learning.undone_ai_pairs(fix, before, text) if fix and "before" in fix else []
        reverted = bool(undone) or (bool(u.get("llm_fixed")) and not (fix and "before" in fix) and text == u.get("asr"))
        u.setdefault("asr", before)
        u["text"] = text
        u["edited"] = True
        u["proofread"] = True
        u.pop("auto_fixed", None)  # 用户已经亲自确认过这句话
        if reverted:
            u.pop("llm_fixed", None)
            learning.reject_fix(cfg, original=(fix or {}).get("before", text), corrected=(fix or {}).get("after", before),
                                transcript_id=d.name)
        learned = learning.learn_text_edit(cfg, d.name, index, T.display_name(data, u["speaker"]), before, text,
                                           skip_inverse_of=undone)
        _commit(d, data, f"修改第 {index + 1} 句的文字", snap, learned=learned)
    in_pairs = {p["core_right"] for p in learned["pairs"]}
    notes = [f"{p['wrong']} → {p['right']}" for p in learned["pairs"]] + [f"术语 {a}" for a in learned["acronyms"] if a not in in_pairs] \
        + [f"删掉“{w}”" for w in learned.get("deleted", [])]
    return {"data": get(cfg, tid), "learned": notes, "rejected_fix": reverted}


def _drop_empty_speakers(data: dict) -> None:
    used = {u["speaker"] for u in data["utterances"]}
    for spk in [k for k in data["speakers"] if k not in used]:
        del data["speakers"][spk]


def merge_with_previous(cfg, tid: str, uid: int, prev=None) -> dict:
    """把这一句并进上一句：文字接在一起，时间连起来，说话人按上一句算。
    prev：界面上看到的“上一句”的编号；服务器上的上一句已经不是它，就抛 Stale。"""
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        index = _find(data, uid)
        utts = data["utterances"]
        if index < 1:
            raise ValueError("这是第一句，前面没有可以合并的句子")
        if prev is not None and utts[index - 1]["id"] != prev:
            raise Stale("这一句的上一句已经变了，页面已过期，请刷新后再合并")
        before = H.snapshot(data)
        a, b = utts[index - 1], utts[index]
        a_text, b_text = a["text"], b["text"]
        speaker_changed = a["speaker"] != b["speaker"]
        a["text"] = T.join_text(a_text, b_text)
        a["start"] = min(a["start"], b["start"])
        a["end"] = max(a["end"], b["end"])
        # 句子级时间范围已改变；旧逐词对齐不能再作为单句的边界。
        a.pop("words", None)
        a["aliases"] = sorted(set(a.get("aliases", [])) | set(b.get("aliases", [])) | {b["id"]})
        if a.get("asr") or b.get("asr"):  # 保留“识别原文”，供对照
            a["asr"] = T.join_text(a.get("asr", a_text), b.get("asr", b_text))
        a["edited"] = bool(a.get("edited") or b.get("edited"))
        if a.get("proofread") or b.get("proofread"):
            a["proofread"] = True
        if b.get("llm_fixed") or b.get("llm_tidy"):
            a.setdefault("llm_tidy", True)
        if a.get("auto_fixed") or b.get("auto_fixed"):
            a["auto_fixed"] = a.get("auto_fixed", []) + b.get("auto_fixed", [])
        del utts[index]
        _drop_empty_speakers(data)
        _commit(d, data, f"第 {index + 1} 句并入上一句", before)
        learning.log_event(cfg, "utterance_merge", transcript=d.name, into=a["id"], merged=b["id"],
                           text=a["text"][:200], speaker_changed=speaker_changed)
    return {"data": get(cfg, tid), "index": index - 1, "speaker_changed": speaker_changed}


def split_utterance(cfg, tid: str, uid: int, left: str, right: str, expect=None) -> dict:
    """把一句话从中间断开。left / right 是界面里光标前后的文字。
    转写稿里没有逐词时间，所以断点的时间按两边的说话量比例估算，可能差零点几秒。
    expect：界面上这句话原来的文字。服务器上已经不是这样，就抛 Stale（页面过期了）。
    不传 expect 时，left + right 必须就是服务器上这句话现在的文字（忽略空白）。传了的话，left + right
    可以和它不同——表示拆分的同时顺手改了字。"""
    left, right = re.sub(r"\s+", " ", str(left or "")).strip(), re.sub(r"\s+", " ", str(right or "")).strip()
    if not left or not right:
        raise ValueError("请把光标放在句子中间再拆分")
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        index = _find(data, uid)
        u = data["utterances"][index]
        before = u["text"]
        squash = lambda t: re.sub(r"\s+", "", t)
        if expect is not None:
            if not _same(str(expect), before):
                raise Stale("这句话刚刚在别处被改过了，页面已过期，请刷新后再拆分")
        elif squash(left + right) != squash(before):
            raise Stale("这句话刚刚在别处被改过了，页面已过期，请刷新后再拆分")
        snap = H.snapshot(data)
        wl, wr = max(T.text_units(left), 1), max(T.text_units(right), 1)
        cut = round(u["start"] + (u["end"] - u["start"]) * wl / (wl + wr), 2)
        cut = min(max(cut, u["start"]), u["end"])
        new_id = T.take_id(data)
        second = {"id": new_id, "speaker": u["speaker"], "start": cut, "end": u["end"], "text": right}
        if u.get("spk_locked"):
            second["spk_locked"] = True
        for key in ("proofread", "llm_fixed", "llm_tidy"):
            if u.get(key):
                second[key] = u[key]
        u["end"], u["text"] = cut, left
        if squash(left + right) != squash(before):   # 拆分时顺手改了字
            u["edited"] = second["edited"] = True
        elif u.get("edited"):
            second["edited"] = True
        u.pop("auto_fixed", None)
        u.pop("asr", None)  # 识别原文没法按断点拆开，不再保留
        data["utterances"].insert(index + 1, second)
        _commit(d, data, f"拆分第 {index + 1} 句", snap)
        learning.log_event(cfg, "utterance_split", transcript=d.name, id=u["id"], new_id=new_id, left=left[:100], right=right[:100])
    return {"data": get(cfg, tid), "index": index}


def delete_utterance(cfg, tid: str, uid: int) -> dict:
    """删掉一句话（比如只有“嗯”“呃”之类停顿词的碎片）。可以用“撤销”找回。"""
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        index = _find(data, uid)
        before = H.snapshot(data)
        u = data["utterances"].pop(index)
        _drop_empty_speakers(data)
        _commit(d, data, f"删除第 {index + 1} 句：{u['text'][:12]}", before)
        learning.log_event(cfg, "utterance_delete", transcript=d.name, id=u["id"], speaker=u["speaker"], text=u["text"][:200])
    return {"data": get(cfg, tid), "index": min(index, len(data["utterances"]))}


def mark_proofread(cfg, tid: str, uid: int) -> dict:
    """人工点了某一句的文字：不管有没有修改，都标为“已校对”。只是一个标记，不进撤销记录，也不让摘要过期"""
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        u = data["utterances"][_find(data, uid)]
        if not u.get("proofread"):
            u["proofread"] = True
            T.write_atomic(d / "transcript.json", json.dumps(data, ensure_ascii=False, indent=2))
    return {"ok": True}


def identify_rest(cfg, tid: str, upto: int) -> dict:
    """手工校对好前 upto 句的发言人之后，用这些句子的声纹，判断其余句子是谁说的。

    只改“谁说的”：文字、时间、断句都不变。前 upto 句，以及以前手工指定过发言人的句子，都作为参照（标为已校对）；
    其余句子里，当前说话人有参照的，逐句和各位说话人的参照声纹比较，够像、且明显比第二名像才改，拿不准的不动。
    整步可以撤销。逐句提取声纹很慢，在锁外做；回来发现转写稿被改过就放弃，请重试。"""
    from . import sentence_id
    if not isinstance(upto, int) or isinstance(upto, bool) or upto < 0:
        raise ValueError("请填写已校对到第几句")
    try:
        from . import pipeline
    except ImportError:
        raise ValueError("缺少声纹相关的依赖，请先安装：pip install -e '.[local]'") from None
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        utts = data["utterances"]
        upto = min(upto, len(utts))
        locked = {i for i, u in enumerate(utts) if u.get("spk_locked")} | set(range(upto))
        if len({utts[i]["speaker"] for i in locked}) < 2:
            raise ValueError("已校对的句子里只有一位说话人，没法区分谁是谁。请把校对的范围再往后放一些，直到至少包含两位说话人。")
        rev0, snapshot = data.get("rev", 0), copy.deepcopy(data)
    try:
        res = pipeline.sentence_scores(d, snapshot, cfg, locked, progress=lambda m: None)
    except FileNotFoundError as e:
        raise ValueError(str(e)) from None
    except ImportError:
        raise ValueError("缺少声纹相关的依赖，请先安装：pip install -e '.[local]'") from None
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        if data.get("rev", 0) != rev0:
            raise Stale("识别期间这份转写稿被改过了，结果已作废，请重试")
        utts = data["utterances"]
        verdict = sentence_id.plan(utts, res["scores"], res["short"],
                                   float(cfg.get("sentence_match_threshold", sentence_id.DEFAULT_THRESHOLD)),
                                   float(cfg.get("sentence_match_margin", sentence_id.DEFAULT_MARGIN)))
        before = H.snapshot(data)
        for i in locked:
            utts[i]["spk_locked"] = True
            utts[i].pop("spk_auto", None)
        names = lambda spk: T.display_name(data, spk)
        changes = []
        for c in verdict["changes"]:
            u = utts[c["index"]]
            changes.append({**c, "from_name": names(c["from"]), "to_name": names(c["to"]), "text": u["text"][:40]})
            u["speaker"] = c["to"]
            u["spk_auto"] = {"score": c["score"], "from": c["from"]}
        _drop_empty_speakers(data)
        _commit(d, data, f"按已校对的 {len(locked)} 句识别其余句子的发言人（改了 {len(changes)} 句）", before)
        learning.log_event(cfg, "sentence_identify", transcript=d.name, references=len(locked), changed=len(changes))
    return {"data": get(cfg, tid), "changes": changes, "references": len(locked),
            "refs_by_speaker": {names(k): v for k, v in res["refs"].items()},
            "same": verdict["same"], "uncertain": len(verdict["uncertain"]),
            "short": len(res["short"] - locked), "checked": len(res["scores"])}


PROGRESS = {}   # 转写稿 id → AI 核对进行到哪儿了（界面轮询 /progress 显示）


def review_progress(tid: str) -> dict:
    p = PROGRESS.get(tid)
    if not p:
        return {"running": False}
    return {**p, "running": True, "elapsed": round(time.time() - p["started"], 1)}


def llm_review(cfg, tid: str) -> dict:
    """AI 核对：先整理口语（去语气词、停顿和重复，加标点并断句），再按学习记录核对术语和缩写。
    人工校对过的句子也在范围内；两步都是“只做很小的改动”（程序检查），整步可以撤销。
    调用大模型很慢，在副本上算、锁外做；提交时每一句都核对“id 和文字还是原来那样”，对不上的跳过。

    - 几块同时问大模型（设置里的 llm_concurrency）；进度放在 PROGRESS 里，界面实时显示。
    - 「AI 核对用的模型」填了就用它（llm.review_cfg）。
    - 整理过、之后没改过的句子（tidy_ok 和现在的文字一样）不再整理：上次只做了一半时，再点一次只补剩下的。
    - 大模型接口中途出错（网关 502、超时……）时，出错的那几句先拆小重试，还不行就跳过，其余的照常做完、照常提交；
      跳过了多少句、为什么，放在返回值的 "skipped" 里，并写进日志。一句都没做成时才报错。"""
    llm.check_configured(cfg)
    if tid in PROGRESS:
        raise ValueError("这份转写稿的 AI 核对已经在进行中")
    rcfg = llm.review_cfg(cfg)
    PROGRESS[tid] = {"step": "准备", "done": 0, "total": 0, "msg": "准备中…", "started": time.time(), "model": rcfg["llm_model"]}
    try:
        return _llm_review(cfg, rcfg, tid)
    finally:
        PROGRESS.pop(tid, None)


def _llm_review(cfg, rcfg, tid: str) -> dict:
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
    title = data.get("title", tid)
    names = {s: T.display_name(data, s) for s in data["speakers"]}
    work = copy.deepcopy(data["utterances"])
    pool = T.IdPool(work, data.get("next_id", 0))   # 和提交时同样的起点，拆出来的新句子编号一致
    last = {}

    def on_error(step):
        def f(lines, e):
            last[step] = str(e)
            activity.error(cfg, f"AI 核对 · {step}", f"{len(lines)} 句没做成，已跳过：{e}", target=title)
        return f

    def progress(step):
        def f(msg, done=0, total=0):
            PROGRESS.get(tid, {}).update(step=step, msg=msg, done=done, total=total)
        return f

    # 整理过、之后没改过的句子不再整理。一个标点都没有的不算（上次模型没给出能用的结果），这次再试
    already = lambda u: u.get("tidy_ok") == u["text"] and tidy.has_punct(u["text"])
    sent = {u["id"] for u in work if not already(u)}
    tidy_left, proof_left = [], []
    plans = tidy.run(rcfg, work, skip=already, failures=tidy_left, on_error=on_error("整理口语"),
                     progress=progress("整理口语"))                           # 先整理口语（去语气词、重复，加标点、断句）
    tidied = sent - {work[i]["id"] for i in tidy_left}                      # 这次整理成功的句子（不管有没有改动）
    old_ids = {u["id"] for u in work}
    work, _ = tidy.apply(work, plans, new_id=pool.take)
    try:   # 再按学习记录核对术语和缩写
        fixes = proofread.run(rcfg, work, name_of=lambda u: names.get(u["speaker"], u["speaker"]),
                              failures=proof_left, on_error=on_error("核对术语"), progress=progress("核对术语"))
    except llm.LLMError as e:
        if not (llm.transient(e) and plans):   # 整理已经有结果了：核对这一步整个失败，也先把整理的结果留下
            raise
        fixes, proof_left[:] = [], list(range(len(work)))
        last["核对术语"] = str(e)
    PROGRESS.get(tid, {}).update(step="保存", msg="保存结果…")
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        before = H.snapshot(data)
        utts, st = tidy.apply(data["utterances"], plans, new_id=lambda: T.take_id(data))
        n_fix = proofread.apply(utts, fixes)
        marked = 0
        for u in utts:   # 记下“整理过了”：下次 AI 核对跳过这些句子，除非你又改了它
            if (u["id"] in tidied or u["id"] not in old_ids) and u.get("tidy_ok") != u["text"] and tidy.has_punct(u["text"]):
                u["tidy_ok"] = u["text"]
                marked += 1
        if n_fix or st["changed"] or st["removed"]:
            data["utterances"] = utts
            _drop_empty_speakers(data)
            _commit(d, data, f"AI 核对（整理 {st['changed']} 句，多断出 {st['split']} 句，删掉 {st['removed']} 句；核对 {n_fix} 句）", before)
            learning.log_event(cfg, "llm_review", transcript=d.name, fixed=n_fix, **st)
        elif marked:   # 内容没变，只是记下“整理过了”：不进撤销记录、不让摘要过期
            data["utterances"] = utts
            T.write_atomic(d / "transcript.json", json.dumps(data, ensure_ascii=False, indent=2))
    skipped = None
    if tidy_left or proof_left:
        skipped = {"tidy": len(tidy_left), "proofread": len(proof_left),
                   "reason": "；".join(f"{k}：{v}" for k, v in last.items())[:600]}
    st["punct_only"] = sum(1 for p in plans if p.get("mode") == "punct")
    return {"data": get(cfg, tid), "fixes": fixes, "stats": st, "skipped": skipped, "model": rcfg["llm_model"],
            "already": len(old_ids) - len(sent),
            "examples": [{"before": p["before"], "after": " ".join(p["sentences"]) or "（整句删除）"} for p in plans][:40]}


def reidentify(cfg, tid: str) -> dict:
    """用现在校对好的句子重新提取声纹、重新识别说话人。文字、时间、断句、谁说了哪一句都不变；
    已经确认的名字不动，只刷新它们在声纹库里的声纹。整步可以撤销（声纹库里的行和声纹文件都会放回去）。"""
    try:
        from . import pipeline
    except ImportError:
        raise ValueError("缺少声纹相关的依赖，请先安装：pip install -e '.[local]'") from None
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        rev0, snapshot = data.get("rev", 0), copy.deepcopy(data)
    try:
        plan = pipeline.reidentify_current(d, snapshot, cfg, progress=lambda m: None)   # 很慢，在锁外做
    except FileNotFoundError as e:
        raise ValueError(str(e)) from None
    except ImportError:
        raise ValueError("缺少声纹相关的依赖，请先安装：pip install -e '.[local]'") from None
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)
        if data.get("rev", 0) != rev0:
            raise Stale("识别期间这份转写稿被改过了，结果已作废，请重试")
        before = H.snapshot(data)
        key = library.source_reference(d, cfg)
        db_before = _db_capture(cfg, [(key, s) for s in data["speakers"]])
        files_before = H.capture_files(d)
        try:
            data["speakers"], data["embedding_model"] = plan["speakers"], plan["model"]
            pipeline.apply_reidentification(d, plan, cfg)
            _commit(d, data, "重新识别声纹", before, db=db_before, files=files_before)
        except Exception:
            _db_apply(cfg, db_before)   # 中途出错：声纹库和声纹文件放回原样
            H.restore_files(d, files_before)
            raise
        learning.log_event(cfg, "reidentify", transcript=d.name, changes=plan["changes"])
    return {"data": get(cfg, tid), "changes": plan["changes"], "warnings": plan["warnings"]}


def _step(cfg, tid: str, src: str, dst: str, expected_seq=None) -> dict:
    """撤销（src=undo, dst=redo）或重做（src=redo, dst=undo）"""
    with _tlock(tid):
        d = resolve_dir(cfg, tid)
        top = H.peek(d, src)
        if expected_seq is not None and (top is None or top[0] != expected_seq):
            raise Stale("这一步已不在撤销栈顶，请打开原稿查看最新修改")
        if top is None:
            raise ValueError("没有可以撤销的操作" if src == "undo" else "没有可以重做的操作")
        seq, entry = top
        data = T.load(d)
        T.ensure_ids(data)
        current = H.snapshot(data)
        db = entry.get("db")
        db_now = _db_capture(cfg, [tuple(p) for p in db["pairs"]]) if db else None
        files = entry.get("files")
        files_now = H.capture_files(d) if files is not None else None
        seen = {u["id"] for u in data["utterances"] if u.get("proofread")}
        content_same = (entry["snapshot"].get("utterances") == data["utterances"]
                        and entry["snapshot"].get("speakers") == data["speakers"])
        data.update(copy.deepcopy(entry["snapshot"]))
        for u in data["utterances"]:   # “已校对”只是标记：撤销别的修改时不要把它丢掉
            if u.get("id") in seen:
                u["proofread"] = True
        if not content_same:   # 只是改了录音名的话，内容没变，已生成的摘要不该因此显示“过期”
            _bump(data)   # rev 只增不减：撤销之前生成的摘要会提示“可重新生成”，不会和别的版本混淆
        T.save(d, data)
        _db_apply(cfg, db)
        if files is not None:
            H.restore_files(d, files)
        learning.adjust_pairs(cfg, entry.get("learned") or [], -1 if src == "undo" else 1)
        H.move(d, src, seq, dst, {"label": entry["label"], "snapshot": current, "db": db_now,
                                  "learned": entry.get("learned"), "files": files_now})
        learning.log_event(cfg, src, transcript=d.name, label=entry["label"])
    return {"data": get(cfg, tid), "label": entry["label"]}


def undo(cfg, tid: str, expected_seq=None) -> dict:
    return _step(cfg, tid, "undo", "redo", expected_seq)


def redo(cfg, tid: str) -> dict:
    return _step(cfg, tid, "redo", "undo")


def delete_transcript(cfg, tid: str) -> dict:
    """永久删除一份转写稿：整个目录（文字、校对历史、摘要 / 教练、压缩音频）和声纹库里这份转写稿留下的声纹。
    不碰「语音备忘录」里的原录音，也不动学习记录（从你的修改里学到的规则、词条）。删了就找不回来。"""
    import shutil
    with _tlock(tid):
        d = resolve_dir(cfg, tid)
        root = Path(cfg["output_dir"]).resolve()
        real = d.resolve()
        if real.parent != root or real == root:   # 只删转写稿目录本身，不会因为符号链接之类删到别处
            raise ValueError("这个目录不在转写稿文件夹里，不删除")
        voiceprints = 0
        if Path(cfg["db_path"]).exists():   # 没有声纹库就不要凭空创建一个
            try:
                from .voiceprint import VoiceDB
                with VoiceDB(cfg["db_path"]) as db:
                    voiceprints = db.remove_source(library.source_reference(d, cfg))
            except ImportError:
                pass   # 没装 numpy：声纹库本来也用不了
        title = T.load(d).get("title") or tid
        shutil.rmtree(real)
        _LIST_CACHE.pop(str(real / "transcript.json"), None)
    return {"ok": True, "title": title, "voiceprints_removed": voiceprints}


def rename_title(cfg, tid: str, title: str) -> dict:
    """修改录音名称（只改显示名，不动 iCloud 里的原文件）"""
    if not isinstance(title, str):
        raise ValueError("名称必须是文字")
    title = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", title)).strip()
    if not title:
        raise ValueError("录音名称不能为空")
    if len(title) > 120:
        raise ValueError("录音名称太长（最多 120 字）")
    with _tlock(tid):
        d, data = _load_for_edit(cfg, tid)   # 先补好句子编号：快照和现在的内容才能比较，撤销时也不会把编号弄乱
        if data.get("title") != title:
            H.push(d, "修改录音名称", H.snapshot(data))
            data["title"] = title  # 不影响内容，所以不增加 rev，已生成的摘要不会被标为过期
            T.save(d, data)
    return {"data": get(cfg, tid)}
