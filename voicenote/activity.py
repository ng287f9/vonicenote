"""操作日志：只记关键操作（同步录音、上传、转录、AI 核对、生成摘要 / 教练、识别声纹、改设置）和所有报错。

存在 log_dir（默认 ~/VoiceNotes/logs）/activity.jsonl，一行一条，只追加；超过 2MB 自动滚动成 activity.1.jsonl。
界面里的「日志」按最新的在最上面显示。日志里不写 API key 等密钥，也不写转写稿全文。
"""
import datetime
import json
from pathlib import Path

from .transcript import file_lock

ROTATE_BYTES = 2 << 20
MAX_TEXT = 600       # 每条消息最多存多少字，太长的截断
LEVELS = ("info", "error")


def _dir(cfg) -> Path:
    d = Path(cfg.get("log_dir") or Path.home() / "VoiceNotes" / "logs").expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _clip(s) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT] + "…"


def log(cfg, op: str, message: str = "", level: str = "info", target: str = "", secs: float = None) -> None:
    """记一条。op 是“做了什么”（如“AI 核对”），message 是结果或报错，target 是对哪段录音。
    写日志本身出错（磁盘满、没权限）不能影响正常功能，所以这里吞掉异常。"""
    entry = {"ts": datetime.datetime.now().isoformat(timespec="seconds"), "level": level if level in LEVELS else "info",
             "op": _clip(op)[:60], "msg": _clip(message)}
    if target:
        entry["target"] = _clip(target)[:120]
    if secs is not None:
        entry["secs"] = round(float(secs), 1)
    try:
        d = _dir(cfg)
        with file_lock(d / ".lock"):
            path = d / "activity.jsonl"
            if path.exists() and path.stat().st_size > ROTATE_BYTES:
                path.replace(path.with_name("activity.1.jsonl"))
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def error(cfg, op: str, message: str, target: str = "", secs: float = None) -> None:
    log(cfg, op, message, "error", target, secs)


def recent(cfg, limit: int = 300, errors_only: bool = False) -> list:
    """最近的日志，最新的在最前面。当前文件不够时，再从滚动出去的上一份里补"""
    from .learning import _tail_lines
    d = _dir(cfg)
    out = []
    for name in ("activity.jsonl", "activity.1.jsonl"):
        lines = _tail_lines(d / name, limit * 4 if errors_only else limit)
        for ln in reversed(lines):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(e, dict) or (errors_only and e.get("level") != "error"):
                continue
            out.append(e)
            if len(out) >= limit:
                return out
    return out
