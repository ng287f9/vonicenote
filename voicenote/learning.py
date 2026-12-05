"""从你的修改中学习。

你在界面里改说话人、改文字，都会被记下来，分三层保存在 learning_dir（默认 ~/VoiceNotes/learning）：

1. corrections.jsonl   每次修改一行，只追加不改写，是原始记录（改前、改后、哪段录音、谁说的）
2. glossary.json       从文字修改里提炼出来的“错 → 对”词条、常用术语、常出现的人名
3. 声纹库              改说话人时，该说话人的声纹同时写入声纹库（见 store.py）

学到的东西怎么用：
- 词条出现达到 auto_apply_min_count 次后，新转写稿会自动套用（词条可在界面里关闭或删除）
- 术语作为 initial_prompt 交给本地 Whisper，让它一开始就倾向写对
- 术语和人名写进摘要 / 教练的提示词，让大模型拼写一致
"""
import datetime
import difflib
import json
import re
import threading
import time
from pathlib import Path

from .transcript import CJK, file_lock, join_text, write_atomic

ROTATE_BYTES = 5 << 20   # corrections.jsonl 超过 5MB 就滚动：旧的改名为 corrections.<时间>.jsonl 存档（不删除）


def _guard(cfg):
    """学习记录的锁：线程锁 + 跨进程文件锁（命令行和网页同时运行时，“读—改—写”不会互相覆盖）"""
    return file_lock(Path(cfg["learning_dir"]) / ".lock")


def _tail_lines(path: Path, n: int) -> list:
    """从文件尾部读最后 n 行，不用把整个文件读进来"""
    if not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, 2)
        pos, block, data = f.tell(), 65536, b""
        while pos > 0 and data.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
    return data.decode("utf-8", "ignore").splitlines()[-n:]

# 一个“词”：英文单词（含 can't / node.js / e-mail）、单个汉字、或单个其他符号
_TOKEN = re.compile(r"[A-Za-z0-9]+(?:['’.\-][A-Za-z0-9]+)*|[\u4e00-\u9fff]|\S")
_WORDLIKE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")

# 常见英文功能词：把 “the → a” 这类依赖上下文的改动学成全局词条会出大问题
_STOPWORDS = set("""a an the and or but if so is are was were be been am to of in on at for with by as from
it its this that these those i me my you your he she we they them his her our their not no yes do did does
have has had will would can could should just then than there here what which who when where how very
""".split())

MAX_PAIR_CHARS = 40
MAX_TOKENS_WRONG = 6
MAX_TOKENS_RIGHT = 8


def _archive_name(path: Path) -> Path:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest, n = path.with_name(f"{path.stem}.{stamp}{path.suffix}"), 1
    while dest.exists():
        n += 1
        dest = path.with_name(f"{path.stem}.{stamp}-{n}{path.suffix}")
    return dest


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _dir(cfg) -> Path:
    d = Path(cfg["learning_dir"])
    d.mkdir(parents=True, exist_ok=True)
    return d


def _empty_glossary() -> dict:
    return {"rules": [], "terms": {}, "variants": {}, "rejected": [], "deleted": {}, "people": {},
            "stats": {"text_edit": 0, "speaker_rename": 0, "speaker_reassign": 0}}


