"""撤销 / 重做：每次修改转写稿之前，把“改之前的样子”存一份，撤销时放回去。

存放在转写目录的 history/ 里：每一步一个文件（NNNNNN.json），index.json 记录撤销栈和重做栈。
只保存会被修改的部分（句子、说话人、录音名），最多保留最近 MAX 步。
改说话人时还会连同声纹库里相关的几行一起存下来，撤销时一并放回，错误的声纹不会留下。
"""
import base64
import copy
import json
import shutil
from pathlib import Path

from .transcript import write_atomic

MAX = 30
SNAP_KEYS = ("utterances", "speakers", "title", "embedding_model")


def snapshot(data: dict) -> dict:
    return copy.deepcopy({k: data[k] for k in SNAP_KEYS if k in data})


def _dir(d) -> Path:
    return Path(d) / "history"


def _index(d) -> dict:
    p = _dir(d) / "index.json"
    try:
        idx = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        idx = {}
    idx.setdefault("next", 1)
    idx.setdefault("undo", [])
    idx.setdefault("redo", [])
    return idx


def _save_index(d, idx: dict) -> None:
    _dir(d).mkdir(parents=True, exist_ok=True)
    write_atomic(_dir(d) / "index.json", json.dumps(idx))


def _write(d, idx: dict, entry: dict) -> int:
    seq = idx["next"]
    idx["next"] = seq + 1
    _dir(d).mkdir(parents=True, exist_ok=True)
    write_atomic(_dir(d) / f"{seq:06d}.json", json.dumps(entry, ensure_ascii=False))
    return seq


def _remove(d, seq: int) -> None:
    (_dir(d) / f"{seq:06d}.json").unlink(missing_ok=True)


def capture_files(d, names=("embeddings.npz",)) -> dict:
    """某些步骤还会改转写目录里的文件（比如声纹文件），连同这一步一起存下来，撤销时放回去。{文件名: base64}"""
    out = {}
    for name in names:
        p = Path(d) / name
        if p.is_file():
            out[name] = base64.b64encode(p.read_bytes()).decode("ascii")
    return out


def restore_files(d, files: dict, names=("embeddings.npz",)) -> None:
    for name in names:
        p = Path(d) / name
        if name in files:
            p.write_bytes(base64.b64decode(files[name]))
        elif p.exists():
            p.unlink()


def push(d, label: str, snap: dict, db=None, learned=None, files=None) -> None:
    """记一步新的修改（snap 是修改之前的样子）。新的修改会让“重做”失效。"""
    idx = _index(d)
    for seq in idx["redo"]:
        _remove(d, seq)
    idx["redo"] = []
    idx["undo"].append(_write(d, idx, {"label": label, "snapshot": snap, "db": db, "learned": learned, "files": files}))
    while len(idx["undo"]) > MAX:
        _remove(d, idx["undo"].pop(0))
    _save_index(d, idx)


def peek(d, key: str):
    """栈顶那一步（key 是 "undo" 或 "redo"）。没有则返回 None。返回 (seq, entry)"""
    idx = _index(d)
    while idx[key]:
        seq = idx[key][-1]
        try:
            return seq, json.loads((_dir(d) / f"{seq:06d}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):   # 文件丢了：跳过这一步
            idx[key].pop()
            _save_index(d, idx)
    return None


def move(d, src: str, seq: int, dst: str, entry: dict) -> None:
    """撤销 / 重做完成之后：把 src 栈顶那一步去掉，把“撤销前的样子”记到 dst 栈"""
    idx = _index(d)
    if idx[src] and idx[src][-1] == seq:
        idx[src].pop()
    _remove(d, seq)
    idx[dst].append(_write(d, idx, entry))
    while len(idx["undo"]) > MAX:
        _remove(d, idx["undo"].pop(0))
    _save_index(d, idx)


def status(d) -> dict:
    out = {"undo_label": None, "redo_label": None, "undo_count": 0, "redo_count": 0}
    idx = _index(d)
    for key in ("undo", "redo"):
        out[f"{key}_count"] = len(idx[key])
        top = peek(d, key) if idx[key] else None
        out[f"{key}_label"] = top[1]["label"] if top else None
    return out


def clear(d) -> None:
    shutil.rmtree(_dir(d), ignore_errors=True)
