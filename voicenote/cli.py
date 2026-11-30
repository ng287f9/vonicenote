import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np

from . import transcript as T
from .audio import play_clip
from .config import CONFIG_PATH, load_config
from .voiceprint import VoiceDB, calibrate


def _dirs(cfg, target, all_=False):
    root = Path(cfg["output_dir"])
    if all_:
        return sorted(p for p in root.iterdir() if (p / "transcript.json").exists()) if root.exists() else []
    if target in (None, "last"):
        ds = sorted((p for p in root.iterdir() if (p / "transcript.json").exists()),
                    key=lambda p: (p / "transcript.json").stat().st_mtime) if root.exists() else []
        if not ds:
            raise SystemExit("还没有任何转写结果")
        return [ds[-1]]
    p = Path(target).expanduser()
    if not (p / "transcript.json").exists():
        cand = [d for d in root.glob(f"*{target}*") if (d / "transcript.json").exists()]
        if len(cand) != 1:
            raise SystemExit(f"找不到转写结果：{target}")
        p = cand[0]
    return [p]


def _assign(out_dir: Path, data: dict, spk: str, name: str, db: VoiceDB):
    npz = out_dir / "embeddings.npz"
    clusters = dict(np.load(npz)) if npz.exists() else {}
    if spk in clusters:
        db.add(name, clusters[spk], data["embedding_model"], str(Path(out_dir).resolve()), spk)
    else:
        print(f"  ⚠️ {spk} 没有声纹数据（发言太短），只修改名字，不存入声纹库")
    m = data["speakers"].setdefault(spk, {})
    m.clear()
    m.update(name=name, confirmed=True)


def cmd_transcribe(cfg, a):
    from .pipeline import process
    for f in a.files:
        out = process(f, cfg, backend=a.backend, language=a.language, num_speakers=a.speakers,
                      min_speakers=a.min_speakers, max_speakers=a.max_speakers)
        if a.label:
            _label_interactive(cfg, out)


def _label_interactive(cfg, out_dir: Path):
    db = VoiceDB(cfg["db_path"])
    data = T.load(out_dir)
    known = [r[0] for r in db.people()]
    print(f"\n=== 标记说话人：{out_dir.name}")
    if known:
        print("声纹库已有：" + "、".join(known))
    print("操作：输入姓名=标记/纠正 · 回车=确认自动结果(或跳过) · p=播放片段 · -=跳过 · q=保存并退出\n")
    for spk in sorted(data["speakers"], key=lambda s: int(s[1:])):
        utts = sorted((u for u in data["utterances"] if u["speaker"] == spk),
                      key=lambda u: u["end"] - u["start"], reverse=True)
        total = sum(u["end"] - u["start"] for u in utts)
        print(f"[{spk}] {T.display_name(data, spk)}（{T.speaker_status(data, spk)}），共发言 {total:.0f} 秒")
        for u in utts[:3]:
            print(f"    [{T.fmt_ts(u['start'])}] {u['text'][:90]}")
        clip_i = 0
        while True:
            ans = input("  > ").strip()
            if ans == "p":
                if utts:
                    u = utts[clip_i % len(utts)]
                    clip_i += 1
                    play_clip(data["source"], u["start"], u["end"])
                continue
            if ans == "q":
                T.save(out_dir, data)
                print("已保存。")
                return
            if ans == "-":
                break
            if ans == "":
                m = data["speakers"][spk]
                if m.get("name") and not m.get("confirmed"):
                    _assign(out_dir, data, spk, m["name"], db)
                    print(f"  ✔ 已确认为 {m['name']}（声纹库已加强）")
                break
            _assign(out_dir, data, spk, ans, db)
            print(f"  ✔ {spk} → {ans}（已存入声纹库）")
            break
    T.save(out_dir, data)
    print(f"已保存：{out_dir / 'transcript.md'}")


def cmd_label(cfg, a):
    out_dir = _dirs(cfg, a.target)[0]
    if a.speaker and a.name:
        db = VoiceDB(cfg["db_path"])
        data = T.load(out_dir)
        spk = a.speaker.upper() if a.speaker.upper().startswith("S") else f"S{a.speaker}"
        if spk not in data["speakers"]:
            raise SystemExit(f"没有说话人 {spk}，可选：{', '.join(data['speakers'])}")
        _assign(out_dir, data, spk, a.name, db)
        T.save(out_dir, data)
        print(f"✔ {spk} → {a.name}")
    else:
        _label_interactive(cfg, out_dir)


def cmd_reidentify(cfg, a):
    from .pipeline import apply_identification
    db = VoiceDB(cfg["db_path"])
    for d in _dirs(cfg, a.target, a.all):
        data = apply_identification(d, T.load(d), db, cfg)
        T.save(d, data)
        named = [f"{s}={m['name']}" for s, m in data["speakers"].items() if m.get("name")]
        print(f"{d.name}: {', '.join(named) or '无匹配'}")


