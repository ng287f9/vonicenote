"""把另一台电脑上的 VoiceNote 数据搬过来（典型场景：macOS → Windows）。

为什么不能直接拷：录音的编号是**录音文件绝对路径**的 sha1 前 8 位（library.rec_id_for），
转写目录名带着这个编号，声纹库的 `source` 列、撤销记录里的声纹引用，记的都是**转写目录的绝对路径**。
换一台机器、路径变了，编号和路径就都对不上：程序会把已经转写过的录音当成新的，声纹库也和稿子脱钩，
撤销一次改名还会把声纹写到一个不存在的路径下。

所以这里做这些事（都在副本上做，来源数据一个字节都不改）：
  1. 上传过的音频先拷过来——这样才知道“原录音在不在新位置”，决定要不要重算编号；
  2. 每份转写稿：原录音在新位置就按新路径重算 rec_id、改目录名、改写 source / rec_id；
     没搬过来就沿用旧编号（靠播放副本回听）；
  3. 撤销记录（history/*.json，含 backups 里的）里的声纹引用：按目录名换成新机器上的路径；
  4. 声纹库：来源库**合并**进本机的库（本机已有的人和声纹保留），`source` 按目录名换成新路径；
     来源库的 -wal 一起带上，不会漏掉还没写回主文件的数据；
  5. 学习记录 corrections.jsonl 里的 transcript 字段、library.json（“哪些录音见过”）的键。

可以重复运行：已经导入的不会重复；之后补拷了原录音再运行一次（带 --audio-map），已导入的转写稿会
**原地升级**（目录改名、source / rec_id 跟着换），不会再生成第二份，你在本机做过的修改也不会丢。
"""
import filecmp
import json
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .library import find_transcript_dir, rec_id_for, source_reference

_RID_SUFFIX = re.compile(r"^(?P<head>.*)_(?P<rid>[0-9a-f]{6,8})$")


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, obj, indent=2) -> None:
    from .transcript import write_atomic
    write_atomic(path, json.dumps(obj, ensure_ascii=False, indent=indent))


def _leaf(path: str) -> str:
    """路径最后一级的名字。Mac 的 / 和 Windows 的 \\ 都认：目录名在两台机器上是同一个，父路径不同"""
    return re.split(r"[\\/]", str(path).rstrip("\\/"))[-1]


def _same_path(a, b) -> bool:
    a, b = Path(a), Path(b)
    try:
        return a.samefile(b)
    except OSError:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _translate(path: str, maps) -> str:
    """按「旧路径前缀=新路径前缀」换掉录音原文件的路径"""
    text = str(path or "")
    normalized = text.replace("\\", "/")
    for old, new in maps:
        norm_old = old.replace("\\", "/").rstrip("/")
        if normalized == norm_old:
            return str(Path(new).expanduser().resolve())
        if normalized.startswith(norm_old + "/"):
            tail = normalized[len(norm_old) + 1:]
            return str((Path(new).expanduser() / tail).resolve())
    return text


def _with_rid(name: str, old_rid: str, new_rid: str) -> str:
    """把目录名末尾的录音编号换成 new_rid；末尾不是编号的（自己改过名的）原样不动"""
    if not new_rid or new_rid == old_rid:
        return name
    if old_rid and name.endswith("_" + old_rid):
        return name[: -len(old_rid)] + new_rid
    m = _RID_SUFFIX.match(name)
    return f"{m['head']}_{new_rid}" if m else name


def _source_root(source: Path) -> tuple:
    """返回 (数据根, 转写稿根)。也接受直接指向 transcripts 的情形"""
    if (source / "transcripts").is_dir():
        return source, source / "transcripts"
    return source.parent, source