def _load(cfg) -> dict:
    p = Path(cfg["learning_dir"]) / "glossary.json"
    g = _empty_glossary()
    raw = None
    # Windows 上文件可能被杀毒 / 索引 / 另一个进程的原子替换短暂占用：
    # 这种 OSError 只是「暂时读不到」，绝不能当成文件损坏，否则会把正常的词表移走、丢掉学到的内容。
    for delay in (0, 0.01, 0.02, 0.04, 0.08, 0.16, 0.25, None):
        try:
            raw = p.read_bytes()
            break
        except FileNotFoundError:
            return g                         # 还没建过词表
        except OSError:
            if delay is None:
                raise                        # 反复读不到：如实抛错，不静默清空
            time.sleep(delay)
    if raw is None:
        return g
    try:
        # 解码和解析都放在这里：字节读到了但内容坏了（含非法 UTF-8），才算文件损坏
        g.update(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError):
        # 只有内容真的坏了才另存一份；原始记录 corrections.jsonl 还在，可以从头重建
        bad = p.with_name(f"glossary.damaged-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        try:
            if not bad.exists():
                p.replace(bad)
        except OSError:
            pass
        from . import activity
        activity.error(cfg, "读取学习记录", f"glossary.json 已损坏，已另存为 {bad.name}，先从空词表开始（原始记录 corrections.jsonl 还在）")
    return g


def _save(cfg, g: dict) -> None:
    write_atomic(_dir(cfg) / "glossary.json", json.dumps(g, ensure_ascii=False, indent=2))


def log_event(cfg, kind: str, **fields) -> None:
    line = json.dumps({"ts": _now(), "type": kind, **fields}, ensure_ascii=False)
    with _guard(cfg):
        path = _dir(cfg) / "corrections.jsonl"
        if path.exists() and path.stat().st_size > ROTATE_BYTES:   # 滚动：旧的改名存档（带时间，永不覆盖、不删除）
            path.replace(_archive_name(path))
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---------------------------------------------------------------- 从改动里提炼词条
def _tokens(text: str) -> list:
    return _TOKEN.findall(text)


def _join(tokens: list) -> str:
    out = ""
    for t in tokens:
        out = join_text(out, t)
    return out


def mine_pairs(before: str, after: str) -> list:
    """比较改前改后，返回 [{"wrong","right","core_wrong","core_right"}]。

    只取“一小段换成另一小段”的改动，忽略纯增删和带标点的改动。
    如果被换掉的只有一个词（或一个汉字），会带上紧挨着的一个没改动的词作上下文
    （Cloud → Claude 学成 “Cloud Code → Claude Code”），避免把普通词全局替换。
    core_* 是不带上下文的核心部分，用来识别“又改回去”和提取术语。"""
    a, b = _tokens(before), _tokens(after)
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    pairs = []
    for k, (op, i1, i2, j1, j2) in enumerate(ops):
        if op != "replace":
            continue
        wa, wb = a[i1:i2], b[j1:j2]
        if len(wa) > MAX_TOKENS_WRONG or len(wb) > MAX_TOKENS_RIGHT:
            continue
        if not all(_WORDLIKE.match(t) for t in wa + wb):  # 含标点的改动不学
            continue
        core_wrong, core_right = _join(wa), _join(wb)
        if core_wrong == core_right:
            continue
        if len(wa) == 1 and not CJK.search(core_wrong) and core_wrong.lower() in _STOPWORDS:
            continue  # the → a 这类语法层面的改动依赖上下文，不学成词条
        pre, post = [], []
        if len(wa) == 1:
            nxt = ops[k + 1] if k + 1 < len(ops) else None
            prv = ops[k - 1] if k > 0 else None
            if nxt and nxt[0] == "equal" and _WORDLIKE.match(a[i2]):
                post = [a[i2]]
            elif prv and prv[0] == "equal" and _WORDLIKE.match(a[i1 - 1]):
                pre = [a[i1 - 1]]
        wrong, right = _join(pre + wa + post), _join(pre + wb + post)
        if len(wrong) > MAX_PAIR_CHARS or len(right) > MAX_PAIR_CHARS:
            continue
        pairs.append({"wrong": wrong, "right": right, "core_wrong": core_wrong, "core_right": core_right})
    return pairs


def mine_deleted(before: str, after: str) -> list:
    """用户删掉的词（“嗯”“那个”“就是”这类口头语）：只取最多 4 个词（6 个字符以内）的纯删除"""
    a, b = _tokens(before), _tokens(after)
    out = []
    for op, i1, i2, _, _ in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op != "delete" or i2 - i1 > 4:
            continue
        seg = a[i1:i2]
        if not all(_WORDLIKE.match(t) for t in seg):
            continue
        w = _join(seg)
        if 1 <= len(w) <= 6 and w not in out:
            out.append(w)
    return out


def _valid_wrong(w: str) -> bool:
    """哪些“错词”可以安全地全局替换"""
    if CJK.search(w):
        return len(w) >= 2
    return len(w) >= 2 and w.lower() not in _STOPWORDS


def _is_term(t: str) -> bool:
    return len(t) >= 2 and t.lower() not in _STOPWORDS


# 会议里中文夹着的英文缩写：DSG、DSW、TC、OKR……（至少两个大写字母，或 2–5 个全大写）
_ACRONYM = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{2,7}(?![A-Za-z0-9])")


def acronyms(text: str) -> list:
    out = []
    for w in _ACRONYM.findall(text):
        letters = [c for c in w if c.isalpha()]
        if letters and sum(c.isupper() for c in letters) >= 2 and sum(c.isupper() for c in letters) >= len(letters) - 1:
            if w not in out:
                out.append(w)
    return out


def undone_ai_pairs(fix: dict, current: str, new: str) -> list:
    """你这次修改，是不是把大模型的某处改动改回去了？返回被你改回去的那些改动 [{"core_wrong","core_right",…}]。

    fix 是 {"before": 大模型改之前的句子, "after": 改之后的句子}。大模型把 X 改成 Y，你又把 Y 改成 X，就算“否决”。
    整句改回大模型改动之前的样子，也算（此时返回它的全部改动）。"""
    ai = mine_pairs(fix.get("before", ""), fix.get("after", ""))
    if not ai:
        return []
    if new.strip() == fix.get("before", "").strip():
        return ai
    mine = {(p["core_wrong"], p["core_right"]) for p in mine_pairs(current, new)}
    return [a for a in ai if (a["core_right"], a["core_wrong"]) in mine]


def learn_text_edit(cfg, transcript_id: str, index: int, speaker: str, before: str, after: str,
                    skip_inverse_of=()) -> dict:
    """记录一次文字修改并更新词表。
    返回 {"pairs": 提炼出的词条 [{"wrong","right",…}], "acronyms": 新出现的英文缩写 [str], "deleted": 被你删掉的词 [str]}"""
    pairs = mine_pairs(before, after)
    if skip_inverse_of:   # 你只是把大模型改错的地方改了回去，不能反过来学成“大模型的输出是错写法”
        inv = {(a["core_right"], a["core_wrong"]) for a in skip_inverse_of}
        pairs = [p for p in pairs if (p["core_wrong"], p["core_right"]) not in inv]
    deleted = mine_deleted(before, after)
    new_acr = [a for a in acronyms(after) if a not in acronyms(before)]
    with _guard(cfg):
        log_event(cfg, "text_edit", transcript=transcript_id, index=index, speaker=speaker,
                  before=before, after=after, pairs=[[p["wrong"], p["right"]] for p in pairs], acronyms=new_acr, deleted=deleted)
        g = _load(cfg)
        g["stats"]["text_edit"] = g["stats"].get("text_edit", 0) + 1
        now = _now()
        counted = set()
        for pr in pairs:
            # 用户把某条词条的结果又改回去了：说明那条词条不可靠，关掉
            for r in g["rules"]:
                if (r.get("enabled", True) and r.get("core_wrong") == pr["core_right"]
                        and r.get("core_right") == pr["core_wrong"]):
                    r["enabled"] = False
                    r["reverted"] = True
            rule = next((r for r in g["rules"] if r["wrong"] == pr["wrong"] and r["right"] == pr["right"]), None)
            if rule is None:
                rule = {"wrong": pr["wrong"], "right": pr["right"], "core_wrong": pr["core_wrong"],
                        "core_right": pr["core_right"], "count": 0, "enabled": True, "first": now}
                g["rules"].append(rule)
            rule["count"] += 1
            rule["last"] = now
            core = pr["core_right"]
            if _is_term(core):
                g["terms"][core] = g["terms"].get(core, 0) + 1
                counted.add(core)
                # 记下它曾经被听成什么样（“迪斯G”“d s g”），大模型核对新转写时用来举一反三
                v = g["variants"].setdefault(core, [])
                if pr["core_wrong"] not in v:
                    v.insert(0, pr["core_wrong"])
                del v[8:]
        for a in new_acr:
            if a not in counted:
                g["terms"][a] = g["terms"].get(a, 0) + 1
        for w in deleted:
            g["deleted"][w] = g["deleted"].get(w, 0) + 1
        _save(cfg, g)
    return {"pairs": pairs, "acronyms": new_acr, "deleted": deleted}


def adjust_pairs(cfg, pairs, delta: int, acronyms=(), deleted=()) -> None:
    """撤销（delta=-1）或重做（+1）一次文字修改时，把它对词条、术语的影响减掉 / 加回来。
    pairs 也可以是 {"pairs": […], "acronyms": […]}（新格式）"""
    if isinstance(pairs, dict):
        pairs, acronyms, deleted = pairs.get("pairs", []), pairs.get("acronyms", []), pairs.get("deleted", [])
    if not pairs and not acronyms and not deleted:
        return
    with _guard(cfg):
        g = _load(cfg)
        g["stats"]["text_edit"] = max(0, g["stats"].get("text_edit", 0) + delta)
        now = _now()
        for pr in pairs:
            rule = next((r for r in g["rules"] if r["wrong"] == pr["wrong"] and r["right"] == pr["right"]), None)
            if delta > 0 and rule is None:
                rule = {"wrong": pr["wrong"], "right": pr["right"], "core_wrong": pr.get("core_wrong", pr["wrong"]),
                        "core_right": pr.get("core_right", pr["right"]), "count": 0, "enabled": True, "first": now}
                g["rules"].append(rule)
            if rule is not None:
                rule["count"] += delta
                if rule["count"] <= 0 and not rule.get("manual"):
                    g["rules"].remove(rule)
            core = pr.get("core_right", pr["right"])
            if core in g["terms"] or delta > 0:
                g["terms"][core] = g["terms"].get(core, 0) + delta
                if g["terms"][core] <= 0:
                    del g["terms"][core]
                    g["variants"].pop(core, None)
        for w in deleted:
            g["deleted"][w] = g["deleted"].get(w, 0) + delta
            if g["deleted"][w] <= 0:
                del g["deleted"][w]
        for a in acronyms:
            if a in g["terms"] or delta > 0:
                g["terms"][a] = g["terms"].get(a, 0) + delta
                if g["terms"][a] <= 0:
                    del g["terms"][a]
        _save(cfg, g)


def learn_speaker(cfg, kind: str, **fields) -> None:
    """kind: speaker_rename（整个说话人改名）| speaker_reassign（只改某一句）"""
    with _guard(cfg):
        log_event(cfg, kind, **fields)
        g = _load(cfg)
        g["stats"][kind] = g["stats"].get(kind, 0) + 1
        name = fields.get("to")
        if name:
            g["people"][name] = g["people"].get(name, 0) + 1
        _save(cfg, g)


# ---------------------------------------------------------------- 套用词条
def _active_rules(cfg, g: dict) -> list:
    need = int(cfg.get("auto_apply_min_count", 2))
    rules = [r for r in g["rules"]
             if r.get("enabled", True) and r["count"] >= need and _valid_wrong(r["wrong"])]
    return sorted(rules, key=lambda r: -len(r["wrong"]))


def _pattern(wrong: str):
    if CJK.search(wrong):
        return re.compile(re.escape(wrong))
    body = r"\s+".join(re.escape(w) for w in wrong.split())
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])")


