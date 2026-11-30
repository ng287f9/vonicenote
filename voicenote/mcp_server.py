"""VoiceNote MCP 服务（stdio）。由 DeepSeek Harness 按需启动，随 DSH 退出而退出，不常驻。
模型只在需要转写时才加载。所有进度输出都写到 stderr，避免干扰 MCP 协议。"""
import contextlib
import sys
from pathlib import Path

try:  # mcp 2.x（实测安装的 2.3.0 走此分支；FastMCP 已改名 MCPServer）
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from . import transcript as T
from .config import load_config
from .voiceprint import VoiceDB

server = _Server("voicenote", instructions=(
    "VoiceNote：Apple Watch/语音备忘录录音的转写稿、说话人和声纹库。"
    "先用 sync_new_recordings 处理新录音，再用 list_transcripts / get_transcript 读取。"
    "transcript_id 是 list_transcripts 返回的 id；'last' 表示最近一次。"))


def _cfg():
    return load_config()  # 每次调用重新读取，改配置不用重启 DSH


@contextlib.contextmanager
def _quiet():
    with contextlib.redirect_stdout(sys.stderr):
        yield


def _dir(cfg, transcript_id: str) -> Path:
    root = Path(cfg["output_dir"])
    # 按 transcript.json 的 mtime 排序（与 CLI _dirs 一致，不再依赖目录名字典序）
    ds = sorted((p for p in root.iterdir() if (p / "transcript.json").exists()),
                key=lambda p: (p / "transcript.json").stat().st_mtime, reverse=True) if root.exists() else []
    if not ds:
        raise ValueError("还没有任何转写结果，请先调用 sync_new_recordings")
    if transcript_id in ("", "last", None):
        return ds[0]
    hit = [d for d in ds if d.name == transcript_id] or [d for d in ds if transcript_id in d.name]
    if len(hit) != 1:
        raise ValueError(f"找不到唯一的转写稿：{transcript_id}")
    return hit[0]


@server.tool()
def sync_new_recordings(backend: str = "", language: str = "", limit: int = 5) -> dict:
    """处理语音备忘录里尚未处理的新录音（转写 + 区分说话人 + 声纹识别）。
    backend: local / assemblyai / deepgram，留空用配置默认值；language: auto / en / zh。
    处理较慢（每小时录音数分钟），limit 控制本次最多处理几条。"""
    from .sync import SyncError, sync
    cfg = _cfg()
    try:
        with _quiet():
            r = sync(cfg, backend=backend or None, language=language or None, limit=limit)
    except SyncError as e:  # 不让环境错误杀死 MCP 服务进程
        return {"processed": [], "failed": [], "still_syncing": [], "error": str(e)}
    r["processed"] = [Path(p).name for p in r["processed"]]
    return r


@server.tool()
def transcribe_file(path: str, backend: str = "", language: str = "", speakers: int = 0) -> dict:
    """转写指定音频文件。speakers：已知说话人数（0=自动）。"""
    from .pipeline import process
    cfg = _cfg()
    with _quiet():
        out = process(path, cfg, backend=backend or None, language=language or None,
                      num_speakers=speakers or None)
    return {"transcript_id": out.name}


@server.tool()
def list_transcripts(limit: int = 20) -> list:
    """列出最近的转写稿（新→旧），含时长、说话人、是否还有未确认的说话人。"""
    cfg = _cfg()
    root = Path(cfg["output_dir"])
    ds = sorted((p for p in root.iterdir() if (p / "transcript.json").exists()),
                key=lambda p: p.name, reverse=True) if root.exists() else []
    out = []
    for d in ds[:limit]:
        data = T.load(d)
        out.append({
            "id": d.name, "title": data.get("title"), "created": data.get("created"),
            "duration": T.fmt_ts(data.get("duration", 0)), "language": data.get("language"),
            "speakers": {s: T.display_name(data, s) for s in data["speakers"]},
            "unconfirmed_speakers": [s for s, m in data["speakers"].items() if not m.get("confirmed")],
            "has_pronunciation": (d / "pronunciation.json").exists(),
        })
    return out


@server.tool()
def get_transcript(transcript_id: str = "last", format: str = "markdown") -> str | dict:
    """读取完整转写稿。format: markdown（带说话人和时间戳）或 json。"""
    d = _dir(_cfg(), transcript_id)
    return (d / "transcript.md").read_text(encoding="utf-8") if format == "markdown" else T.load(d)


@server.tool()
def get_my_speech(transcript_id: str = "last", name: str = "", with_context: bool = True) -> dict:
    """只取某人的发言（默认是配置里的 self_name，即你自己），可附带对方上一句作为上下文。
    用于整理我的发言、学习我的观点、语言表达建议。"""
    from .speech import my_speech
    cfg = _cfg()
    d = _dir(cfg, transcript_id)
    data = T.load(d)
    who = name or cfg["self_name"]
    items = my_speech(data, who, with_context)
    note = "" if items else f"这段录音里没有被标记为 {who} 的说话人，请先调用 label_speaker 标记"
    return {"transcript_id": d.name, "name": who, "language": data.get("language"),
            "utterances": items, "note": note}


@server.tool()
def label_speaker(transcript_id: str, speaker: str, name: str) -> dict:
    """把转写稿中的说话人（如 S2）标记为某人，并存入声纹库（以后自动识别）。也用于纠正错误识别。"""
    import numpy as np
    cfg = _cfg()
    d = _dir(cfg, transcript_id)
    data = T.load(d)
    spk = speaker.upper() if speaker.upper().startswith("S") else f"S{speaker}"
    if spk not in data["speakers"]:
        raise ValueError(f"没有说话人 {spk}，可选：{', '.join(data['speakers'])}")
    db = VoiceDB(cfg["db_path"])
    npz = d / "embeddings.npz"
    clusters = dict(np.load(npz)) if npz.exists() else {}
    saved = spk in clusters
    if saved:
        db.add(name, clusters[spk], data["embedding_model"], str(d.resolve()), spk)
    data["speakers"][spk] = {"name": name, "confirmed": True}
    T.save(d, data)
    return {"ok": True, "speaker": spk, "name": name, "voiceprint_saved": saved}


@server.tool()
def list_people() -> list:
    """列出声纹库中的人及其样本数量。"""
    db = VoiceDB(_cfg()["db_path"])
    return [{"name": n, "samples": c, "recordings": g} for n, c, g in db.people()]


@server.tool()
def export_speaker_audio(transcript_id: str = "last", name: str = "") -> dict:
    """把某人（默认自己）的发言导出为 wav 片段（含文本和时间），供发音评测或回听。"""
    from .speech import export_speaker_audio as _exp
    cfg = _cfg()
    d = _dir(cfg, transcript_id)
    with _quiet():
        return _exp(d, T.load(d), name or cfg["self_name"])


@server.tool()
def assess_pronunciation(transcript_id: str = "last", name: str = "", language: str = "") -> dict:
    """发音/口音评测（预留接口）。未启用时返回 enabled=false。
    启用后返回整体分数、逐句逐词评分和最常读错的词（格式见 pronunciation.py）。"""
    from .pronunciation import NotConfigured, assess_speaker
    cfg = _cfg()
    d = _dir(cfg, transcript_id)
    try:
        with _quiet():
            return {"enabled": True, **assess_speaker(d, T.load(d), name or cfg["self_name"], cfg, language or None)}
    except NotConfigured as e:
        return {"enabled": False, "message": str(e)}


def main():
    server.run()


if __name__ == "__main__":
    main()