# ---------------------------------------------------------------- 撤销记录里的声纹引用
def _remap_history(tdir: Path, path_map: dict) -> int:
    """撤销 / 重做记录里存着“改这一步时声纹库里相关的行”，其中的 source 是转写目录的绝对路径。
    不改的话，在新机器上撤销一次改名，会把声纹写到一个不存在的路径下，新路径上的声纹却不会被还原。
    返回改写了几个文件"""
    n = 0
    for hdir in [tdir / "history", *tdir.glob("backups/*/history")]:
        if not hdir.is_dir():
            continue
        for f in hdir.glob("*.json"):
            if f.name == "index.json":
                continue
            entry = _load_json(f)
            db = entry.get("db") if isinstance(entry, dict) else None
            if not isinstance(db, dict):
                continue
            changed = False

            def fix(holder, key):
                nonlocal changed
                value = holder[key]
                if isinstance(value, str):
                    new = path_map.get(_leaf(value))
                    if new and new != value:
                        holder[key] = new
                        changed = True

            for pair in db.get("pairs") or []:
                if isinstance(pair, list) and pair:
                    fix(pair, 0)
            for row in db.get("rows") or []:
                if isinstance(row, dict) and "source" in row:
                    fix(row, "source")
            if changed:
                _write_json(f, entry, indent=None)
                n += 1
    return n


# ---------------------------------------------------------------- 声纹库
def _snapshot_sqlite(db: Path, into: Path) -> Path:
    """把数据库连同 -wal / -shm 复制到临时目录再打开：不碰原库，也不会漏掉还没写回主文件的已提交数据"""
    for suffix in ("", "-wal", "-shm"):
        f = db.with_name(db.name + suffix)
        if f.exists():
            shutil.copy2(f, into / f.name)
    return into / db.name


def _backup_to(src: sqlite3.Connection, dst_path: Path) -> None:
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
    finally:
        dst.close()


def _remap_db_sources(con: sqlite3.Connection, path_map: dict) -> int:
    """库里已有的 source 按目录名换成新路径。返回改了几组"""
    n = 0
    for (src,) in con.execute("SELECT DISTINCT source FROM embeddings").fetchall():
        new = path_map.get(_leaf(src))
        if new and new != src:
            con.execute("UPDATE embeddings SET source=? WHERE source=?", (new, src))
            n += 1
    return n


def _migrate_voiceprints(db_src: Path, db_dst: Path, path_map: dict, report: dict) -> None:
    """来源声纹库合并进本机的库。本机没有库就以来源库为底；已经有就保留本机的，只补来源里本机没有的。"""
    db_dst.parent.mkdir(parents=True, exist_ok=True)
    existed = db_dst.exists()
    if not db_src.is_file():
        report["warnings"].append("没有声纹库 voiceprints.sqlite，声纹识别会从零开始")
        if existed:       # 补传原录音的原地升级也会改变目录路径：本机库里的 source 要跟着换
            con = sqlite3.connect(str(db_dst))
            try:
                report["voiceprint_sources"] += _remap_db_sources(con, path_map)
                con.commit()
            finally:
                con.close()
        return
    with tempfile.TemporaryDirectory() as td:
        snap = _snapshot_sqlite(db_src, Path(td))
        src = sqlite3.connect(str(snap))
        try:
            if not existed:
                _backup_to(src, db_dst)
                con = sqlite3.connect(str(db_dst))
                try:
                    _remember_voiceprints(con, con.execute("SELECT DISTINCT source, speaker FROM embeddings").fetchall())
                    report["voiceprint_sources"] += _remap_db_sources(con, path_map)
                    report["voiceprint_rows"] += con.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
                    con.commit()
                finally:
                    con.close()
                return
            backup = db_dst.with_name(db_dst.name + ".before-migrate")
            if not backup.exists():
                cur = sqlite3.connect(str(db_dst))
                try:
                    _backup_to(cur, backup)
                finally:
                    cur.close()
            report["warnings"].append(f"本机已有声纹库：保留本机的人和声纹，把来源库里本机没有的合并进来（合并前的库留底为 {backup.name}）")
            _merge_voiceprints(src, db_dst, path_map, report)
        finally:
            src.close()


def _remember_voiceprints(con: sqlite3.Connection, groups=()) -> set:
    """重复导入时保留本机对声纹的删除和撤销。"""
    con.execute("CREATE TABLE IF NOT EXISTS imported_voiceprint_groups(source TEXT, speaker TEXT, PRIMARY KEY(source, speaker))")
    known = set(con.execute("SELECT source, speaker FROM imported_voiceprint_groups"))
    con.executemany("INSERT OR IGNORE INTO imported_voiceprint_groups VALUES (?,?)", groups)
    return known


