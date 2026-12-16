"""录音库：找到 iCloud 同步下来的语音备忘录（以及网页里上传的音频），并标出哪些已转写。

只依赖标准库。macOS 语音备忘录的录音在 iCloud 同步后落在本机的 Recordings 文件夹里，
读取它需要给运行程序的终端“完全磁盘访问权限”。
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

from . import config as C

AUDIO_EXT = {".m4a", ".qta", ".wav", ".mp3", ".aac", ".caf", ".mp4"}
VOICE_MEMO_DIRS = [
    "~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings",
    "~/Library/Application Support/com.apple.voicememos/Recordings",
]
SETTLE_SECONDS = 60  # 最近 60 秒内还在变化的文件视为仍在同步，暂不可选
CORE_DATA_EPOCH = 978307200  # 语音备忘录数据库里的时间是从 2001-01-01 起算的秒数
# 录音在 App 里显示的名称，按顺序取第一个有值的字段。语音备忘录 4.0（macOS 27）里，名称在 ZENCRYPTEDTITLE
# （和排序用的 ZCUSTOMLABELFORSORTING 一样）；ZCUSTOMLABEL 只是录音时自动生成的日期。老版本只有 ZCUSTOMLABEL
TITLE_COLUMNS = ("ZENCRYPTEDTITLE", "ZCUSTOMLABELFORSORTING", "ZCUSTOMLABEL")


class LibraryError(RuntimeError):
    """录音文件夹不可用（不存在、没权限等）。界面里作为提示显示，不当作崩溃。"""


def source_reference(path, cfg=None) -> str:
    """共享资料库内的录音存相对路径；资料库外的录音保留绝对路径以兼容旧用法。"""
    p = Path(path).expanduser().resolve()
    root = Path(cfg["library_dir"]).expanduser().resolve() if cfg and cfg.get("library_dir") else None
    if root:
        try:
            return p.relative_to(root).as_posix()
        except ValueError:
            pass
    return str(p)


def resolve_source(source, cfg=None) -> Path:
    """解析共享库的相对来源路径，并兼容 Windows/macOS 上既有的绝对路径。"""
    text = str(source or "")
    if not text:
        return Path()
    # 跨系统读旧稿时，pathlib 会把另一操作系统的绝对路径误判为相对路径。
    if Path(text).is_absolute() or text.startswith(("/", "\\\\")) or re.match(r"^[A-Za-z]:[\\/]", text):
        return Path(text).expanduser()
    if cfg and cfg.get("library_dir"):
        root = Path(cfg["library_dir"]).expanduser().resolve()
        parts = PurePosixPath(text.replace("\\", "/")).parts
        candidate = (root.joinpath(*parts)).resolve()
        try:
            candidate.relative_to(root)
            return candidate
        except ValueError:
            return Path()
    return Path(text).expanduser()


def rec_id_for(path, cfg=None) -> str:
    """录音稳定编号。共享资料库内按 POSIX 相对路径哈希，跨 Windows/macOS 不变；其余仍按绝对路径。"""
    p = Path(path).expanduser().resolve()
    root = Path(cfg["library_dir"]).expanduser().resolve() if cfg and cfg.get("library_dir") else None
    if root:
        try:
            key = "library:" + p.relative_to(root).as_posix()
        except ValueError:
            key = str(p)
    else:
        key = str(p)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]


def find_memo_dir(cfg):
    if cfg.get("watch_dir"):
        p = Path(cfg["watch_dir"]).expanduser()
        if not p.exists():
            raise LibraryError(f"录音文件夹不存在：{p}（可在设置里修改，留空则自动查找语音备忘录）")
        return p
    for d in VOICE_MEMO_DIRS:
        p = Path(d).expanduser()
        if p.exists():
            return p
    return None


def upload_dir(cfg) -> Path:
    return Path(cfg["upload_dir"])


def find_transcript_dir(cfg, rec_id: str):
    root = Path(cfg["output_dir"])
    if not root.exists():
        return None
    # 0.1 版的目录名后缀只有 6 位（同一个哈希的前缀），也一并认出来
    for suffix in (rec_id, rec_id[:6]):
        hits = sorted(p for p in root.glob(f"*_{suffix}") if (p / "transcript.json").exists())
        if hits:
            return hits[-1]
    return None


def _list_dir(d: Path):
    """返回 (音频文件, iCloud 占位文件)。占位文件是还没下载到本机的录音，名字形如 .xxx.m4a.icloud"""
    try:
        names = list(d.iterdir())
    except PermissionError:
        raise LibraryError("没有权限读取语音备忘录文件夹。请到 系统设置 → 隐私与安全性 → 完全磁盘访问权限，"
                           "给启动 VoiceNote 的程序（VoiceNote.app，或从「终端」启动时的「终端」）打开权限，"
                           "然后重新打开 VoiceNote 再试。") from None
    except FileNotFoundError:
        raise LibraryError(f"录音文件夹不存在：{d}") from None
    files, stubs = [], []
    for p in names:
        if p.name.startswith(".") and p.name.endswith(".icloud"):
            real = p.with_name(p.name[1:-len(".icloud")])
            if real.suffix.lower() in AUDIO_EXT:
                stubs.append(real)
        elif p.suffix.lower() in AUDIO_EXT and not p.name.startswith("."):
            files.append(p)
    return files, stubs


def download_stubs(stubs) -> int:
    """请 iCloud 把还没下载的录音下载到本机（仅 macOS 的 brctl；失败不影响其它）"""
    brctl = shutil.which("brctl")
    n = 0
    for s in stubs if brctl else []:
        try:
            subprocess.run([brctl, "download", str(s)], capture_output=True, timeout=30)
            n += 1
        except (OSError, subprocess.SubprocessError):
            pass
    return n


def memo_metadata(d: Path) -> dict:
    """读语音备忘录自己的数据库，拿到你在 App 里起的标题、录音时间、时长。读不到就返回空（不影响使用）。
    {文件名: {"title", "recorded", "duration"}}"""
    src_db = d / "CloudRecordings.db"
    if not src_db.exists():
        return {}
    try:
        with tempfile.TemporaryDirectory() as td:  # 复制一份再读：不碰原库、不受 WAL 锁影响
            for suffix in ("", "-wal", "-shm"):
                f = d / ("CloudRecordings.db" + suffix)
                if f.exists():
                    shutil.copy2(f, Path(td) / f.name)
            con = sqlite3.connect(str(Path(td) / "CloudRecordings.db"))
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(ZCLOUDRECORDING)")}
                if "ZPATH" not in cols:
                    return {}
                sel = ["ZPATH"] + [c for c in TITLE_COLUMNS + ("ZDATE", "ZDURATION") if c in cols]
                out = {}
                for row in con.execute(f"SELECT {', '.join(sel)} FROM ZCLOUDRECORDING"):
                    r = dict(zip(sel, row))
                    if not r.get("ZPATH"):
                        continue
                    rec = {}
                    title = next((str(r[c]).strip() for c in TITLE_COLUMNS if r.get(c) and str(r[c]).strip()), "")
                    if title:
                        rec["title"] = title
                    if r.get("ZDATE") is not None:
                        rec["recorded"] = datetime.datetime.fromtimestamp(
                            float(r["ZDATE"]) + CORE_DATA_EPOCH).isoformat(timespec="seconds")
                    if r.get("ZDURATION") is not None:
                        rec["duration"] = float(r["ZDURATION"])
                    out[Path(r["ZPATH"]).name] = rec
                return out
            finally:
                con.close()
    except Exception:
        return {}


# ---------------------------------------------------------------- “哪些是新的”
def _seen_path() -> Path:
    return C.CONFIG_PATH.parent / "library.json"


def _load_seen() -> dict:
    p = _seen_path()
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("seen", {}) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def _save_seen(seen: dict) -> None:
    p = _seen_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    from .transcript import write_atomic
    write_atomic(p, json.dumps({"seen": seen}, ensure_ascii=False))


def scan(cfg, download=False, mark_seen=False) -> dict:
    """列出所有录音。返回 {"items": [...], "warnings": [...], "new_count": n}

    item: id, path, name, title, recorded, size, origin(icloud|upload),
          state(ready|syncing|icloud), is_new（上次同步后才出现的）, transcript_id（已转写则有值）
    download=True 时，会请 iCloud 下载还没落到本机的录音。
    mark_seen=True 时，把这次看到的录音记为“已见过”，下次同步不再标“新”。"""
    warnings, sources = [], []
    memo = None
    try:
        memo = find_memo_dir(cfg)
    except LibraryError as e:
        warnings.append(str(e))
    if memo:
        sources.append(("icloud", memo))
    elif not cfg.get("watch_dir"):
        if sys.platform == "darwin":
            warnings.append("没有找到语音备忘录文件夹（还没有录音）。可以在设置里指定文件夹，或直接上传音频文件。")
        else:
            warnings.append("这个系统上没有「语音备忘录」可以同步：用「上传音频文件」，或在设置里填一个放着录音的文件夹。")
    up = upload_dir(cfg)
    if up.exists():
        sources.append(("upload", up))

    meta = memo_metadata(memo) if memo else {}
    seen = _load_seen()
    now = time.time()
    items = []
    for origin, d in sources:
        try:
            files, stubs = _list_dir(d)
        except LibraryError as e:
            warnings.append(str(e))
            continue
        if download and stubs:
            download_stubs(stubs)
        for p in files:
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size == 0:
                continue
            m = meta.get(p.name, {}) if origin == "icloud" else {}
            rid = rec_id_for(p, cfg)
            tdir = find_transcript_dir(cfg, rid)
            items.append({
                "id": rid, "path": str(p), "name": p.name, "title": m.get("title") or p.stem,
                "recorded": m.get("recorded") or datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                "duration": m.get("duration"), "size": st.st_size, "origin": origin,
                # 上传的文件落盘就是完整的（先写 .part 再改名）；只有 iCloud 同步下来的文件
                # 才可能出现“写到一半”，最近 60 秒内还在变的不让选
                "state": "syncing" if (origin == "icloud" and now - st.st_mtime < SETTLE_SECONDS) else "ready",
                "is_new": rid not in seen, "transcript_id": tdir.name if tdir else None,
            })
        for p in stubs:
            rid = rec_id_for(p, cfg)
            items.append({
                "id": rid, "path": str(p), "name": p.name, "title": p.stem, "recorded": "", "duration": None,
                "size": 0, "origin": origin, "state": "icloud", "is_new": rid not in seen, "transcript_id": None,
            })
    items.sort(key=lambda i: i["recorded"], reverse=True)
    from .editing import ignored_ids
    hidden = ignored_ids()
    ignored_count = sum(1 for i in items if i["id"] in hidden and not i["transcript_id"])
    items = [i for i in items if i["id"] not in hidden or i["transcript_id"]]
    result = {"items": items, "warnings": warnings, "ignored_count": ignored_count,
              "new_count": sum(1 for i in items if i["is_new"] and not i["transcript_id"])}
    if mark_seen and items:
        seen.update({i["id"]: datetime.datetime.now().isoformat(timespec="seconds") for i in items if i["id"] not in seen})
        _save_seen(seen)
    return result