def apply_rules(cfg, text: str, glossary: dict = None) -> tuple:
    """返回 (新文本, [(错, 对)…])。一遍扫描、互不重叠，不会出现 a→b 又 b→c 的连锁替换"""
    g = glossary if glossary is not None else _load(cfg)
    hits = []
    for r in _active_rules(cfg, g):
        for m in _pattern(r["wrong"]).finditer(text):
            hits.append((m.start(), m.end(), r["right"], r["wrong"]))
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    out, pos, applied = [], 0, []
    for s, e, right, wrong in hits:
        if s < pos:
            continue
        out.append(text[pos:s])
        out.append(right)
        applied.append((wrong, right))
        pos = e
    out.append(text[pos:])
    return "".join(out), applied


def apply_to_utterances(cfg, utts: list) -> list:
    """给新转写稿套用学到的词条。被改动的句子保留 asr（原始识别结果）和 auto_fixed（用了哪些词条）"""
    g = _load(cfg)
    if not _active_rules(cfg, g):
        return utts
    for u in utts:
        new, applied = apply_rules(cfg, u["text"], g)
        if applied:
            u["asr"] = u["text"]
            u["text"] = new
            u["auto_fixed"] = [list(p) for p in applied]
    return utts


# ---------------------------------------------------------------- 提供给转写和大模型的上下文
def top_terms(cfg, limit=40) -> list:
    g = _load(cfg)
    return [t for t, _ in sorted(g["terms"].items(), key=lambda kv: -kv[1])[:limit]]


