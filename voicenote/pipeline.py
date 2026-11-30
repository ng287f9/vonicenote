"""一条录音的完整处理流程：转写 → 说话人区分 → 套用学到的词条 → 声纹提取 → 按声纹库自动识别"""
import datetime
import shutil
import tempfile
from pathlib import Path

import numpy as np

from . import learning
from . import transcript as T
from .audio import SR, load_wav, to_playback, to_wav
from .backends import transcribe_assemblyai, transcribe_deepgram, transcribe_local
from .library import find_transcript_dir, rec_id_for
from .voiceprint import VoiceDB, identify

_EMBEDDER = {}  # (model, device) -> Embedder（配置变化时正确失效）


def get_embedder(cfg):
    key = (cfg["embedding_model"], cfg.get("device", "cpu"))
    if key not in _EMBEDDER:
        from .voiceprint import Embedder
        _EMBEDDER[key] = Embedder(cfg)
    return _EMBEDDER[key]


def out_dir_for(src: Path, cfg) -> Path:
    """同一个录音文件永远对应同一个目录（和修改时间无关），重新转写不会产生重复记录"""
    rid = rec_id_for(src)
    existing = find_transcript_dir(cfg, rid)
    if existing:
        return existing
    mtime = datetime.datetime.fromtimestamp(src.stat().st_mtime)
    return Path(cfg["output_dir"]) / f"{mtime:%Y-%m-%d_%H%M}_{T.sanitize_name(src.stem)[:40]}_{rid}"


def apply_identification(out_dir: Path, data: dict, db: VoiceDB, cfg) -> dict:
    """用声纹库给未确认的说话人自动命名（已人工确认的不动）"""
    npz = out_dir / "embeddings.npz"
    if not npz.exists():
        return data
    with np.load(npz) as z:
        clusters = {k: z[k] for k in z.files}
    # 被合并掉的说话人不能因为声纹文件里还有它而“复活”
    clusters = {k: v for k, v in clusters.items()
                if k in data["speakers"] and not data["speakers"][k].get("confirmed")}
    confirmed_names = {m["name"] for m in data["speakers"].values() if m.get("confirmed") and m.get("name")}
    profiles = {n: v for n, v in db.profiles(data["embedding_model"], exclude_source=str(Path(out_dir).resolve())).items()
                if n not in confirmed_names}
    matched, best = identify(clusters, profiles, db.threshold(cfg))
    for spk in clusters:
        m = data["speakers"].setdefault(spk, {})
        for k in ("name", "auto", "score", "suggestion", "suggestion_score"):
            m.pop(k, None)
        if spk in matched:
            m.update(name=matched[spk][0], auto=True, score=round(matched[spk][1], 3))
        elif spk in best:
            m.update(suggestion=best[spk][0], suggestion_score=round(best[spk][1], 3))
    return data


def process(src, cfg, backend=None, language=None, num_speakers=None, min_speakers=None,
            max_speakers=None, title=None, recorded=None, progress=print) -> Path:
    """转写一条录音。progress(str) 收到当前阶段的说明（界面用它显示进度）。
    如果这条录音之前转写过，旧的 transcript.json 会先备份为 transcript.json.bak，避免覆盖你的修改。"""
    src = Path(src).expanduser().resolve()
    backend = backend or cfg["backend"]
    language = language or cfg["language"]
    out_dir = out_dir_for(src, cfg)
    progress(f"▶ {src.name}  [{backend}]")

    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "audio.wav"
        progress("转码音频…")
        to_wav(src, wav_path)
        wav = load_wav(wav_path)

        progress(f"转写并区分说话人（{backend}）…")
        if backend == "local":
            utts, lang = transcribe_local(wav_path, wav, cfg, language, num_speakers, min_speakers, max_speakers,
                                          initial_prompt=learning.initial_prompt(cfg) or None)
        elif backend == "assemblyai":
            utts, lang = transcribe_assemblyai(src, cfg, language, num_speakers)
        elif backend == "deepgram":
            utts, lang = transcribe_deepgram(src, cfg, language, num_speakers)
        else:
            raise ValueError(f"未知后端：{backend}")

        utts = T.merge_adjacent(T.normalize_speakers(utts))
        if cfg.get("smooth_fragments", True):
            utts = T.merge_fragments(utts)  # 少数几个词被单独断成一句的，并回去
        utts = learning.apply_to_utterances(cfg, utts)  # 套用你之前改出来的词条
        if recorded is None:
            recorded = datetime.datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec="seconds")
        data = {
            "title": title or src.stem, "source": str(src), "rec_id": rec_id_for(src),
            "backend": backend, "language": lang, "languages": T.detect_languages(utts), "recorded": recorded, "rev": 0,
            "duration": round(len(wav) / SR, 2), "created": datetime.datetime.now().isoformat(timespec="seconds"),
            "embedding_model": cfg["embedding_model"], "utterances": utts,
            "speakers": {s: {} for s in dict.fromkeys(u["speaker"] for u in utts)},
        }
        T.ensure_ids(data)
        out_dir.mkdir(parents=True, exist_ok=True)

        progress("提取声纹…")
        try:
            from .voiceprint import extract_cluster_embeddings
            clusters = extract_cluster_embeddings(get_embedder(cfg), wav, utts)
            np.savez(out_dir / "embeddings.npz", **clusters)
        except Exception as e:  # 声纹失败不影响转写结果
            progress(f"⚠️ 声纹提取失败（不影响转写）：{e}")

    progress("识别说话人…")
    db = VoiceDB(cfg["db_path"])
    data = apply_identification(out_dir, data, db, cfg)

    old = out_dir / "transcript.json"
    if old.exists():
        shutil.copy2(old, out_dir / "transcript.json.bak")
    shutil.rmtree(out_dir / "history", ignore_errors=True)  # 重新转写之后，旧的撤销记录对不上了
    try:  # 网页播放用的小体积副本
        to_playback(src, out_dir / "audio.m4a")
        data["audio"] = "audio.m4a"
    except Exception as e:
        progress(f"⚠️ 未能生成播放副本：{e}")
    T.save(out_dir, data)
    named = [f"{s}={m['name']}" for s, m in data["speakers"].items() if m.get("name")]
    progress(f"✔ 完成：说话人 {len(data['speakers'])} 位；自动识别：{', '.join(named) or '无'}")
    return out_dir
