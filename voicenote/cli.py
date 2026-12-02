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


def _assign(out_dir: Path, data: dict, spk: str, name: str, db: VoiceDB, merge=None) -> bool:
    """把说话人 spk 标为 name。返回是否真的改了。

    本稿里已有同名的另一位说话人时，合并后无法再分开，所以默认拒绝；
    merge=True 表示确认合并，merge 是函数则现场询问。"""
    name = T.sanitize_name(name)  # 声纹库、转写稿用同一个规范化后的名字
    other = T.find_same_name(data, spk, name)
    if other:
        if not (merge() if callable(merge) else bool(merge)):
            print(f"  ✖ 本稿里已有说话人 {other} 叫“{T.display_name(data, other)}”（{T.speaker_status(data, other)}）。"
                  f"合并后两人的发言无法再分开，所以没有改动。")
            return False
        name = T.display_name(data, other)  # 沿用已有的写法
    npz = out_dir / "embeddings.npz"
    clusters = dict(np.load(npz)) if npz.exists() else {}
    if spk in clusters:
        db.add(name, clusters[spk], data["embedding_model"], str(Path(out_dir).resolve()), spk)
    else:
        print(f"  ⚠ {spk} 没有声纹数据（发言太短），只修改名字，不存入声纹库")
    m = data["speakers"].setdefault(spk, {})
    m.clear()
    m.update(name=name, confirmed=True)
    if other:
        keep, old = sorted((spk, other), key=T.speaker_order)
        T.merge_speakers(data, old, keep)
        print(f"  ℹ 已合并成一个“{name}”")
    return True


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
    ask = lambda: input("  已有同名的说话人，合并后无法再分开。合并吗？[y/N] ").strip().lower() == "y"
    for spk in sorted(data["speakers"], key=T.speaker_order):
        if spk not in data["speakers"]:   # 前面确认合并时被并掉了
            continue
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
                    if _assign(out_dir, data, spk, m["name"], db, merge=ask):
                        print(f"  ✔ 已确认为 {m['name']}（声纹库已加强）")
                break
            if _assign(out_dir, data, spk, ans, db, merge=ask):
                print(f"  ✔ {spk} → {ans}（已存入声纹库）")
                break
            # 没改成：留在这位说话人，让你换一个名字重新输入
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
        if not _assign(out_dir, data, spk, a.name, db, merge=a.merge):
            raise SystemExit("已取消，没有改动。确实要合并的话，加上 --merge")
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
    from . import library
    res = library.scan(cfg, download=True, mark_seen=True)
    for w in res["warnings"]:
        print(f"ℹ️ {w}")
    todo = [i for i in res["items"] if not i["transcript_id"] and i["state"] == "ready"]
    print(f"共 {len(res['items'])} 条录音，未转录 {len(todo)} 条（新增 {res['new_count']} 条）：")
    for it in todo[:30]:
        print(f"  {it['recorded'][:16].replace('T', ' ')}  {it['title']}")
    if not a.transcribe:
        print("\n要转录最新几条：voicenote sync --transcribe --limit 5；或运行 voicenote gui，在界面里勾选。")
        return
    from .pipeline import process
    for it in todo[:a.limit]:
        out = process(it["path"], cfg, backend=a.backend, language=a.language, title=it["title"],
                      recorded=it["recorded"])
        if a.label:
            _label_interactive(cfg, out)


def cmd_gui(cfg, a):
    from .gui import serve
    serve(port=a.port, open_browser=not a.no_open)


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


def doctor_live(cfg, ok):
    """实时转录需要的东西：音频设备、swiftc（编译录系统声音的小程序）、mlx-whisper（阶段 2 的实时识别）"""
    import platform
    print("—— 实时转录 ——")
    if platform.system() != "Darwin":
        print("ℹ️ 不是 macOS，没有实时转录")
        return
    from . import live_capture as lc
    try:
        devs = lc.list_audio_devices()
        print(f"音频输入设备：{ok(bool(devs))} {'、'.join(devs) or '没有读到（需要给终端“麦克风”权限？）'}")
    except lc.CaptureError as e:
        print(f"音频输入设备：❌ {e}")
    print(f"swiftc：{ok(shutil.which('swiftc'))}" + ("" if shutil.which("swiftc") else "（运行 xcode-select --install 安装）"))
    try:
        path = lc.ensure_syscapture(CONFIG_PATH.parent)
        print(f"vn-syscapture（录系统声音）：✅ {path}")
    except lc.CaptureError as e:
        print(f"vn-syscapture（录系统声音）：❌ {e}")
    print(f"caffeinate / ffprobe：{ok(shutil.which('caffeinate'))} / {ok(shutil.which('ffprobe'))}")
    try:
        __import__("mlx_whisper")
        print("mlx_whisper（实时识别，阶段 2 用）：✅")
    except Exception as e:
        print(f"mlx_whisper（实时识别，阶段 2 用）：❌ {e}（pip install -e '.[live]'）")
    print(f"实时录音目录：{cfg.get('live_dir')}")
    print("ℹ️ 系统声音和麦克风的权限算在启动 VoiceNote 的程序（通常是“终端”）头上；DSH / IDE 里直接启动的服务器没有这些权限")