def _merge_voiceprints(src: sqlite3.Connection, db_dst: Path, path_map: dict, report: dict) -> None:
    con = sqlite3.connect(str(db_dst))
    try:
        con.execute("PRAGMA foreign_keys=ON")
        report["voiceprint_sources"] += _remap_db_sources(con, path_map)
        have = {(s, k) for s, k in con.execute("SELECT source, speaker FROM embeddings")}
        person_ids = {name: pid for pid, name in con.execute("SELECT id, name FROM people")}
        rows = src.execute(
            "SELECT p.name, p.created, e.model, e.source, e.speaker, e.dim, e.vec, e.created "
            "FROM embeddings e JOIN people p ON p.id = e.person_id ORDER BY e.id").fetchall()
        imported = _remember_voiceprints(con, {(row[3], row[4]) for row in rows})
        for name, p_created, model, source, speaker, dim, vec, created in rows:
            new_source = path_map.get(_leaf(source), source)
            if (new_source, speaker) in have or (source, speaker) in imported:
                continue
            if name not in person_ids:
                person_ids[name] = con.execute("INSERT INTO people(name, created) VALUES(?,?)",
                                               (name, p_created)).lastrowid
            con.execute("INSERT INTO embeddings(person_id, model, source, speaker, dim, vec, created) "
                        "VALUES(?,?,?,?,?,?,?)", (person_ids[name], model, new_source, speaker, dim, vec, created))
            report["voiceprint_rows"] += 1
        for k, v in src.execute("SELECT key, value FROM meta").fetchall():     # 阈值之类：本机没有才补
            con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?,?)", (k, v))
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------- 其它数据
def _migrate_seen(src_root: Path, rid_map: dict) -> None:
    """“哪些录音已经见过”的键是录音编号，跟着换"""
    seen_src = src_root / "library.json"
    if not seen_src.is_file():
        return
    seen = (_load_json(seen_src) or {}).get("seen") or {}
    from . import config as C
    dst = C.CONFIG_PATH.parent / "library.json"
    merged = {}
    if dst.is_file():
        merged = (_load_json(dst) or {}).get("seen") or {}
    for rid, when in seen.items():
        merged.setdefault(rid_map.get(rid, rid), when)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _write_json(dst, {"seen": merged})


def _rewrite_learning_rows(source: Path, target: Path, names: dict) -> None:
    lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = False
    for i, line in enumerate(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        old_name = row.get("transcript") if isinstance(row, dict) else None
        if isinstance(old_name, str) and (new_name := names.get(old_name)) and new_name != old_name:
            row["transcript"] = new_name
            lines[i] = json.dumps(row, ensure_ascii=False) + "\n"
            changed = True
    if changed or source != target:
        from .transcript import write_atomic
        write_atomic(target, "".join(lines))


def _migrate_learning(src: Path, dst: Path, name_map: dict, local_renames: dict, report: dict, say) -> None:
    """学习记录：词条、纠正记录、词表。corrections.jsonl 里的 transcript 是目录名，跟着改。"""
    if local_renames:
        for target in dst.glob("corrections*.jsonl"):
            _rewrite_learning_rows(target, target, local_renames)
    if not src.is_dir():
        report["warnings"].append("没有学习记录目录，之前学到的词条不会带过来")
        return
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.iterdir()):
        if not p.is_file() or p.name == ".lock" or p.suffix == ".lock":
            continue                      # 锁文件是那台机器上运行时留下的，搬过来没意义
        target = dst / p.name
        if target.exists():
            report["warnings"].append(f"学习记录里已有 {p.name}，保留本机的，跳过")
            continue
        if p.suffix == ".jsonl":
            _rewrite_learning_rows(p, target, name_map)
        else:
            shutil.copy2(p, target)
        report["learning"] += 1
        say(f"  ✔ 学习记录 {p.name}")


def _copy_logs(src_root: Path, cfg, report: dict) -> None:
    src = src_root / "logs"
    if not src.is_dir():
        return
    dst = Path(cfg["log_dir"])
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.glob("*.jsonl")):
        target = dst / p.name
        if not target.exists():
            shutil.copy2(p, target)
            report["copied"].append(p.name)


