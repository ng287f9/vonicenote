#!/usr/bin/env python3
"""实时转录阶段 2 的验收工具：把一段已有的录音按 **真实速度** 喂给**真正的**识别进程，量出字延迟、跳过、错误率和内存。

用法（在项目 venv 里）：
  .venv/bin/python tools/realtime/live_sim.py --transcript 0720_20261201 --minutes 10
  .venv/bin/python tools/realtime/live_sim.py --audio /path/to/file.m4a --seconds 120 --model mlx-community/whisper-small-mlx
  .venv/bin/python tools/realtime/live_sim.py --say 3          # 用 macOS 的 say 合成一段已知文字（循环 3 遍）：参考文字是确定的，错误率才可信

--transcript：转写稿目录名里的一段文字（唯一匹配）；用它的 audio.m4a 当音频，用转写稿里的文字当参考算错误率。
--audio：直接给音频文件（没有参考，只量延迟）。
--say N：用 macOS 的 say（Tingting）把一段已知的中文讲话稿合成音频，重复 N 遍，每遍之间停顿几秒：参考文字和音频严格对应，错误率可信。
（已有的转写稿不能用来算绝对错误率：它经过人工校对和大模型整理，而且时间轴和 audio.m4a 不一定对得齐；
  2026-12-02 实测同一段 120 秒整段一次识别，对着转写稿也有 27% 的“错误率”。所以 --transcript 只用来比较不同设置。）
做法：在临时目录里建一个“正在录音”的会话（meta.json、mic.pcm），启动 python -m voicenote.live_worker，
每 0.1 秒往 mic.pcm 里追加 0.1 秒的音频（1 倍速）；盯着 text.jsonl，记下每一行第一次出现的时刻。
延迟 = 看到这行文字的时刻 − 这段话在音频里说完的时刻（真实使用时就是“说完之后多久能看到字”）。
全程只读你的转写稿和录音；写的都是临时目录。
"""
import argparse
import json
import math
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools" / "realtime"))
RATE = 16000


# ---------------------------------------------------------------- 纯函数（有单元测试）
def percentile(xs, p):
    """线性插值的分位数。空列表返回 None"""
    if not xs:
        return None
    xs = sorted(xs)
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def latencies(lines, seen, t0, pad=0.2):
    """lines：text.jsonl 里的行；seen：{行号: 看到这行的时刻}；t0：开始喂音频的时刻（音频第 0 秒）。
    一段话在音频里“说完”的时刻 = t0 + (end − pad)（切段时给终点加了 pad 秒余量）。跳过的行不算延迟。"""
    values, skipped, skipped_s, unseen = [], 0, 0.0, 0
    for x in lines:
        if x.get("skipped"):
            skipped += 1
            skipped_s += x["end"] - x["start"]
            continue
        if x["i"] not in seen:
            unseen += 1
            continue
        values.append(max(0.0, seen[x["i"]] - (t0 + x["end"] - pad)))
    return {"n": len(values), "values": values, "skipped": skipped, "skipped_seconds": skipped_s, "unseen": unseen}


def text_of(lines):
    return " ".join(x["text"] for x in lines if x.get("text"))


# ---------------------------------------------------------------- 真实运行
def load_pcm(src, start, seconds):
    out = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", str(start), "-t", str(seconds), "-i", str(src), "-ac", "1", "-ar", str(RATE),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return out[: len(out) // 2 * 2]


SPEECH = ("今天我们来讨论一下下个季度的项目计划。首先是进度方面，目前飞行测试已经完成了百分之六十，剩下的部分需要等天气好转以后才能继续。"
          "其次是预算问题，供应商给出的报价比去年高了大约百分之十五，我们需要和采购部门再谈一次。"
          "第三是人员安排，测试工程师下周会到位，但是数据分析的同事还要再等两周。"
          "最后是风险，主要有三个：第一，许可证的审批时间不确定，可能需要两到四周；第二，天气窗口有限，一旦错过就要等到下个月；第三，关键部件的交付可能延迟。")


