"""一条录音的完整处理流程：转写 → 说话人区分 → 套用学到的词条 → 声纹提取 → 按声纹库自动识别"""
import datetime
import shutil
import tempfile
from pathlib import Path

import numpy as np

from . import hardware, learning, llm, proofread, tidy
from . import transcript as T
from .audio import SR, load_wav, to_playback, to_wav
from .backends import transcribe_assemblyai, transcribe_deepgram, transcribe_local
from .library import find_transcript_dir, rec_id_for, resolve_source, source_reference
from .voiceprint import VoiceDB, identify

_EMBEDDER = {}  # (model, device) -> Embedder（配置变化时正确失效）


def get_embedder(cfg):
    key = (cfg["embedding_model"], hardware.resolve_device(cfg))
    if key not in _EMBEDDER:
        from .voiceprint import Embedder
        _EMBEDDER[key] = Embedder(cfg)
    return _EMBEDDER[key]


def recorded_device(cfg, backend: str, run_info: dict) -> str:
    """写进转写稿的设备：**实际**用的，不是配置里想用的。

    显卡转写失败退回 CPU 时记 cpu；云端引擎不在本机算，记 "-"。任务耗时历史（预计用时）按它分类，
    记成请求的设备，一次降级就会把“显卡很快”的历史搅乱。"""
    if backend != "local":
        return "-"
    return run_info.get("device") or hardware.whisper_device(cfg)


def report_run_info(run_info: dict, progress) -> None:
    """转写时发生了降级就说出来。消息以“⚠”开头：界面的日志里会记成报错，用户才不会只看到“变慢了”或“没分人”"""
    if run_info.get("fell_back"):
        progress(f"⚠ 显卡转写没用上，这条改用 CPU（会慢很多）：{run_info['fell_back']}")
    if run_info.get("diarization") == "unavailable":
        progress(f"⚠ 说话人分离没用上，这条不区分说话人（文字照常转写）：{run_info.get('diarization_error', '')}")


def out_dir_for(src: Path, cfg) -> Path:
    """同一个录音文件永远对应同一个目录（和修改时间无关），重新转写不会产生重复记录"""
    rid = rec_id_for(src, cfg)
    existing = find_transcript_dir(cfg, rid)
    if existing:
        return existing
    mtime = datetime.datetime.fromtimestamp(src.stat().st_mtime)
    return Path(cfg["output_dir"]) / f"{mtime:%Y-%m-%d_%H%M}_{T.sanitize_name(src.stem)[:40]}_{rid}"