def initial_prompt(cfg, max_chars=200) -> str:
    """给本地 Whisper 的 initial_prompt：列出常用术语和人名，让它倾向写对"""
    g = _load(cfg)
    words = [t for t, _ in sorted(g["terms"].items(), key=lambda kv: -kv[1])]
    words += [p for p, _ in sorted(g["people"].items(), key=lambda kv: -kv[1])]
    out, used = [], 0
    for w in dict.fromkeys(words):
        if used + len(w) + 2 > max_chars:
            break
        out.append(w)
        used += len(w) + 2
    return ", ".join(out)


def llm_context(cfg) -> dict:
    g = _load(cfg)
    return {"terms": top_terms(cfg, 40),
            "people": [p for p, _ in sorted(g["people"].items(), key=lambda kv: -kv[1])[:20]]}


def reject_fix(cfg, original: str, corrected: str, transcript_id: str = "") -> None:
    """用户把大模型改过的句子又改回了原样：记下来，以后核对时当作“不要这样改”的例子"""
    with _guard(cfg):
        log_event(cfg, "llm_fix_rejected", transcript=transcript_id, original=original, corrected=corrected)
        g = _load(cfg)
        g["rejected"] = ([{"original": original[:200], "corrected": corrected[:200]}] + g.get("rejected", []))[:30]
        _save(cfg, g)