def synth_say(times):
    """合成 times 遍讲话稿，每遍之间停 4 秒。返回 (16 kHz 单声道 16 位 PCM, 参考文字)"""
    td = Path(tempfile.mkdtemp(prefix="vn-say-"))
    aiff = td / "s.aiff"
    subprocess.run(["say", "-v", "Tingting", "-r", "190", "-o", str(aiff), SPEECH], check=True)
    one = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(aiff), "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    gap = b"\x00\x00" * (RATE * 4)
    return (one + gap) * times, SPEECH * times


def rss_mb(pid):
    p = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True)
    try:
        return int(p.stdout.strip()) / 1024
    except ValueError:
        return 0.0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--transcript")
    g.add_argument("--audio")
    g.add_argument("--say", type=int, metavar="N")
    ap.add_argument("--start", type=float, default=0, help="从音频第几秒开始（默认 0）")
    ap.add_argument("--seconds", type=float, default=0, help="喂多长（秒）")
    ap.add_argument("--minutes", type=float, default=0, help="喂多长（分钟）；默认 5 分钟")
    ap.add_argument("--model", default="")
    ap.add_argument("--language", default="auto")
    ap.add_argument("--max-segment", type=float, default=10, help="一段话最长切多少秒（默认 10）")
    ap.add_argument("--speed", type=float, default=1.0, help="喂音频的倍速（默认 1，真实速度；调大是压力测试）")
    ap.add_argument("--root", default=str(Path("~/VoiceNotes/transcripts").expanduser()))
    a = ap.parse_args(argv)
    dur = a.seconds or (a.minutes * 60 if a.minutes else 300)

    ref_lines = None
    if a.transcript:
        import bench_live as b
        d = b.find_transcript(Path(a.root), a.transcript)
        src = d / "audio.m4a"
        data = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
        ref_lines = [u for u in data["utterances"] if u["start"] >= a.start and u["end"] <= a.start + dur]
        print(f"音频：{d.name}  取 {a.start:.0f}–{a.start + dur:.0f} 秒，参考句子 {len(ref_lines)} 句")
    elif a.say:
        pcm, ref_text = synth_say(a.say)
        ref_lines = [{"text": ref_text}]
        src = None
        print(f"合成 {len(pcm) / 2 / RATE:.0f} 秒的已知文字（{a.say} 遍）")
    else:
        src = Path(a.audio)
    if a.say:
        dur = len(pcm) / 2 / RATE
    else:
        pcm = load_pcm(src, a.start, dur)
    dur = len(pcm) / 2 / RATE
    print(f"喂 {dur:.0f} 秒音频，{a.speed:g} 倍速（约 {dur / a.speed / 60:.1f} 分钟）；模型 {a.model or '默认'}")

    tmp = Path(tempfile.mkdtemp(prefix="vn-livesim-"))
    sdir = tmp / "live" / "20261202-120000-0000"
    sdir.mkdir(parents=True)
    now = time.time()
    meta = {"sid": sdir.name, "title": "sim", "state": "recording", "language": a.language, "started_wall": now,
            "server_pid": os.getpid(),
            "sources": {"mic": {"first_data": time.monotonic(), "first_data_wall": now, "exit": None}}}
    (sdir / "meta.json").write_text(json.dumps(meta))
    (sdir / "mic.pcm").write_bytes(b"")
    cfgp = tmp / "config.json"
    conf = {"live_dir": str(tmp / "live"), "learning_dir": str(tmp / "learning"), "log_dir": str(tmp / "logs"),
            "language": a.language, "live_model": a.model or "mlx-community/whisper-large-v3-turbo",
            "live_max_segment": a.max_segment}
    cfgp.write_text(json.dumps(conf))
    log = open(tmp / "worker.log", "wb")
    t_launch = time.time()
    worker = subprocess.Popen([str(ROOT / ".venv" / "bin" / "python"), "-m", "voicenote.live_worker", str(sdir), "--config", str(cfgp)],
                              cwd=ROOT, stdout=log, stderr=log, start_new_session=True)
    # 等识别进程把模型加载好（心跳出现）再开始计时：真实使用时识别进程在录音开始后几秒内就绪
    for _ in range(300):
        if (sdir / "worker.json").exists() or worker.poll() is not None:
            break
        time.sleep(0.1)
    if worker.poll() is not None:
        print("识别进程起不来：", (tmp / "worker.log").read_text(errors="replace")[-600:])
        return 2
    print(f"识别进程就绪（加载 {time.time() - t_launch:.1f}s）")

    seen, lines_read, peak_mb = {}, 0, 0.0
    step = int(RATE * 0.1) * 2
    t0 = time.time()
    off = 0
    last_print = 0
    while off < len(pcm) or time.time() - t0 < dur / a.speed + 40:
        now_t = time.time()
        target = min(len(pcm), int((now_t - t0) * a.speed * RATE) * 2) // 2 * 2
        if target > off:
            with open(sdir / "mic.pcm", "ab") as f:
                f.write(pcm[off:target])
            off = target
        try:
            raw = (sdir / "text.jsonl").read_bytes().decode("utf-8", "replace")
        except OSError:
            raw = ""
        rows = raw.split("\n")[:-1] if raw and not raw.endswith("\n") else raw.split("\n")
        rows = [r for r in rows if r.strip()]
        for r in rows[lines_read:]:
            try:
                x = json.loads(r)
            except ValueError:
                continue
            seen[x["i"]] = now_t
        lines_read = len(rows)
        if now_t - last_print > 15:
            last_print = now_t
            peak_mb = max(peak_mb, rss_mb(worker.pid))
            print(f"  音频 {off / 2 / RATE:5.0f}s / {dur:.0f}s  文字 {lines_read} 行  识别进程内存 {rss_mb(worker.pid):.0f} MB", flush=True)
        if off >= len(pcm) and lines_read and now_t - t0 > dur / a.speed + 8 and (sdir / "worker.json").exists():
            st = json.loads((sdir / "worker.json").read_text())
            if st.get("lag", 0) == 0 and now_t - st.get("ts", 0) < 3:
                break
        if worker.poll() is not None:
            print("识别进程提前退出了：", (tmp / "worker.log").read_text(errors="replace")[-400:])
            break
        time.sleep(0.1)
    peak_mb = max(peak_mb, rss_mb(worker.pid))
    meta["state"] = "stopping"
    (sdir / "meta.json").write_text(json.dumps(meta))
    try:
        worker.wait(timeout=30)
    except subprocess.TimeoutExpired:
        worker.kill()
    ru = resource.getrusage(resource.RUSAGE_CHILDREN)

    rows = [json.loads(r) for r in (sdir / "text.jsonl").read_text(encoding="utf-8").splitlines() if r.strip()] if (sdir / "text.jsonl").exists() else []
    r = latencies(rows, seen, t0)
    st = json.loads((sdir / "worker.json").read_text()) if (sdir / "worker.json").exists() else {}
    print("\n== 结果")
    print(f"文字 {r['n']} 段，跳过 {r['skipped']} 段（{r['skipped_seconds']:.0f} 秒），没来得及看到 {r['unseen']} 段；识别出错 {st.get('errors', 0)} 次")
    if r["values"]:
        print(f"出字延迟（说完之后多久看到字）：中位数 {percentile(r['values'], 50):.1f}s，90% 分位 {percentile(r['values'], 90):.1f}s，最慢 {max(r['values']):.1f}s")
    print(f"识别进程内存峰值 {peak_mb:.0f} MB（常驻）；子进程最大常驻 {ru.ru_maxrss / 1024 / 1024:.0f} MB")
    if ref_lines is not None:
        import bench_live as b
        ref = " ".join(u["text"] for u in ref_lines)
        hyp = text_of(rows)
        covered = sum(x["end"] - x["start"] for x in rows if x.get("text"))
        print(f"和校对稿比：错误率 {b.error_rate(ref, hyp):.0%}（参考 {len(b.tokens(ref))} 个{'字' if any(chr(0x4e00) <= c <= chr(0x9fff) for c in ref) else '词'}，识别出 {len(b.tokens(hyp))} 个；"
              f"参考经过人工校对和大模型整理，只适合横向比较）")
        print("前 3 行：", [x["text"][:30] for x in rows if x.get("text")][:3])
    print(f"临时目录 {tmp}（确认后可以删除）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