def apply_identification(out_dir: Path, data: dict, db: VoiceDB, cfg, clusters=None) -> dict:
    """用声纹库给未确认的说话人自动命名（已人工确认的不动）。
    clusters 不传时读 out_dir 里存的 embeddings.npz；重新识别时传入刚按现有句子算出的声纹。"""
    if clusters is None:
        npz = out_dir / "embeddings.npz"
        if not npz.exists():
            return data
        with np.load(npz) as z:
            clusters = {k: z[k] for k in z.files}
    # 被合并掉的说话人不能因为声纹文件里还有它而“复活”
    clusters = {k: v for k, v in clusters.items()
                if k in data["speakers"] and not data["speakers"][k].get("confirmed")}
    confirmed_names = {m["name"] for m in data["speakers"].values() if m.get("confirmed") and m.get("name")}
    profiles = {n: v for n, v in db.profiles(data["embedding_model"], exclude_source=source_reference(out_dir, cfg)).items()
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


def _audio_source(out_dir: Path, data: dict, cfg=None) -> Path:
    src = next((c for c in (resolve_source(data.get("source", ""), cfg), Path(out_dir) / data.get("audio", "audio.m4a")) if c.is_file()), None)
    if src is None:
        raise FileNotFoundError("找不到这条录音的音频（原文件和播放副本都已经不在了），没法提取声纹")
    return src


def sentence_scores(out_dir: Path, data: dict, cfg, locked: set, progress=print) -> dict:
    """逐句算声纹，并和“已校对的句子”各自的声纹比较。

    locked: 已校对发言人的句子序号。它们按各自的说话人（当前标注）组成参照；
    目标句 = 其余句子里，当前说话人至少有一句参照的（没有参照的人，比如后来才出现的第三个人，不动）。
    返回 {"scores": {句子序号: {说话人: 相似度}}, "short": 太短没法判断的序号, "refs": {说话人: 参照句数}}"""
    import numpy as np
    from .sentence_id import MIN_SECONDS
    from .voiceprint import score
    utts = data["utterances"]
    src = _audio_source(out_dir, data, cfg)
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "audio.wav"
        progress("转码音频…")
        to_wav(src, wav_path)
        wav = load_wav(wav_path)
        embedder = get_embedder(cfg)
        embs, short = {}, set()
        for n, (i, u) in enumerate(enumerate(utts)):
            if u["end"] - u["start"] < MIN_SECONDS:
                short.add(i)
                continue
            if n % 20 == 0:
                progress(f"提取每一句的声纹…（{n}/{len(utts)}）")
            seg = wav[int(u["start"] * SR):int(min(u["end"], u["start"] + 10.0) * SR)]   # 太长的句子只取前 10 秒
            v = embedder.embed(seg)
            if np.all(np.isfinite(v)):
                embs[i] = v
            else:
                short.add(i)
    refs = {}
    for i in locked:
        if i in embs:
            refs.setdefault(utts[i]["speaker"], []).append(embs[i])
    ref_mat = {spk: np.stack(v) for spk, v in refs.items()}
    scores = {}
    for i, u in enumerate(utts):
        if i in locked or i in short or u["speaker"] not in ref_mat:
            continue
        scores[i] = {spk: float(score(np.stack([embs[i]]), mat)) for spk, mat in ref_mat.items()}
    return {"scores": scores, "short": short, "refs": {spk: len(v) for spk, v in ref_mat.items()}}


def reidentify_current(out_dir: Path, data: dict, cfg, progress=print) -> dict:
    """按“现在”的句子（校对、合并、拆分、改人之后）重新提取声纹，并重新识别说话人。

    只做计算，不写任何文件、不改 data：文字、时间、断句、谁说了哪一句都不变。
    返回计划 plan，由 apply_reidentification 落实：
      speakers   新的说话人信息（只有“未确认”的说话人的自动识别结果会变，已确认的名字不动）
      clusters   每位说话人新的声纹
      refresh    已确认的说话人：用新声纹替换声纹库里这条录音的旧声纹（纠正之前标错句子留下的污染）
      changes    自动识别结果的变化
      warnings   已确认的名字，但声纹和声纹库里同名的人不太像"""
    import copy
    from .voiceprint import extract_cluster_embeddings, score
    out_dir = Path(out_dir)
    src = _audio_source(out_dir, data, cfg)
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "audio.wav"
        progress("转码音频…")
        to_wav(src, wav_path)
        wav = load_wav(wav_path)
        progress("按现在的句子重新提取声纹…")
        clusters = extract_cluster_embeddings(get_embedder(cfg), wav, data["utterances"])
    if not clusters:
        raise ValueError("没有足够长的发言，提取不出声纹")
    model = cfg["embedding_model"]
    key = source_reference(out_dir, cfg)
    probe = {"speakers": copy.deepcopy(data["speakers"]), "embedding_model": model}
    with VoiceDB(cfg["db_path"]) as db:     # Windows 上没关的连接会一直占着 db 文件：用完就关
        apply_identification(out_dir, probe, db, cfg, clusters=clusters)
        profiles = db.profiles(model, exclude_source=key)
        threshold = db.threshold(cfg)
    changes = []
    for spk, new in probe["speakers"].items():
        old = data["speakers"].get(spk, {})
        if new.get("confirmed"):
            continue
        if (old.get("name"), old.get("suggestion")) != (new.get("name"), new.get("suggestion")):
            changes.append({"speaker": spk, "from": old.get("name") or old.get("suggestion"),
                            "to": new.get("name"), "suggestion": new.get("suggestion"),
                            "score": new.get("score", new.get("suggestion_score"))})
    refresh, warnings = {}, []
    for spk, meta in data["speakers"].items():
        if meta.get("confirmed") and meta.get("name") and spk in clusters:
            refresh[spk] = meta["name"]
            if meta["name"] in profiles:
                sc = score(clusters[spk], profiles[meta["name"]])
                warnings.append({"speaker": spk, "name": meta["name"], "score": round(sc, 3), "ok": sc >= threshold})
    return {"speakers": probe["speakers"], "model": model, "clusters": clusters, "refresh": refresh,
            "changes": changes, "warnings": warnings}


def apply_reidentification(out_dir: Path, plan: dict, cfg) -> None:
    """落实 reidentify_current 的计划：更新声纹库里已确认说话人的声纹，并保存新的 embeddings.npz"""
    out_dir = Path(out_dir)
    key = source_reference(out_dir, cfg)
    with VoiceDB(cfg["db_path"]) as db:
        for spk, name in plan["refresh"].items():
            db.add(name, plan["clusters"][spk], plan["model"], key, spk)
    npz = out_dir / "embeddings.npz"
    if npz.exists() and not (out_dir / "embeddings.npz.bak").exists():
        shutil.copy2(npz, out_dir / "embeddings.npz.bak")   # 转写当时的声纹留一份
    np.savez(npz, **plan["clusters"])


BACKUP_FILES = ("transcript.json", "transcript.md", "transcript.txt", "embeddings.npz", "embeddings.npz.bak", "notes.json")


def backup_previous(out_dir: Path):
    """重新转写前，把这个目录里会被覆盖的东西复制到 backups/<时间>/（每次一份，永不覆盖）。没有旧内容返回 None"""
    out_dir = Path(out_dir)
    files = [out_dir / n for n in BACKUP_FILES if (out_dir / n).is_file()]
    files += [p for p in out_dir.glob("*.md") if p.name != "transcript.md"] + list(out_dir.glob("*.refs.json"))
    if not (out_dir / "transcript.json").is_file():
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest, n = out_dir / "backups" / stamp, 1
    while dest.exists():
        n += 1
        dest = out_dir / "backups" / f"{stamp}-{n}"
    dest.mkdir(parents=True)
    for f in files:
        shutil.copy2(f, dest / f.name)
    if (out_dir / "history").is_dir():
        shutil.copytree(out_dir / "history", dest / "history")
    return dest


def process(src, cfg, backend=None, language=None, num_speakers=None, min_speakers=None,
            max_speakers=None, title=None, recorded=None, progress=print) -> Path:
    """转写一条录音。progress(str) 收到当前阶段的说明（界面用它显示进度）。
    如果这条录音之前转写过，旧的转写稿（含你的修改）、声纹、撤销记录会先整份备份到 backups/<时间>/，不会被覆盖。"""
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
        run_info = {}           # 本地转写会写进来：实际用了什么设备、有没有降级（见 backends.transcribe_local）
        if backend == "local":
            utts, lang = transcribe_local(wav_path, wav, cfg, language, num_speakers, min_speakers, max_speakers,
                                          initial_prompt=learning.initial_prompt(cfg) or None, run_info=run_info)
            report_run_info(run_info, progress)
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
        T.ensure_ids({"utterances": utts})
        if cfg.get("llm_tidy", True) and cfg.get("llm_api_key"):
            try:   # 去掉语气词、停顿和重复，加标点并按标点断句（只删不改，程序会检查）
                left = []
                utts, st = tidy.apply(utts, tidy.run(llm.review_cfg(cfg), utts, progress=lambda m, *_: progress(m), failures=left))
                T.ensure_ids({"utterances": utts})
                if st["changed"]:
                    progress(f"大模型整理了 {st['changed']} 句：多断出 {st['split']} 句，整句删掉 {st['removed']} 句")
                if left:
                    progress(f"⚠ 大模型整理口语时接口出错，{len(left)} 句没整理（之后可以点「AI 核对」补上）")
            except Exception as e:
                progress(f"⚠️ 大模型整理口语失败（不影响转写）：{e}")
        if cfg.get("llm_proofread", True) and cfg.get("llm_api_key"):
            try:   # 再让大模型按你以前的修改记录核对一遍（举一反三，比如把“迪斯G”认成 DSG）；失败不影响转写
                left = []
                fixes = proofread.run(llm.review_cfg(cfg), utts, progress=lambda m, *_: progress(m), failures=left)
                n = proofread.apply(utts, fixes)
                if n:
                    progress(f"大模型按学习记录修正了 {n} 句")
                if left:
                    progress(f"⚠ 大模型核对时接口出错，{len(left)} 句没核对（之后可以点「AI 核对」补上）")
            except Exception as e:
                progress(f"⚠️ 大模型核对失败（不影响转写）：{e}")
        if recorded is None:
            recorded = datetime.datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec="seconds")
        data = {
            "title": title or src.stem, "source": source_reference(src, cfg), "rec_id": rec_id_for(src, cfg),
            "backend": backend, "language": lang, "languages": T.detect_languages(utts), "recorded": recorded, "rev": 0,
            "device": recorded_device(cfg, backend, run_info),
            "whisper_device": run_info.get("device", "-"),
            "duration": round(len(wav) / SR, 2), "created": datetime.datetime.now().isoformat(timespec="seconds"),
            "embedding_model": cfg["embedding_model"], "utterances": utts,
            "speakers": {s: {} for s in dict.fromkeys(u["speaker"] for u in utts)},
        }
        T.ensure_ids(data)
        out_dir.mkdir(parents=True, exist_ok=True)
        saved = backup_previous(out_dir)   # 下面会覆盖 embeddings.npz 和 transcript.json：先把以前的整份留底
        if saved:
            progress(f"这条录音以前转写过：原来的转写稿和你的修改已备份到 {saved.relative_to(out_dir)}")

        progress("提取声纹…")
        try:
            from .voiceprint import extract_cluster_embeddings
            clusters = extract_cluster_embeddings(get_embedder(cfg), wav, utts)
            np.savez(out_dir / "embeddings.npz", **clusters)
        except Exception as e:  # 声纹失败不影响转写结果
            progress(f"⚠️ 声纹提取失败（不影响转写）：{e}")

    progress("识别说话人…")
    with VoiceDB(cfg["db_path"]) as db:
        data = apply_identification(out_dir, data, db, cfg)

    shutil.rmtree(out_dir / "history", ignore_errors=True)  # 重新转写之后，旧的撤销记录对不上了（已在 backups/ 里留底）
    try:  # 网页播放用的小体积副本
        to_playback(src, out_dir / "audio.m4a")
        data["audio"] = "audio.m4a"
    except Exception as e:
        progress(f"⚠️ 未能生成播放副本：{e}")
    T.save(out_dir, data)
    named = [f"{s}={m['name']}" for s, m in data["speakers"].items() if m.get("name")]
    progress(f"✔ 完成：说话人 {len(data['speakers'])} 位；自动识别：{', '.join(named) or '无'}")
    return out_dir
