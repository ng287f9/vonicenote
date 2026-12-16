"""转写结果的数据结构、保存与渲染"""
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

CJK = re.compile(r"[\u3000-\u9fff\uff00-\uffef]")


def sanitize_name(name: str) -> str:
    """姓名只保留安全字符（字母数字/下划线/中文/空格/点/横线），其余换下划线，防路径注入。
    声纹库、转写稿、导出目录统一使用这一个规范化结果。"""
    name = re.sub(r"[^\w\u4e00-\u9fff\-. ]+", "_", str(name)).lstrip(". ").strip()  # 不能以点开头：避免 ".." 之类
    return name[:60].strip() or "unknown"


class FileLock:
    """跨进程的文件锁（命令行和网页同时运行时，避免“读—改—写”互相覆盖）。
    同一个线程里可以重复进入；不支持 fcntl 的系统（Windows）退化为只有进程内的锁。"""

    def __init__(self, path):
        self.path = Path(path)
        self._depth = 0
        self._tl = threading.RLock()
        self._fh = None

    def __enter__(self):
        self._tl.acquire()
        if self._depth == 0:
            try:
                import fcntl
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._fh = open(self.path, "a+")
                fcntl.flock(self._fh, fcntl.LOCK_EX)
            except ImportError:
                self._fh = None
        self._depth += 1
        return self

    def __exit__(self, *exc):
        self._depth -= 1
        if self._depth == 0 and self._fh is not None:
            try:
                import fcntl
                fcntl.flock(self._fh, fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None
        self._tl.release()


_FILE_LOCKS = {}
_FILE_LOCKS_GUARD = threading.Lock()


def file_lock(path) -> FileLock:
    key = str(Path(path).resolve())
    if os.name == "nt":
        # 并发创建父目录时，Windows 可能解析出带或不带扩展前缀的同一路径。
        if key[:8].lower() == "\\\\?\\unc\\":
            key = "\\\\" + key[8:]
        elif key.startswith("\\\\?\\") and key[5:7] == ":\\":
            key = key[4:]
        key = os.path.normcase(key)
    with _FILE_LOCKS_GUARD:
        return _FILE_LOCKS.setdefault(key, FileLock(path))


def replace_atomic(source, target) -> None:
    """Windows 的短暂共享冲突可以重试，其他错误原样抛出。

    高频并发写时（比如学习记录被多个操作同时保存），杀毒/索引软件偶尔会把文件锁住
    超过几百毫秒；退避到累计约 2 秒，避免把一个正常的替换误判成永久失败、丢掉这次写入。"""
    delays = (0.01, 0.02, 0.04, 0.08, 0.16, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25)
    for i, delay in enumerate(delays):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            if i == len(delays) - 1 or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def write_atomic(path, text: str) -> None:
    """先写到同目录下**唯一**的临时文件，再替换目标。

    用唯一的临时文件名（而不是固定的 xxx.tmp）：两个写入者同时保存时，固定名字会让它们互相覆盖、
    甚至把对方刚要替换的临时文件换走（并发保存丢数据）。先写临时文件则保证不出现写到一半的坏文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        replace_atomic(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def join_text(a: str, b: str) -> str:
    a, b = a.rstrip(), b.lstrip()
    if not a:
        return b
    if not b:
        return a
    if CJK.match(a[-1]) or CJK.match(b[0]):
        return a + b
    return a + " " + b


_GERMAN_WORDS = set("""der die das den dem des ein eine einen einem einer und oder aber nicht ist sind war waren ich du er sie es wir ihr
mit von zu auf für auch wie wenn dass doch noch nur schon bitte danke ja nein kein keine mehr sehr hier dann wird werden habe haben
hat kann können muss müssen also eigentlich vielleicht genau gut guten morgen heute morgen""".split())
_LATIN_WORD = re.compile(r"[A-Za-zÄÖÜäöüß]+(?:['’][A-Za-z]+)?")
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")


def detect_languages(utts: list) -> dict:
    """按文字粗略判断语言构成，如 {"zh": 0.6, "en": 0.35, "de": 0.05}（中英德混说时用来提示大模型）。
    汉字按字、拉丁文按词计数；一句里德语功能词占比高，就把这句的拉丁词算作德语。"""
    zh = en = de = 0.0
    for u in utts:
        text = u.get("text", "")
        zh += len(_CJK_CHAR.findall(text)) / 1.6
        words = _LATIN_WORD.findall(text)
        if not words:
            continue
        hits = sum(1 for w in words if w.lower() in _GERMAN_WORDS or re.search(r"[äöüß]", w.lower()))
        if hits >= 2 or (hits >= 1 and hits / len(words) >= 0.25):
            de += len(words)
        else:
            en += len(words)
    total = zh + en + de
    if not total:
        return {}
    return {k: round(v / total, 3) for k, v in (("zh", zh), ("en", en), ("de", de)) if v / total >= 0.02}


def normalize_speakers(utts: list) -> list:
    """把服务商的 A/B、0/1、SPEAKER_00 等统一为 S1、S2…（按出现顺序）"""
    mapping = {}
    out = []
    for u in utts:
        raw = str(u["speaker"])
        if raw not in mapping:
            mapping[raw] = f"S{len(mapping) + 1}"
        out.append({**u, "speaker": mapping[raw]})
    return out


def merge_adjacent(utts: list, max_gap: float = 1.0) -> list:
    out = []
    for u in utts:
        if not u["text"].strip():
            continue
        if out and out[-1]["speaker"] == u["speaker"] and u["start"] - out[-1]["end"] <= max_gap:
            out[-1]["end"] = u["end"]
            out[-1]["text"] = join_text(out[-1]["text"], u["text"])
        else:
            out.append(dict(u))
    return out


# ---------------------------------------------------------------- 断句修正
_SENT_END = re.compile(r"[。！？!?…\.]['\")”’）)]*\s*$")
FRAG_MAX_UNITS = 6        # 碎片：不超过 6 个汉字，或 3 个英文词
FRAG_MAX_GAP = 3.0        # 碎片和相邻句同一个人说、间隔不超过 3 秒才并
ISLAND_MAX_UNITS = 4      # “孤岛”：夹在同一个人两段话中间、很短的另一个人的几个词
ISLAND_MAX_SECONDS = 1.2
ISLAND_MAX_GAP = 1.5
# 真正的应答（“对”“嗯”“yeah”），哪怕夹在别人话里也是另一个人说的，不能当成碎片并进去
_BACKCHANNELS = {"对", "嗯", "嗯嗯", "好", "好的", "是", "是的", "行", "哦", "啊", "哈", "没错", "对对", "对的", "可以", "yes", "yeah", "yep",
                 "ok", "okay", "right", "sure", "mhm", "hmm", "uh-huh", "ja", "jawohl", "genau", "gut"}


def _is_backchannel(text: str) -> bool:
    return re.sub(r"[\W_]+", "", text.lower()) in {re.sub(r"[\W_]+", "", w) for w in _BACKCHANNELS}


def text_units(text: str) -> int:
    """说话量的粗略单位：一个汉字算 1，一个英文词算 2"""
    return len(re.findall(r"[\u4e00-\u9fff]", text)) + 2 * len(_LATIN_WORD.findall(text))


def merge_fragments(utts: list) -> list:
    """修正断句：少数几个词被单独断成一句的情况。

    1. 孤岛：A 说到一半，中间被判成 B 的一两个词，后面又是 A（且 A 前一句没说完）→ 三段并成 A 的一句
    2. 碎片：同一个人说的几个词，被停顿断开 → 并进前一句（前一句没说完时），
       或并进后一句（碎片本身没说完时）
    句末有标点的短句（“好的。”“Yes.”）是真正的短句，不动。"""
    out = [dict(u) for u in utts]
    i = 1
    while i < len(out) - 1:
        a, b, c = out[i - 1], out[i], out[i + 1]
        if (a["speaker"] == c["speaker"] != b["speaker"] and text_units(b["text"]) <= ISLAND_MAX_UNITS
                and not _is_backchannel(b["text"])
                and b["end"] - b["start"] <= ISLAND_MAX_SECONDS and not _SENT_END.search(a["text"])
                and b["start"] - a["end"] <= ISLAND_MAX_GAP and c["start"] - b["end"] <= ISLAND_MAX_GAP):
            a["end"] = c["end"]
            a["text"] = join_text(join_text(a["text"], b["text"]), c["text"])
            del out[i:i + 2]
        else:
            i += 1
    i = 0
    while i < len(out):
        u = out[i]
        prev = out[i - 1] if i > 0 else None
        nxt = out[i + 1] if i + 1 < len(out) else None
        if text_units(u["text"]) <= FRAG_MAX_UNITS:
            if (prev and prev["speaker"] == u["speaker"] and u["start"] - prev["end"] <= FRAG_MAX_GAP
                    and not _SENT_END.search(prev["text"])):
                prev["end"] = u["end"]
                prev["text"] = join_text(prev["text"], u["text"])
                del out[i]
                continue
            if (nxt and nxt["speaker"] == u["speaker"] and nxt["start"] - u["end"] <= FRAG_MAX_GAP
                    and not _SENT_END.search(u["text"])):
                nxt["start"] = u["start"]
                nxt["text"] = join_text(u["text"], nxt["text"])
                del out[i]
                continue
        i += 1
    return out


# ---------------------------------------------------------------- 句子编号
def _used_ids(utts: list) -> set:
    used = set()
    for u in utts:
        if isinstance(u.get("id"), int):
            used.add(u["id"])
        used.update(a for a in u.get("aliases", ()) if isinstance(a, int))
    return used


class IdPool:
    """发句子编号：只增不减，编号用过就不再给别的句子（删掉、合并掉的也算用过）"""

    def __init__(self, utts: list, next_id: int = 0):
        used = _used_ids(utts)
        self.next = max([next_id or 0] + [x + 1 for x in used])

    def take(self) -> int:
        n = self.next
        self.next += 1
        return n


def take_id(data: dict) -> int:
    """从转写稿里取一个新的句子编号（记在 data["next_id"]，保存后永远不会再给出同一个）"""
    pool = IdPool(data["utterances"], data.get("next_id", 0))
    n = pool.take()
    data["next_id"] = pool.next
    return n


def ensure_ids(data: dict) -> bool:
    """给每句话一个不会变的编号 id。合并 / 拆分之后句子的位置会变，摘要里的引用靠 id 找回原话。

    老转写稿没有 id 时，第一次用当时的位置编号（和老摘要里的引用一致）；之后新句子的编号一律从
    data["next_id"] 往后取，不会复用已删除、已合并掉的句子的编号。返回是否有改动。"""
    utts = data["utterances"]
    changed = False
    if "next_id" not in data:
        legacy = not any(isinstance(u.get("id"), int) for u in utts)
        for i, u in enumerate(utts):
            if not isinstance(u.get("id"), int):
                u["id"] = i if legacy else None
        data["next_id"] = max([len(utts)] + [x + 1 for x in _used_ids([u for u in utts if u.get("id") is not None])])
        changed = True
        for u in utts:
            if u.get("id") is None:
                u["id"] = take_id(data)
        return True
    for u in utts:
        if not isinstance(u.get("id"), int):
            u["id"] = take_id(data)
            changed = True
    return changed


def utt_index_by_id(data: dict, uid):
    """按 id 找第几句（合并掉的句子 id 记在 aliases 里，也能找到）。找不到返回 None"""
    for i, u in enumerate(data["utterances"]):
        if u.get("id") == uid or uid in u.get("aliases", ()):
            return i
    return None


def display_name(data: dict, spk: str) -> str:
    meta = data.get("speakers", {}).get(spk, {})
    return meta.get("name") or f"说话人 {spk[1:]}"


def name_key(name: str) -> str:
    """判断两个名字是不是同一个人：全角半角、大小写、空格都不算区别"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(name or ""))).casefold()


def merge_speakers(data: dict, old: str, keep: str) -> None:
    """把说话人 old 的全部发言并给 keep，并删掉 old（并掉之后无法再分开）"""
    for u in data["utterances"]:
        if u["speaker"] == old:
            u["speaker"] = keep
    if data["speakers"][old].get("confirmed"):
        data["speakers"][keep]["confirmed"] = True
    del data["speakers"][old]


def find_same_name(data: dict, spk: str, name: str):
    """本稿里除 spk 之外，是否还有叫这个名字的说话人（编号最小的那位）"""
    key = name_key(name)
    if not key:
        return None
    return next((s for s in sorted(data["speakers"], key=speaker_order)
                 if s != spk and name_key(display_name(data, s)) == key), None)


def merge_same_name_speakers(data: dict) -> dict:
    """同名的说话人其实是一个人：并成编号最小的那位。返回 {被并掉的: 留下的}，没有则为空。

    只处理“全都已经人工确认”的同名组（旧版本或命令行留下的重复）。
    只要组里有一位只是自动识别的，就不动，免得把标错的人悄悄吞掉——是否合并要由人来决定。"""
    groups = {}
    for spk in sorted(data["speakers"], key=speaker_order):
        key = name_key(data["speakers"][spk].get("name"))
        if key:
            groups.setdefault(key, []).append(spk)
    moved = {}
    for members in groups.values():
        if len(members) > 1 and all(data["speakers"][m].get("confirmed") for m in members):
            for old in members[1:]:
                moved[old] = members[0]
    for old, keep in moved.items():
        merge_speakers(data, old, keep)
    return moved


def speakers_named(data: dict, name: str) -> list:
    return [s for s in data["speakers"] if name_key(display_name(data, s)) == name_key(name)]


def my_speech(data: dict, name: str, with_context=True) -> list:
    spks = set(speakers_named(data, name))
    out = []
    for i, u in enumerate(data["utterances"]):
        if u["speaker"] not in spks:
            continue
        item = {"time": fmt_ts(u["start"]), "start": u["start"], "end": u["end"], "text": u["text"]}
        if with_context and i > 0 and data["utterances"][i - 1]["speaker"] not in spks:
            prev = data["utterances"][i - 1]
            item["context"] = f"{display_name(data, prev['speaker'])}: {prev['text']}"
        out.append(item)
    return out


def load(out_dir) -> dict:
    return json.loads((Path(out_dir) / "transcript.json").read_text(encoding="utf-8"))


def save(out_dir, data: dict) -> None:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(out_dir / "transcript.json", json.dumps(data, ensure_ascii=False, indent=2))
    write_atomic(out_dir / "transcript.md", render_md(data))
    write_atomic(out_dir / "transcript.txt", render_txt(data))


def speaker_order(spk: str) -> int:
    digits = re.sub(r"\D", "", spk)
    return int(digits) if digits else 0


def speaker_status(data: dict, spk: str) -> str:
    m = data["speakers"].get(spk, {})
    if m.get("confirmed"):
        return "已确认"
    if m.get("auto") and m.get("name"):
        return f"自动识别，相似度 {m.get('score', 0):.2f}"
    if m.get("suggestion"):
        return f"未识别（可能是 {m['suggestion']}，{m.get('suggestion_score', 0):.2f}）"
    return "未识别"


def render_md(data: dict) -> str:
    lines = [f"# {data.get('title', Path(data['source']).stem)}", ""]
    lines.append(f"- 来源：`{data['source']}`")
    lines.append(f"- 时长：{fmt_ts(data.get('duration', 0))}　引擎：{data.get('backend')}　语言：{data.get('language') or '-'}")
    lines.append("")
    lines.append("## 说话人")
    for spk in sorted(data["speakers"], key=speaker_order):
        lines.append(f"- **{spk}** → {display_name(data, spk)}（{speaker_status(data, spk)}）")
    lines += ["", "## 文本", ""]
    for u in data["utterances"]:
        lines.append(f"**[{fmt_ts(u['start'])}] {display_name(data, u['speaker'])}：** {u['text']}")
        lines.append("")
    return "\n".join(lines)


def export_md(data: dict, timestamps: bool = True) -> str:
    """给人看、可以分享的 Markdown：标题、日期 / 参与者 / 时长，然后一句一行（说话人、时间、文字）。
    和 transcript.md 不同：不含本机文件路径、转写引擎这些内部信息；说话人用你改过的名字。"""
    names = [display_name(data, s) for s in sorted(data["speakers"], key=speaker_order)]
    when = str(data.get("recorded") or data.get("created") or "").replace("T", " ")[:16]
    meta = [m for m in (when, "参与者：" + "、".join(names) if names else "", "时长：" + fmt_ts(data.get("duration", 0))) if m]
    lines = [f"# {data.get('title') or Path(data.get('source', '录音')).stem}", ""]
    if meta:
        lines += ["> " + " · ".join(meta), ""]
    for u in data["utterances"]:
        stamp = f"[{fmt_ts(u['start'])}] " if timestamps else ""
        lines += [f"**{stamp}{display_name(data, u['speaker'])}：** {u['text']}", ""]
    return "\n".join(lines).rstrip() + "\n"


def render_txt(data: dict) -> str:
    return "\n".join(f"[{fmt_ts(u['start'])}] {display_name(data, u['speaker'])}: {u['text']}"
                     for u in data["utterances"]) + "\n"