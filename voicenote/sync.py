"""按需同步：处理语音备忘录文件夹里尚未处理的新录音，处理完即退出（不常驻）"""
import json
import time
from pathlib import Path

from .pipeline import process

AUDIO_EXT = {".m4a", ".qta", ".wav", ".mp3", ".aac", ".caf", ".mp4"}
VOICE_MEMO_DIRS = [
    "~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings",
    "~/Library/Application Support/com.apple.voicememos/Recordings",
]
STATE = Path.home() / ".voicenote" / "processed.json"
SETTLE_SECONDS = 60  # 最近 60 秒内还在变化的文件视为 iCloud 仍在同步，下次再处理


class SyncError(RuntimeError):
    """同步环境错误。MCP 工具层可捕获（避免 SystemExit 穿透杀死服务进程），CLI 层转 SystemExit 提示。"""


def find_memo_dir(cfg):
    if cfg.get("watch_dir"):
        p = Path(cfg["watch_dir"]).expanduser()
        if not p.exists():
            raise SyncError(f"watch_dir 不存在：{p}")
        return p
    for d in VOICE_MEMO_DIRS:
        p = Path(d).expanduser()
        if p.exists():
            return p
    return None


def list_audio(d: Path):
    try:
        return sorted(p for p in d.iterdir() if p.suffix.lower() in AUDIO_EXT and not p.name.startswith("."))
    except PermissionError:
        raise SyncError("没有权限读取语音备忘录文件夹。请到 系统设置 → 隐私与安全性 → 完全磁盘访问权限，"
                        "给运行 voicenote 的程序（终端 / DeepSeek Harness）打开权限后重试。")
    except FileNotFoundError:
        raise SyncError(f"语音备忘录文件夹不存在：{d}")


def _load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else None


def _save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))


def pending(cfg, include_existing=False):
    """返回 (待处理文件, 仍在同步的文件)"""
    d = find_memo_dir(cfg)
    if d is None:
        raise SyncError("找不到语音备忘录文件夹，请在配置里设置 watch_dir")
    files = list_audio(d)
    state = _load_state()
    if state is None:
        state = {} if include_existing else {str(p): p.stat().st_size for p in files}
        _save_state(state)
    now = time.time()
    todo, syncing = [], []
    for p in files:
        st = p.stat()
        if st.st_size == 0:
            continue
        prev = state.get(str(p))
        if prev is not None and prev == st.st_size:
            continue
        # 文件大小与上次记录不同（新文件，或 iCloud 用正式文件替换了占位文件）→ 重新处理
        (syncing if now - st.st_mtime < SETTLE_SECONDS else todo).append(p)
    return todo, syncing


def sync(cfg, backend=None, language=None, include_existing=False, limit=None):
    todo, syncing = pending(cfg, include_existing)
    if limit:
        todo = todo[:limit]
    state = _load_state() or {}
    done, failed = [], []
    for p in todo:
        try:
            out = process(p, cfg, backend=backend, language=language)
            done.append(str(out))
        except Exception as e:
            failed.append({"file": str(p), "error": str(e)})
            print(f"✖ 处理失败 {p.name}: {e}")
            continue
        state[str(p)] = p.stat().st_size
        _save_state(state)
    return {"processed": done, "failed": failed, "still_syncing": [str(p) for p in syncing]}