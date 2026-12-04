"""数据和程序分开放，升级程序时数据不动、不丢。

- 程序：这个仓库（或 pip 装到的位置）和它的 .venv。更新程序 = 换掉这些文件，可以随时删掉重装。
- 数据：配置 ~/.voicenote/config.json，以及 ~/VoiceNotes/ 下的转写稿、声纹库、学习记录、上传的音频、日志、备份
  （位置都可以在 config.json 里改）。程序从不删除这些数据；格式升级时只在原有内容上补字段。

保护措施：
1. 启动时检查数据目录是不是放在了程序目录里面（那样重装、删掉程序目录时数据会跟着没），是的话发出警告。
2. 程序版本变了（升级或退回旧版）之后第一次启动，先把数据里“改了就找不回”的部分打包备份到
   backup_dir（默认 ~/VoiceNotes/backups/），再让新程序读写：配置、学习记录、声纹库、每份转写稿的
   transcript.json / 声纹 / 摘要 / 撤销记录。音频文件不备份——程序从不修改它们。备份不会自动删除。
"""
import datetime
import json
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from . import __version__
from . import config as C

STATE_FILE = "state.json"            # 在配置目录里，记录上次是哪个版本的程序读写的数据
AUDIO_EXT = {".m4a", ".mp3", ".wav", ".aac", ".mp4", ".qta", ".caf", ".flac", ".ogg", ".webm"}
DATA_KEYS = ("output_dir", "db_path", "learning_dir", "upload_dir", "log_dir", "backup_dir")


def program_dir() -> Path:
    """程序所在的目录：源码安装时是仓库根目录，pip 安装时是 site-packages"""
    return Path(__file__).resolve().parents[1]


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def location_warnings(cfg) -> list:
    """数据放在程序目录里、或用了相对路径（取决于从哪个目录启动）时的警告"""
    out, prog = [], program_dir()
    for key in (*DATA_KEYS, "live_dir"):   # 仍检查旧配置中存放历史会话的目录
        v = cfg.get(key)
        if not v:
            continue
        p = Path(v)
        if not p.is_absolute():
            out.append(f"{key} 用的是相对路径「{v}」：数据位置会随启动目录变化，请在 config.json 里改成绝对路径（比如 ~/VoiceNotes/…）")
        elif _inside(p, prog):
            out.append(f"{key}「{v}」在程序目录 {prog} 里面：更新或删除程序时数据可能丢失，请改到程序目录之外（比如 ~/VoiceNotes/…）")
    if _inside(C.CONFIG_PATH, prog):
        out.append(f"配置文件 {C.CONFIG_PATH} 在程序目录里面，请改用默认位置 ~/.voicenote/config.json")
    return out


def _state_path() -> Path:
    return C.CONFIG_PATH.parent / STATE_FILE


def _read_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _vtuple(v: str) -> tuple:
    out = []
    for part in str(v or "0").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits or 0))
    return tuple(out)


def _has_data(cfg) -> bool:
    out = Path(cfg["output_dir"])
    return (out.is_dir() and any(out.iterdir())) or Path(cfg["db_path"]).exists() \
        or (Path(cfg["learning_dir"]) / "glossary.json").exists()


def _add_tree(z: zipfile.ZipFile, root: Path, arc: str, skip_audio=True) -> int:
    n = 0
    if not root.is_dir():
        return n
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name == ".lock" or p.suffix in (".lock", ".tmp", ".part"):
            continue
        if skip_audio and p.suffix.lower() in AUDIO_EXT:
            continue
        z.write(p, f"{arc}/{p.relative_to(root).as_posix()}")
        n += 1
    return n


def backup(cfg, reason: str) -> Path:
    """把数据里改了就找不回的部分打包成一个 zip（不含音频）。返回备份文件路径"""
    from .permissions import restrict
    bdir = Path(cfg["backup_dir"])
    bdir.mkdir(parents=True, exist_ok=True)
    restrict(bdir, directory=True)    # 里面有配置文件（含 API key）
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = "".join(ch if ch.isalnum() or ch in "-._" else "_" for ch in reason)[:60]
    dest = bdir / f"voicenote-{stamp}-{safe}.zip"
    tmp = dest.with_name(dest.name + ".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        manifest = {"created": stamp, "reason": reason, "program_version": __version__, "files": {}}
        if C.CONFIG_PATH.exists():
            z.write(C.CONFIG_PATH, "config/config.json")
        manifest["files"]["learning"] = _add_tree(z, Path(cfg["learning_dir"]), "learning")
        db = Path(cfg["db_path"])
        if db.exists():   # 用 SQLite 自己的备份接口，即使数据库正被打开也能得到一致的副本
            with tempfile.TemporaryDirectory() as td:
                copy = Path(td) / db.name
                src, dst = sqlite3.connect(str(db)), sqlite3.connect(str(copy))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                z.write(copy, f"voiceprints/{db.name}")
        manifest["files"]["transcripts"] = _add_tree(z, Path(cfg["output_dir"]), "transcripts")
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    restrict(tmp)
    tmp.replace(dest)
    return dest


def on_start(cfg, log=print) -> dict:
    """每次启动时调用：检查数据位置；程序版本变了就先备份。备份失败不阻止启动，但会警告，并且下次启动再试。
    返回 {"warnings": [...], "backup": 路径或 None}"""
    from . import activity
    warnings = location_warnings(cfg)
    for w in warnings:
        log(f"⚠ {w}")
        activity.error(cfg, "检查数据位置", w)
    st = _read_state()
    last = st.get("version")
    made = None
    if last != __version__ and _has_data(cfg):
        reason = f"v{last or 'old'}-to-v{__version__}"
        try:
            made = backup(cfg, reason)
            msg = f"程序版本从 {last or '旧版'} 变为 {__version__}，读写数据之前已自动备份到 {made}"
            log(f"ℹ {msg}")
            activity.log(cfg, "升级前备份数据", msg)
        except Exception as e:
            msg = f"自动备份失败（{type(e).__name__}: {e}）。数据没有被改动；请检查 {cfg['backup_dir']} 是否可写"
            log(f"⚠ {msg}")
            activity.error(cfg, "升级前备份数据", msg)
            warnings.append(msg)
            return {"warnings": warnings, "backup": None}   # 不写 state：下次启动再备份
        if last and _vtuple(last) > _vtuple(__version__):
            w = f"数据是较新的版本 {last} 写的，现在运行的是较旧的 {__version__}，部分新功能的数据可能不显示（不会被删除）"
            log(f"⚠ {w}")
            activity.error(cfg, "检查数据版本", w)
            warnings.append(w)
    if last != __version__:
        _state_path().parent.mkdir(parents=True, exist_ok=True)
        st.update(version=__version__, updated=datetime.datetime.now().isoformat(timespec="seconds"),
                  **({"previous": last} if last else {}))
        C.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_state_path())
    return {"warnings": warnings, "backup": str(made) if made else None}