def _recent_examples(cfg, limit=25) -> list:
    """最近的文字修改（改前 → 改后），只取真的改动了词的"""
    out = []
    for line in reversed(_tail_lines(Path(cfg["learning_dir"]) / "corrections.jsonl", 400)):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "text_edit" and (ev.get("pairs") or ev.get("acronyms")):
            out.append({"before": ev["before"][:160], "after": ev["after"][:160]})
            if len(out) >= limit:
                break
    return list(reversed(out))


def tidy_hints(cfg, limit=30) -> list:
    """你经常删掉的词（出现 2 次以上），整理口语时提示给大模型"""
    with _guard(cfg):
        g = _load(cfg)
    return [w for w, n in sorted(g.get("deleted", {}).items(), key=lambda kv: -kv[1]) if n >= 2][:limit]


def proofread_context(cfg, max_chars=6000) -> dict:
    """给大模型核对转写用的“学习记录”：术语（含曾被听成什么样）、已生效的词条、最近的修改例子、被否决的改法。
    都没有时返回空 dict。总长度受 max_chars 限制，优先保留出现次数多的术语和最近的例子。"""
    with _guard(cfg):
        g = _load(cfg)
        rules = [{"wrong": r["wrong"], "right": r["right"]} for r in _active_rules(cfg, g)][:60]
        terms = [{"term": t, "heard_as": g["variants"].get(t, [])[:5], "times": n}
                 for t, n in sorted(g["terms"].items(), key=lambda kv: -kv[1])[:80]]
        examples = _recent_examples(cfg)
        rejected = g.get("rejected", [])[:10]
        people = [p for p, _ in sorted(g["people"].items(), key=lambda kv: -kv[1])[:20]]
    ctx = {"terms": terms, "rules": rules, "examples": examples, "rejected": rejected, "people": people}
    while len(json.dumps(ctx, ensure_ascii=False)) > max_chars and (ctx["examples"] or ctx["terms"]):
        if len(ctx["examples"]) > 8:
            ctx["examples"].pop(0)
        elif len(ctx["terms"]) > 20:
            ctx["terms"].pop()
        elif ctx["examples"]:
            ctx["examples"].pop(0)
        else:
            ctx["terms"].pop()
    return ctx if (ctx["terms"] or ctx["rules"] or ctx["examples"]) else {}