def cmd_people(cfg, a):
    db = VoiceDB(cfg["db_path"])
    if a.action in ("rename", "merge"):
        if len(a.args) != 2:
            raise SystemExit(f"用法：voicenote people {a.action} 旧名 新名")
        old, new = a.args[0], a.args[1]
        if old == new:
            raise SystemExit("ℹ️ 新旧名字相同，无需操作")
        db.rename(old, new) if a.action == "rename" else db.merge(old, new)
        for d in _dirs(cfg, None, all_=True):  # 同步修改已有转写稿里的名字
            data = T.load(d)
            hit = [m for m in data["speakers"].values() if m.get("name") == old]
            for m in hit:
                m["name"] = new
            if hit:
                T.save(d, data)
    elif a.action == "delete":
        if len(a.args) != 1:
            raise SystemExit("用法：voicenote people delete 姓名")
        db.delete(a.args[0])
    rows = db.people()
    print(f"声纹库（阈值 {db.threshold(cfg):.3f}）：")
    for name, n, groups in rows:
        print(f"  {name:<20} 声纹片段 {n:>4}   来自 {groups} 段录音")
    if not rows:
        print("  （空）先用 voicenote label 标记说话人")


def cmd_calibrate(cfg, a):
    db = VoiceDB(cfg["db_path"])
    r = calibrate(db.rows(cfg["embedding_model"]))
    if r is None:
        raise SystemExit("数据还不够：至少需要 2 个人，且至少 1 人在 2 段以上录音中被标记过")
    print(f"同一人得分：{r['same_person'][0]} 次，平均 {r['same_person'][1]:.3f}，最低 {r['same_person'][2]:.3f}")
    print(f"不同人得分：{r['different_person'][0]} 次，平均 {r['different_person'][1]:.3f}，最高 {r['different_person'][2]:.3f}")
    print(f"建议阈值：{r['threshold']}（平衡准确率 {r['balanced_accuracy']:.1%}）")
    if not a.dry_run:
        db.set_meta("threshold", r["threshold"])
        print("✔ 已保存。可运行 voicenote reidentify --all 用新阈值重新识别旧录音")


def cmd_sync(cfg, a):
    from .sync import SyncError, pending, sync
    try:
        if a.dry_run:
            todo, syncing = pending(cfg, a.include_existing)
            print(f"待处理 {len(todo)} 条：" + "".join(f"\n  {p.name}" for p in todo))
            if syncing:
                print(f"仍在同步 {len(syncing)} 条（稍后再运行）")
            return
        r = sync(cfg, backend=a.backend, language=a.language, include_existing=a.include_existing, limit=a.limit)
    except SyncError as e:
        raise SystemExit(f"ℹ️ {e}")
    print(f"\n完成 {len(r['processed'])} 条，失败 {len(r['failed'])} 条，仍在同步 {len(r['still_syncing'])} 条")
    if r["processed"] and a.label:
        for d in r["processed"]:
            _label_interactive(cfg, Path(d))


def cmd_mine(cfg, a):
    from .speech import my_speech
    d = _dirs(cfg, a.target)[0]
    data = T.load(d)
    items = my_speech(data, a.name or cfg["self_name"], with_context=not a.no_context)
    if not items:
        raise SystemExit(f"没有被标记为 {a.name or cfg['self_name']} 的说话人，先运行 voicenote label")
    for it in items:
        if "context" in it:
            print(f"    （{it['context'][:100]}）")
        print(f"[{it['time']}] {it['text']}")


def cmd_export_audio(cfg, a):
    from .speech import export_speaker_audio
    d = _dirs(cfg, a.target)[0]
    m = export_speaker_audio(d, T.load(d), a.name or cfg["self_name"])
    print(f"导出 {len(m['segments'])} 段 → {Path(m['merged']).parent}")


def cmd_pronounce(cfg, a):
    from .pronunciation import NotConfigured, assess_speaker
    d = _dirs(cfg, a.target)[0]
    try:
        r = assess_speaker(d, T.load(d), a.name or cfg["self_name"], cfg, a.language)
    except NotConfigured as e:
        raise SystemExit(f"ℹ️ {e}")
    print(json.dumps(r["overall"], ensure_ascii=False))
    for i in r["issues"][:10]:
        print(f"  {i['word']}: {i['count']} 次，平均 {i['avg_accuracy']}")


def cmd_mcp(cfg, a):
    from .mcp_server import main as run
    run()


