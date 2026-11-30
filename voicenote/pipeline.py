"""一条录音的完整处理流程：转写 → 说话人区分 → 声纹提取 → 按声纹库自动识别"""
import datetime
import hashlib
import tempfile
from pathlib import Path

import numpy as np

from . import transcript as T
from .audio import SR, load_wav, to_wav
from .backends import transcribe_assemblyai, transcribe_deepgram, transcribe_local
from .voiceprint import VoiceDB, identify

_EMBEDDER = {}  # (model, device) -> Embedder（P2-7：配置变化时正确失效）


def get_embedder(cfg):
    key = (cfg["embedding_model"], cfg.get("device", "cpu"))
    if key not in _EMBEDDER:
        from .voiceprint import Embedder
        _EMBEDDER[key] = Embedder(cfg)
    return _EMBEDDER[key]


def out_dir_for(src: Path, cfg) -> Path:
    mtime = datetime.datetime.fromtimestamp(src.stat().st_mtime)
    h = hashlib.sha1(str(src.resolve()).encode()).hexdigest()[:6]
    return Path(cfg["output_dir"]) / f"{mtime:%Y-%m-%d_%H%M}_{src.stem[:40]}_{h}"


def apply_identification(out_dir: Path, data: dict, db: VoiceDB, cfg) -> dict:
    """用声纹库给未确认的说话人自动命名（已人工确认的不动）"""
    npz = out_dir / "embeddings.npz"
    if not npz.exists():
        return data
    clusters = dict(np.load(npz))
    clusters = {k: v for k, v in clusters.items() if not data["speakers"].get(k, {}).get("confirmed")}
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
            max_speakers=None) -> Path:
    src = Path(src).expanduser().resolve()
    backend = backend or cfg["backend"]
    language = language or cfg["language"]
    out_dir = out_dir_for(src, cfg)
    print(f"▶ {src.name}  [{backend}]")

    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "audio.wav"
        to_wav(src, wav_path)
        wav = load_wav(wav_path)

        if backend == "local":
            utts, lang = transcribe_local(wav_path, wav, cfg, language, num_speakers, min_speakers, max_speakers)
        elif backend == "assemblyai":
            utts, lang = transcribe_assemblyai(src, cfg, language, num_speakers)
        elif backend == "deepgram":
            utts, lang = transcribe_deepgram(src, cfg, language, num_speakers)
        else:
            raise ValueError(f"未知后端：{backend}")

        utts = T.merge_adjacent(T.normalize_speakers(utts))
        data = {
            "title": src.stem, "source": str(src), "backend": backend, "language": lang,
            "duration": round(len(wav) / SR, 2), "created": datetime.datetime.now().isoformat(timespec="seconds"),
            "embedding_model": cfg["embedding_model"], "utterances": utts,
            "speakers": {s: {} for s in dict.fromkeys(u["speaker"] for u in utts)},
        }
        out_dir.mkdir(parents=True, exist_ok=True)

        print("  · 提取声纹…")
        try:
            from .voiceprint import extract_cluster_embeddings
            clusters = extract_cluster_embeddings(get_embedder(cfg), wav, utts)
            np.savez(out_dir / "embeddings.npz", **clusters)
        except Exception as e:  # 声纹失败不影响转写结果
            print(f"  ⚠️ 声纹提取失败（不影响转写）：{e}")

    db = VoiceDB(cfg["db_path"])
    data = apply_identification(out_dir, data, db, cfg)
    T.save(out_dir, data)
    named = [f"{s}={m['name']}" for s, m in data["speakers"].items() if m.get("name")]
    print(f"✔ 完成：{out_dir}\n  说话人 {len(data['speakers'])} 位；自动识别：{', '.join(named) or '无'}")
    return out_dir