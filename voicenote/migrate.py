"""把另一台电脑上的 VoiceNote 数据搬过来（典型场景：macOS → Windows）。

为什么不能直接拷：录音的编号是**录音文件绝对路径**的 sha1 前 8 位（library.rec_id_for），
转写目录名带着这个编号，声纹库的 `source` 列记的是**转写目录的绝对路径**。换一台机器、
路径变了，编号就对不上：程序会把已经转写过的录音当成新的，声纹库也和稿子脱钩。

所以这里做四件事（都在副本上做，原来的数据一个字节都不改）：
  1. 每份转写稿：重算 rec_id（原文件在新位置就按新路径算；只搬了播放副本就沿用旧编号），
     把目录名末尾的编号换成新的，改写 transcript.json 里的 source / rec_id；
  2. 声纹库：`source` 列按**目录名**映射到新的绝对路径（目录名是稳定的，旧机器的父路径不用知道）；
  3. 学习记录 corrections.jsonl 里的 transcript 字段：目录名跟着改；
  4. library.json（“哪些录音见过”）的键：旧编号换成新编号。

播放副本 audio.m4a 会一起搬过去，所以原始录音暂时不在本机也能回听、也能重新识别声纹。
"""
import json
import shutil
import sqlite3
from pathlib import Path

from .library import rec_id_for


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _translate(path: str, maps) -> str:
    """按「旧路径前缀=新路径前缀」换掉录音原文件的路径"""
    text = str(path or "")
    for old, new in maps:
        if not old:
            continue
        norm_old = old.replace("\\", "/").rstrip("/")
        if text.replace("\\", "/").startswith(norm_old):
            tail = text.replace("\\", "/")[len(norm_old):].lstrip("/")
            return str(Path(new) / Path(tail)) if tail else str(Path(new))
    return text


def _rename_dir(name: str, old_rid: str, new_rid: str) -> str:
    if old_rid and new_rid and old_rid != new_rid and name.endswith("_" + old_rid):
        return name[: -len(old_rid)] + new_rid
    return name


def _source_root(source: Path) -> tuple:
    """返回 (数据根, 转写稿根)。也接受直接指向 transcripts 的情形"""
    if (source / "transcripts").is_dir():
        return source, source / "transcripts"
    return source.parent, source


def migrate(cfg, source, dry_run=False, audio_maps=(), progress=print) -> dict:
    """把 source（那台电脑上的 ~/VoiceNotes）搬进本机配置里的各个目录。返回报告 dict。"""
    source = Path(source).expanduser()
    if not source.is_dir():
        raise ValueError(f"找不到这个目录：{source}")
    src_root, src_tr = _source_root(source)
    out_root = Path(cfg["output_dir"])
    learning_src = src_root / "learning"
    db_src = src_root / "voiceprints.sqlite"
    report = {"transcripts": 0, "renamed": 0, "audio_linked": 0, "voiceprint_rows": 0,
              "learning": 0, "copied": [], "warnings": []}

    def say(msg):
        if progress:
            progress(msg)

    maps = [(str(a), str(b)) for a, b in audio_maps if a and b]
    name_map = {}          # 旧目录名 -> 新目录名
    path_map = {}          # 旧目录名 -> 新绝对路径（声纹库用）
    rid_map = {}           # 旧编号 -> 新编号（library.json 用）

    dirs = sorted(p for p in src_tr.iterdir() if p.is_dir() and (p / "transcript.json").exists()) if src_tr.is_dir() else []
    if not dirs:
        report["warnings"].append(f"{src_tr} 里没有找到转写稿（transcript.json）")
    say(f"发现 {len(dirs)} 份转写稿，目标目录 {out_root}")

    for d in dirs:
        data = _load_json(d / "transcript.json")
        if not isinstance(data, dict):
            report["warnings"].append(f"{d.name}：transcript.json 读不出来，跳过")
            continue
        old_rid = str(data.get("rec_id") or "")[:8] or d.name.rsplit("_", 1)[-1]
        old_source = _translate(data.get("source", ""), maps)
        new_source = old_source
        if old_source and Path(old_source).is_file():
            new_rid = rec_id_for(old_source)
            report["audio_linked"] += 1
        else:                      # 原录音没搬过来：沿用旧编号，靠播放副本也能回听
            new_rid = old_rid
            has_copy = (d / "audio.m4a").is_file()
            if old_source and has_copy:
                report["warnings"].append(f"{d.name}：原录音不在新位置（{old_source}），用播放副本回听")
            elif old_source:
                report["warnings"].append(
                    f"{d.name}：原录音和播放副本都没有——文字、摘要能看，但回听和「重新识别声纹」用不了")
                report.setdefault("no_audio", []).append(d.name)
        new_name = _rename_dir(d.name, old_rid, new_rid)
        if new_name != d.name:
            report["renamed"] += 1
        name_map[d.name] = new_name
        rid_map[old_rid] = new_rid
        dest = out_root / new_name
        path_map[d.name] = str(dest.resolve())
        data["source"] = new_source
        data["rec_id"] = new_rid
        data.setdefault("imported_from", str(d))
        report["transcripts"] += 1
        if dry_run:
            say(f"  {'改编号' if new_name != d.name else '原样'}  {d.name}  →  {new_name}")
            continue
        # 本机已经有这条录音的转写稿（按编号找）：不覆盖，保留本机那份
        from .library import find_transcript_dir
        existing = find_transcript_dir(cfg, new_rid)
        if existing is not None:
            path_map[d.name] = str(existing.resolve())   # 声纹库指向本机那一份
            report["warnings"].append(f"{new_name} 已经在本机转写过（{existing.name}），保留本机那份，跳过")
            say(f"  已存在，跳过：{existing.name}")
            continue
        if dest.exists() and (dest / "transcript.json").exists():
            report["warnings"].append(f"{new_name} 已存在但编号不同，保留本机那份，跳过 {d.name}")
            continue
        shutil.copytree(d, dest, dirs_exist_ok=True)
        _write_json(dest / "transcript.json", data)
        say(f"  ✔ {new_name}")

    if not dry_run:
        report["voiceprint_rows"] = _migrate_voiceprints(db_src, Path(cfg["db_path"]), path_map, report)
        _migrate_seen(src_root, cfg, rid_map, report)
        _migrate_learning(learning_src, Path(cfg["learning_dir"]), name_map, report, say)
        _copy_logs(src_root, cfg, report)
        _copy_uploads(src_root, Path(cfg["upload_dir"]), report)
    return report