def cmd_doctor(cfg, a):
    from .sync import find_memo_dir as find_watch_dir
    ok = lambda b: "✅" if b else "❌"
    print(f"配置文件：{CONFIG_PATH} {ok(CONFIG_PATH.exists())}")
    print(f"ffmpeg：{ok(shutil.which('ffmpeg'))}")
    for mod in ("faster_whisper", "pyannote.audio", "torch"):
        try:
            __import__(mod)
            print(f"{mod}：✅")
        except Exception as e:
            print(f"{mod}：❌ {e}")
    print(f"HF token：{ok(cfg.get('hf_token'))}   AssemblyAI key：{ok(cfg.get('assemblyai_api_key'))}   "
          f"Deepgram key：{ok(cfg.get('deepgram_api_key'))}")
    d = find_watch_dir(cfg)
    readable = False
    if d:
        try:
            list(d.iterdir())
            readable = True
        except PermissionError:
            pass
    print(f"语音备忘录文件夹：{d or '未找到'} {ok(readable)}"
          + ("" if readable else "（需要给终端“完全磁盘访问权限”）"))
    print(f"默认后端：{cfg['backend']}   语言：{cfg['language']}   我的名字：{cfg['self_name']}")
    print(f"输出目录：{cfg['output_dir']}")
    print(f"声纹库：{cfg['db_path']}")
    print(f"发音评测：{cfg.get('pronunciation_provider', 'none')}")
    try:
        __import__("mcp")
        print("mcp：✅")
    except Exception as e:
        print(f"mcp：❌ {e}")
    print(f"\nDSH 配置 MCP 时使用的命令：\n  {sys.executable} -m voicenote.mcp_server")


def main(argv=None):
    cfg = load_config()
    ap = argparse.ArgumentParser(prog="voicenote", description="录音转写 + 说话人区分 + 声纹识别")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("-b", "--backend", choices=["local", "assemblyai", "deepgram"])
        p.add_argument("-l", "--language", help="auto / en / zh / multi(仅 deepgram) …")

    p = sub.add_parser("transcribe", help="转写一个或多个音频文件")
    p.add_argument("files", nargs="+")
    common(p)
    p.add_argument("-n", "--speakers", type=int, help="已知说话人数（能明显提高准确率）")
    p.add_argument("--min-speakers", type=int)
    p.add_argument("--max-speakers", type=int)
    p.add_argument("--label", action="store_true", help="转写完立即交互式标记说话人")
    p.set_defaults(fn=cmd_transcribe)

    p = sub.add_parser("sync", help="处理语音备忘录里的新录音（处理完即退出）")
    common(p)
    p.add_argument("--include-existing", action="store_true", help="首次运行时也处理已有的旧录音")
    p.add_argument("--limit", type=int, help="本次最多处理几条")
    p.add_argument("--dry-run", action="store_true", help="只列出待处理文件")
    p.add_argument("--label", action="store_true", help="处理完立即标记说话人")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("label", help="标记/纠正说话人（会存入声纹库）")
    p.add_argument("target", nargs="?", default="last", help="转写目录（默认最近一次）")
    p.add_argument("speaker", nargs="?", help="如 S1")
    p.add_argument("name", nargs="?", help="姓名")
    p.set_defaults(fn=cmd_label)

    p = sub.add_parser("reidentify", help="用最新声纹库重新识别（不会改动已确认的）")
    p.add_argument("target", nargs="?", default="last")
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_reidentify)

    p = sub.add_parser("people", help="查看/改名/合并/删除声纹库中的人")
    p.add_argument("action", nargs="?", choices=["list", "rename", "merge", "delete"], default="list")
    p.add_argument("args", nargs="*")
    p.set_defaults(fn=cmd_people)

    p = sub.add_parser("calibrate", help="根据你的标记自动调整识别阈值")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_calibrate)

    p = sub.add_parser("mine", help="只看我的发言（默认 self_name）")
    p.add_argument("target", nargs="?", default="last")
    p.add_argument("--name")
    p.add_argument("--no-context", action="store_true")
    p.set_defaults(fn=cmd_mine)

    p = sub.add_parser("export-audio", help="导出某人的发言音频片段")
    p.add_argument("target", nargs="?", default="last")
    p.add_argument("--name")
    p.set_defaults(fn=cmd_export_audio)

    p = sub.add_parser("pronounce", help="发音/口音评测（预留接口）")
    p.add_argument("target", nargs="?", default="last")
    p.add_argument("--name")
    p.add_argument("-l", "--language")
    p.set_defaults(fn=cmd_pronounce)

    p = sub.add_parser("mcp", help="以 MCP 服务方式运行（供 DeepSeek Harness 调用）")
    p.set_defaults(fn=cmd_mcp)

    p = sub.add_parser("doctor", help="检查安装和配置")
    p.set_defaults(fn=cmd_doctor)

    a = ap.parse_args(argv)
    try:
        a.fn(cfg, a)
    except KeyboardInterrupt:
        print("\n已退出")
        sys.exit(130)


if __name__ == "__main__":
    main()