def cmd_doctor(cfg, a):
    from .library import LibraryError, find_memo_dir as find_watch_dir
    ok = lambda b: "✅" if b else "❌"
    print(f"配置文件：{CONFIG_PATH} {ok(CONFIG_PATH.exists())}")
    from . import datastore
    print(f"程序目录：{datastore.program_dir()}")
    for key in datastore.DATA_KEYS:
        print(f"数据 {key}：{cfg.get(key)}")
    for w in datastore.location_warnings(cfg):
        print(f"⚠ {w}")
    print(f"ffmpeg：{ok(shutil.which('ffmpeg'))}")
    for mod in ("faster_whisper", "pyannote.audio", "torch"):
        try:
            __import__(mod)
            print(f"{mod}：✅")
        except Exception as e:
            print(f"{mod}：❌ {e}")
    print(f"HF token：{ok(cfg.get('hf_token'))}   AssemblyAI key：{ok(cfg.get('assemblyai_api_key'))}   "
          f"Deepgram key：{ok(cfg.get('deepgram_api_key'))}")
    try:
        d = find_watch_dir(cfg)
    except LibraryError as e:
        d = None
        print(f"ℹ️ {e}")
    readable = False
    if d:
        try:
            list(d.iterdir())
            readable = True
        except PermissionError:
            pass
    print(f"语音备忘录文件夹：{d or '未找到'} {ok(readable)}"
          + ("" if readable else "（需要给终端“完全磁盘访问权限”）"))
    doctor_live(cfg, ok)
    print(f"默认后端：{cfg['backend']}   语言：{cfg['language']}   我的名字：{cfg['self_name']}")
    print(f"输出目录：{cfg['output_dir']}")
    print(f"声纹库：{cfg['db_path']}")
    print(f"发音评测：{cfg.get('pronunciation_provider', 'none')}")
    print(f"摘要 / 教练大模型：{cfg.get('llm_provider')} / {cfg.get('llm_model')}  API key：{ok(cfg.get('llm_api_key'))}")
    print(f"学习记录目录：{cfg['learning_dir']}")


def main(argv=None):
    cfg = load_config()
    from . import datastore
    # 数据位置检查；程序升级后第一次启动先备份数据（见 datastore.py）
    start = datastore.on_start(cfg, log=lambda m: print(m, file=sys.stderr))
    from . import gui
    gui.STARTUP_WARNINGS[:] = start["warnings"]
    ap = argparse.ArgumentParser(prog="voicenote", description="录音转写 + 说话人区分 + 声纹识别 + 会议摘要 / 教练")
    sub = ap.add_subparsers(dest="cmd")
    ap.set_defaults(fn=cmd_gui, port=None, no_open=False)  # 不带子命令 = 打开网页界面

    p = sub.add_parser("gui", help="打开网页界面（同步录音、转录、编辑、摘要、教练）")
    p.add_argument("--port", type=int, help="端口，默认 8778")
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.set_defaults(fn=cmd_gui)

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

    p = sub.add_parser("sync", help="同步 iCloud 语音备忘录，列出未转录的录音")
    common(p)
    p.add_argument("--transcribe", action="store_true", help="转录最新的几条未转录录音")
    p.add_argument("--limit", type=int, default=5, help="--transcribe 时最多处理几条（默认 5）")
    p.add_argument("--label", action="store_true", help="处理完立即标记说话人")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("label", help="标记/纠正说话人（会存入声纹库）")
    p.add_argument("target", nargs="?", default="last", help="转写目录（默认最近一次）")
    p.add_argument("speaker", nargs="?", help="如 S1")
    p.add_argument("name", nargs="?", help="姓名")
    p.add_argument("--merge", action="store_true", help="新名字和本稿里另一位说话人相同时，确认合并成一个人")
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