def _migrate_voiceprints(db_src: Path, db_dst: Path, path_map: dict, report: dict) -> int:
    """把声纹库复制过来，并把 source 列从“旧机器的转写目录绝对路径”换成新机器的路径。

    只按最后一级目录名对应：旧机器上的父路径是什么都无所谓。"""
    if not db_src.is_file():
        report["warnings"].append("没有声纹库 voiceprints.sqlite，声纹识别会从零开始")
        return 0
    db_dst.parent.mkdir(parents=True, exist_ok=True)
    if db_dst.exists():
        backup = db_dst.with_name(db_dst.name + ".before-migrate")
        if not backup.exists():
            shutil.copy2(db_dst, backup)
        report["warnings"].append(f"本机已有声纹库，旧库已留底为 {backup.name}")
    else:
        shutil.copy2(db_src, db_dst)
    n = 0
    con = sqlite3.connect(str(db_dst))
    try:
        rows = con.execute("SELECT DISTINCT source FROM embeddings").fetchall()
        for (src,) in rows:
            name = Path(str(src)).name
            new = path_map.get(name)
            if new and new != src:
                con.execute("UPDATE embeddings SET source=? WHERE source=?", (new, src))
                n += 1
        con.commit()
    finally:
        con.close()
    return n


def _migrate_seen(src_root: Path, cfg, rid_map: dict, report: dict) -> None:
    """“哪些录音已经见过”的键是录音编号，跟着换"""
    seen_src = src_root / "library.json"
    if not seen_src.is_file():
        return
    data = _load_json(seen_src) or {}
    seen = data.get("seen") or {}
    from . import config as C
    dst = C.CONFIG_PATH.parent / "library.json"
    merged = {}
    if dst.is_file():
        merged = (_load_json(dst) or {}).get("seen") or {}
    for rid, when in seen.items():
        merged.setdefault(rid_map.get(rid, rid), when)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _write_json(dst, {"seen": merged})


def _migrate_learning(src: Path, dst: Path, name_map: dict, report: dict, say) -> None:
    """学习记录：词条、纠正记录、词表。corrections.jsonl 里的 transcript 是目录名，跟着改。"""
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
            out = []
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    out.append(line)
                    continue
                if isinstance(row, dict) and row.get("transcript"):
                    row["transcript"] = name_map.get(row["transcript"], row["transcript"])
                out.append(json.dumps(row, ensure_ascii=False))
            target.write_text("\n".join(out) + ("\n" if out else ""), encoding="utf-8")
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
        shutil.copy2(p, target)
        report["copied"].append(f"uploads/{p.name}")