# ---------------------------------------------------------------- 给界面看的
def snapshot(cfg) -> dict:
    with _guard(cfg):
        g = _load(cfg)
        active = {(r["wrong"], r["right"]) for r in _active_rules(cfg, g)}
        rules = sorted(g["rules"], key=lambda r: (-r["count"], r["wrong"]))
        recent = []
        for line in _tail_lines(Path(cfg["learning_dir"]) / "corrections.jsonl", 30):
            try:
                recent.append(json.loads(line))
            except ValueError:
                pass
    return {
        "rules": [{**r, "active": (r["wrong"], r["right"]) in active} for r in rules],
        "terms": [[t, n, g["variants"].get(t, [])] for t, n in sorted(g["terms"].items(), key=lambda kv: -kv[1])[:60]],
        "people": sorted(g["people"].items(), key=lambda kv: -kv[1])[:50],
        "deleted": [[w, n] for w, n in sorted(g.get("deleted", {}).items(), key=lambda kv: -kv[1])[:30]],
        "stats": g["stats"],
        "min_count": int(cfg.get("auto_apply_min_count", 2)),
        "recent": list(reversed(recent)),
    }


def rule_action(cfg, action: str, wrong: str, right: str, enabled: bool = None) -> None:
    """action: toggle | delete | add（手动添加的词条立即生效）| term（添加术语，wrong 可选：它曾被听成的样子）| term_delete"""
    with _guard(cfg):
        g = _load(cfg)
        if action in ("term", "term_delete"):
            term = right.strip()
            if not term or len(term) > 40:
                raise ValueError("请填写术语（40 个字以内），比如 DSG")
            if action == "term_delete":
                g["terms"].pop(term, None)
                g["variants"].pop(term, None)
            else:
                g["terms"][term] = max(g["terms"].get(term, 0), int(cfg.get("auto_apply_min_count", 2)))
                heard = wrong.strip()
                if heard and heard != term:
                    v = g["variants"].setdefault(term, [])
                    if heard not in v:
                        v.insert(0, heard)
                    del v[8:]
            _save(cfg, g)
            return
        rule = next((r for r in g["rules"] if r["wrong"] == wrong and r["right"] == right), None)
        if action == "add":
            if not wrong.strip() or not right.strip() or wrong == right:
                raise ValueError("请填写不同的“错误写法”和“正确写法”")
            if not _valid_wrong(wrong.strip()):
                raise ValueError("这个“错误写法”太常见或太短，全局替换会误伤，不能添加")
            if rule is None:
                rule = {"wrong": wrong.strip(), "right": right.strip(), "count": 0, "first": _now()}
                g["rules"].append(rule)
            rule["count"] = max(rule["count"], int(cfg.get("auto_apply_min_count", 2)))
            rule["enabled"] = True
            rule["manual"] = True
            g["terms"].setdefault(right.strip(), 1)
        elif rule is None:
            raise ValueError("词条不存在")
        elif action == "toggle":
            rule["enabled"] = bool(enabled)
            rule.pop("reverted", None)
        elif action == "delete":
            g["rules"].remove(rule)
        else:
            raise ValueError(f"未知操作：{action}")
        _save(cfg, g)