def _copy_uploads(src_root: Path, dst: Path, report: dict) -> None:
    """上传过的音频一起搬（按文件名合并，不覆盖同名文件）"""
    src = src_root / "uploads"
    if not src.is_dir():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.iterdir()):
        if not p.is_file() or p.name.startswith("."):
            continue
        target = dst / p.name
        if target.exists():
            continue
        # 音频复制完成才以正式文件名出现，失败可重新运行。
        with tempfile.NamedTemporaryFile(dir=dst, prefix=".", suffix=".part", delete=False) as f:
            part = Path(f.name)
        try:
            shutil.copy2(p, part)
            if not target.exists():
                part.replace(target)
                report["copied"].append(f"uploads/{p.name}")
        finally:
            part.unlink(missing_ok=True)


# ---------------------------------------------------------------- 主流程
def migrate(cfg, source, dry_run=False, audio_maps=(), progress=print) -> dict:
    """把 source（那台电脑上的 ~/VoiceNotes）搬进本机配置里的各个目录。返回报告 dict。"""
    source = Path(source).expanduser()
    if not source.is_dir():
        raise ValueError(f"找不到这个目录：{source}")
    src_root, src_tr = _source_root(source)
    out_root = Path(cfg["output_dir"])
    db_src, db_dst = src_root / "voiceprints.sqlite", Path(cfg["db_path"])
    upload_dst = Path(cfg["upload_dir"])
    if src_tr.is_dir() and out_root.exists() and _same_path(src_tr, out_root):
        raise ValueError(f"来源的转写稿目录就是本机正在用的转写稿目录：{src_tr}。要搬的应该是另一台电脑拷过来的那份")
    if db_src.is_file() and db_dst.exists() and _same_path(db_src, db_dst):
        raise ValueError(f"来源的声纹库就是本机正在用的声纹库：{db_src}。要搬的应该是另一台电脑拷过来的那份")
    report = {"transcripts": 0, "renamed": 0, "relinked": 0, "audio_linked": 0, "voiceprint_rows": 0,
              "voiceprint_sources": 0, "history_files": 0, "learning": 0, "copied": [], "warnings": []}

    def say(msg):
        if progress:
            progress(msg)

    maps = [(str(a), str(b)) for a, b in audio_maps if a and b]
    name_map, path_map, rid_map = {}, {}, {}     # 旧目录名→新目录名；旧目录名→新绝对路径；旧编号→新编号
    local_renames = {}

    # 先把上传的音频拷过来：“原录音在不在新位置”要拷完才知道，它决定录音编号要不要重算
    uploads = src_root / "uploads"
    upload_names = {p.name for p in uploads.iterdir() if p.is_file() and not p.name.startswith(".")} \
        if uploads.is_dir() else set()
    if not dry_run:
        _copy_uploads(src_root, upload_dst, report)

    def audio_exists(path: str) -> bool:
        if not path:
            return False
        p = Path(path)
        was_uploaded = p.name in upload_names and _same_path(p.parent, upload_dst)
        if p.is_file():
            if was_uploaded and not filecmp.cmp(uploads / p.name, p, shallow=False):
                report["warnings"].append(f"上传目录已有不同内容的同名文件：{p}。保留两边数据，跳过关联")
                return False
            return True
        return dry_run and was_uploaded

    dirs = sorted(p for p in src_tr.iterdir() if p.is_dir() and (p / "transcript.json").exists()) if src_tr.is_dir() else []
    if not dirs:
        report["warnings"].append(f"{src_tr} 里没有找到转写稿（transcript.json）")
    say(f"发现 {len(dirs)} 份转写稿，目标目录 {out_root}")

    local_transcripts = {}
    if out_root.is_dir():
        for item in sorted(out_root.iterdir()):
            local = _load_json(item / "transcript.json")
            if isinstance(local, dict) and local.get("imported_from"):
                local_transcripts.setdefault(_leaf(local["imported_from"]), (item, local))
    history_dirs = []
    for d in dirs:
        data = _load_json(d / "transcript.json")
        if not isinstance(data, dict):
            report["warnings"].append(f"{d.name}：transcript.json 读不出来，跳过")
            continue
        old_rid = str(data.get("rec_id") or "")[:8] or d.name.rsplit("_", 1)[-1]
        old_source = _translate(data.get("source", ""), maps)
        found = audio_exists(old_source)
        new_rid = rec_id_for(old_source, cfg) if found else old_rid
        if found:
            report["audio_linked"] += 1
        elif old_source and (d / "audio.m4a").is_file():
            report["warnings"].append(f"{d.name}：原录音不在新位置（{old_source}），用播放副本回听")
        elif old_source:
            report["warnings"].append(
                f"{d.name}：原录音和播放副本都没有——文字、摘要能看，但回听和「重新识别声纹」用不了")
            report.setdefault("no_audio", []).append(d.name)
        new_name = _with_rid(d.name, old_rid, new_rid)
        name_map[d.name] = new_name
        rid_map[old_rid] = new_rid
        report["transcripts"] += 1

        dest = out_root / new_name
        mine = find_transcript_dir(cfg, new_rid)
        if mine is not None:
            candidate = _load_json(mine / "transcript.json")
            if not isinstance(candidate, dict) or candidate.get("rec_id") not in (None, "", new_rid):
                mine = None  # 旧版六位目录后缀只能提示候选，不能覆盖完整编号不符的本机稿件
        imported = local_transcripts.get(d.name)
        if imported:
            earlier, local = imported
            previous_rid = local.get("rec_id") or old_rid
            target = earlier
            if found:
                target_name = _with_rid(earlier.name, previous_rid, new_rid)
                if not target_name.endswith("_" + new_rid):
                    target_name = _with_rid(earlier.name, old_rid, new_rid)
                if not target_name.endswith("_" + new_rid):
                    target_name += "_" + new_rid
                target = out_root / target_name
            if (mine is not None and mine != earlier) or (target != earlier and target.exists()):
                report["warnings"].append(f"{d.name}：本机已有独立转写稿，保留两份，跳过音频重新关联")
                found, target = False, earlier
            if found and (target != earlier or local.get("source") != old_source or previous_rid != new_rid):
                report["relinked"] += 1
                say(f"  升级（补上了原录音）  {earlier.name}  →  {target.name}")
                if not dry_run:
                    aliases = set(local.get("imported_aliases") or []) | {earlier.name}
                    local.update(source=source_reference(old_source, cfg), rec_id=new_rid, imported_aliases=sorted(aliases))
                    # 先原子保存到原目录。若改名失败，下次依然能按来源找到并完成改名。
                    _write_json(earlier / "transcript.json", local)
                    if target != earlier:
                        earlier.rename(target)
            name_map[d.name] = target.name
            rid_map[old_rid] = new_rid if found else previous_rid
            for alias in {d.name, earlier.name, *local.get("imported_aliases", [])}:
                path_map[alias] = source_reference(target, cfg)
                if alias != target.name:
                    local_renames[alias] = target.name
            history_dirs.append(target)
            continue
        if mine is not None or dest.exists():
            report["warnings"].append(f"{new_name} 已在本机存在，保留本机那份，跳过关联")
            continue
        path_map[d.name] = source_reference(dest, cfg)
        if new_name != d.name:
            report["renamed"] += 1
        if dry_run:
            say(f"  {'改编号' if new_name != d.name else '原样'}  {d.name}  →  {new_name}")
            continue
        data["source"] = source_reference(old_source, cfg) if found else old_source
        data["rec_id"] = new_rid
        data.setdefault("imported_from", str(d))
        out_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out_root, prefix=".import-") as staging:
            copied = Path(staging) / "transcript"
            shutil.copytree(d, copied)
            _write_json(copied / "transcript.json", data)
            copied.rename(dest)
        history_dirs.append(dest)
        say(f"  ✔ {new_name}")

    if not dry_run:
        for tdir in history_dirs:
            report["history_files"] += _remap_history(tdir, path_map)
        _migrate_voiceprints(db_src, db_dst, path_map, report)
        _migrate_seen(src_root, rid_map)
        _migrate_learning(src_root / "learning", Path(cfg["learning_dir"]), name_map, local_renames, report, say)
        _copy_logs(src_root, cfg, report)
    return report
