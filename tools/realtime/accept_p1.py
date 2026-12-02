#!/usr/bin/env python3
"""实时转录·阶段 1 的 Mac 真机验收。必须在「终端」里运行（权限算在终端头上）：
    open -a Terminal tools/realtime/accept_p1.command
结果写到 /tmp/vn_accept_p1.txt。全程用临时配置和临时数据目录，不碰你的转写稿和上传文件夹。

会做的事（会通过扬声器播放约 3 分钟合成语音，最好别同时开会）：
  A. 线下 + 线上：麦克风和系统声音两路一起录。播放“哔”、一大段合成语音、再“哔”。量两路的起始偏移、
     漂移（和代码按“第一帧到达时间”算的对齐比），结束后检查保存的 m4a、自动转写的转写稿时长和错误率
  B. 只录麦克风、只录系统声音（各 10 秒）
  C. 服务器被 kill -9：遗留进程会不会被清掉、能不能保存已录的部分
参数：--long 分钟   额外做一次长时间录音（默认不做）
      --only-align   只做 A 里的对齐 / 漂移（不等转写，不做 B、C）
      --speakers     A 期间把默认输出临时切到“MacBook Air扬声器”（结束后切回原来的）：
                     戴耳机时麦克风听不到声音，两路没有同一个哔声可比，对齐就测不成；用扬声器放，两路才听得到同一个声音。
                     这时请保持安静，别说话、别放别的声音
      --mic 设备名   A 里用哪个麦克风（默认系统默认。如果默认是耳机，麦克风听不到扬声器的哔声，对齐就测不成：
                     这时用 --mic "MacBook Air麦克风"）
"""
import array
import http.client
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools" / "realtime"))
REPORT = Path("/tmp/vn_accept_p1.txt")
PORT = 8790
TEXT = ("今天我们来讨论一下下个季度的项目计划。首先是进度方面，目前飞行测试已经完成了百分之六十，剩下的部分需要等天气好转以后才能继续。"
        "其次是预算问题，供应商给出的报价比去年高了大约百分之十五，我们需要和采购部门再谈一次。"
        "第三是人员安排，测试工程师下周会到位，但是数据分析的同事还要再等两周。"
        "最后是风险，主要有三个：第一，许可证的审批时间不确定，可能需要两到四周；第二，天气窗口有限，一旦错过就要等到下个月；第三，关键部件的交付可能延迟。"
        "大家如果没有其他问题，我们就按照这个计划推进，下周一再同步一次进展。谢谢大家。")


class Report:
    def __init__(self):
        self.lines = []
        REPORT.write_text("", encoding="utf-8")

    def __call__(self, *a):
        line = " ".join(str(x) for x in a)
        print(line, flush=True)
        with open(REPORT, "a", encoding="utf-8") as f:
            f.write(line + "\n")


out = Report()


def api(method, path, body=None, timeout=300):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    h = {"Host": f"127.0.0.1:{PORT}"}
    if method != "GET":
        h.update({"X-Requested-With": "voicenote", "Content-Type": "application/json"})
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    raw = r.read()
    c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw


def sh(*argv, **kw):
    return subprocess.run(list(map(str, argv)), capture_output=True, text=True, **kw)


def pgrep_ours():
    p = sh("pgrep", "-fl", "avfoundation|vn-syscapture|caffeinate -d")
    return [l for l in p.stdout.splitlines() if "pgrep" not in l]


def read_pcm(path):
    a = array.array("h")
    a.frombytes(Path(path).read_bytes()[: Path(path).stat().st_size // 2 * 2])
    return a


class OutputSwitch:
    """临时切换默认输出设备，不管成败都切回去。run(args) 调 audio_dev 程序（get / set <设备名>），测试里换成假的"""

    def __init__(self, run):
        self.run = run

    from contextlib import contextmanager

    @contextmanager
    def temporarily(self, target):
        original = self.run(["get"])
        if original == target:
            yield
            return
        self.run(["set", target])                      # 切不过去就直接抛出来：函数体不会执行，什么都没改
        try:
            yield
        finally:
            try:
                self.run(["set", original])
            except Exception as e:                     # 切不回去必须说出来，而且写清楚原来是什么，用户才能手动切回去
                raise RuntimeError(f"没能把默认输出设备切回「{original}」：{e}。请到 系统设置 → 声音 → 输出 手动选回「{original}」") from e


def audio_dev_runner(tmp):
    """编译并返回调用 tools/realtime/audio_dev.swift 的函数"""
    exe = Path(tmp) / "audio_dev"
    if not exe.exists():
        r = subprocess.run(["swiftc", "-O", "-o", str(exe), str(ROOT / "tools" / "realtime" / "audio_dev.swift")], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("编译不了 audio_dev：" + r.stderr[-300:])

    def run(args):
        r = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=20)
        if r.returncode:
            raise RuntimeError((r.stdout + r.stderr).strip() or f"退出码 {r.returncode}")
        return r.stdout.strip()
    return run


def bursts(samples, rate=16000, min_gap=0.8, frac=0.25, floor=1500):
    """找一段录音里“一阵一阵的声音”：返回 [(起点秒, 终点秒)]。
    用每 10 毫秒的最大绝对值做包络；超过全程最大值的 frac 倍（并且不低于 floor）算有声音；
    两阵声音之间的静音短于 min_gap 秒就并成一阵（说话中间的小停顿不会把一句话切开）。整段都很轻 = 没听到，返回空"""
    step = rate // 100
    if len(samples) < step:
        return []
    env = [max(abs(x) for x in samples[i:i + step]) for i in range(0, len(samples) - step + 1, step)]
    peak = max(env)
    if peak < floor:
        return []
    thr = max(floor, frac * peak)
    out, start, last = [], None, None
    for k, v in enumerate(env):
        if v >= thr:
            if start is None:
                start = k
            last = k
        elif start is not None and (k - last) * step / rate >= min_gap:
            out.append((start * step / rate, (last + 1) * step / rate))
            start = None
    if start is not None:
        out.append((start * step / rate, (last + 1) * step / rate))
    return out


def envelope(samples, rate=16000, step_ms=20):
    """音量包络：每 step_ms 毫秒的平均绝对值取对数，再去均值、除以标准差（整体音量大小、底噪高低都不影响比较）。
    说话 / 停顿的起伏形状是两路共同的“指纹”。静音返回全 0"""
    step = rate * step_ms // 1000
    n = len(samples) // step
    if n < 2:
        return []
    env = []
    for i in range(n):
        seg = samples[i * step:(i + 1) * step]
        env.append(math.log(1.0 + sum(abs(x) for x in seg) / step))
    mean = sum(env) / n
    var = sum((v - mean) ** 2 for v in env) / n
    sd = math.sqrt(var)
    if sd < 1e-6:
        return [0.0] * n
    return [(v - mean) / sd for v in env]


def best_lag(a_env, b_env, max_lag):
    """b 相对 a 晚了多少个点（b[i] ≈ a[i - lag]）：在 [-max_lag, max_lag] 里找互相关最大的，返回 (lag, 相关系数, 次高峰相关系数)。
    次高峰（和最佳点至少隔 5 个点）用来判断峰值够不够“尖”：两路其实不相关时，最高峰和次高峰差不多"""
    n = min(len(a_env), len(b_env))
    scores = {}
    for lag in range(-max_lag, max_lag + 1):
        lo, hi = max(0, lag), min(n, n + lag)
        if hi - lo < n // 2:
            continue
        num = sum(a_env[i - lag] * b_env[i] for i in range(lo, hi))
        scores[lag] = num / (hi - lo)
    if not scores:
        return 0, 0.0, 0.0
    best = max(scores, key=scores.get)
    others = [v for k, v in scores.items() if abs(k - best) >= 5]
    return best, scores[best], max(others) if others else 0.0


def compare_alignment(mic, system, rate=16000, max_offset_s=3.0, window_s=20, step_ms=20):
    """用音量包络的互相关量两路录音的对齐：两路录到的是同一段声音（扬声器放出来，系统声音直接抓、麦克风隔空录），
    所以起伏形状一样。把录音分成几个窗口各求一次延迟：第一个窗口的延迟 = 起始偏移，最后一个和第一个的差 = 漂移。
    offset_ms：mic 比 system 晚了多少毫秒（负数 = mic 更早）。峰值不够尖（相关性低、或和次高峰差不多）= 两路不像同一个声音，返回 error"""
    for name, x in (("mic", mic), ("system", system)):
        if len(x) < 30 * rate:
            return {"error": f"{name} 这一路太短（{len(x) / rate:.0f} 秒，至少要 30 秒）"}
    em, es = envelope(mic, rate, step_ms), envelope(system, rate, step_ms)
    if not any(em):
        return {"error": "mic 这一路是静音（设备不对、音量太低或被静音）"}
    if not any(es):
        return {"error": "system 这一路是静音"}
    pts_s = 1000 // step_ms
    win, max_lag = window_s * pts_s, int(max_offset_s * pts_s)
    total = min(len(em), len(es))
    results = []
    k = max_lag                       # 第一个窗口从 max_lag 之后开始：mic 比 system 早的话，要能往前看
    while k + win <= total - max_lag:
        # 窗口：system 取 [k, k+win)；mic 取同一时间段，允许前后各 max_lag 的偏移
        lo = k - max_lag
        a_seg, b_seg = es[k:k + win], em[lo:k + win + max_lag]
        best, corr, second = _lag_in_window(a_seg, b_seg, k - lo, max_lag)
        results.append({"t": k / pts_s, "lag_pts": best, "corr": corr, "second": second})
        k += win
    good = [r for r in results if r["corr"] >= 0.25 and r["corr"] - r["second"] >= 0.08]
    if len(good) < 2:
        return {"error": f"两路的声音形状对不上（{len(good)}/{len(results)} 个窗口有清晰的峰）：mic 可能没听到扬声器的声音，或环境噪声太大",
                "windows": results}
    first, last = good[0], good[-1]
    ms = 1000 / pts_s
    return {"offset_ms": first["lag_pts"] * ms, "drift_ms": (last["lag_pts"] - first["lag_pts"]) * ms,
            "span_s": last["t"] - first["t"], "windows": [{"t": r["t"], "offset_ms": r["lag_pts"] * ms, "corr": round(r["corr"], 2)} for r in good]}


def _lag_in_window(a_seg, b_seg, base, max_lag):
    """a_seg 是一段固定的包络；b_seg 里 a_seg 可能出现在 base + lag（lag ∈ [-max_lag, max_lag]）。返回 (lag, 相关系数, 次高峰)"""
    n = len(a_seg)
    scores = {}
    for lag in range(-max_lag, max_lag + 1):
        start = base + lag
        if start < 0 or start + n > len(b_seg):
            continue
        seg = b_seg[start:start + n]
        scores[lag] = sum(x * y for x, y in zip(a_seg, seg)) / n
    if not scores:
        return 0, 0.0, 0.0
    best = max(scores, key=scores.get)
    others = [v for k, v in scores.items() if abs(k - best) >= 5]
    return best, scores[best], max(others) if others else 0.0


def compare_beeps(mic, system, rate=16000):
    """两路录音里各有“哔……（很长一段）……哔”：首尾两个哔声在两路里的位置之差，就是起始偏移（首）和漂移（尾 - 首）。
    offset_ms：mic 的哔声位置 - system 的哔声位置（负数 = system 晚出现）。drift_ms：尾部偏移 - 首部偏移。
    任何一路没听到、或者不足两阵声音，返回 {"error": 原因}"""
    bm, bs = bursts(mic, rate), bursts(system, rate)
    for name, b in (("mic", bm), ("system", bs)):
        if len(b) == 0:
            return {"error": f"{name} 这一路没有听到任何声音（设备不对、音量太低或被静音）"}
        if len(b) < 2:
            return {"error": f"{name} 这一路只听到 {len(b)} 阵声音，需要至少两个哔声（首尾各一个）"}
    first = (bm[0][0] - bs[0][0]) * 1000
    last = (bm[-1][0] - bs[-1][0]) * 1000
    return {"offset_ms": first, "drift_ms": last - first, "span_s": bm[-1][0] - bm[0][0],
            "beeps": {"mic": [(round(a, 2), round(b, 2)) for a, b in bm], "system": [(round(a, 2), round(b, 2)) for a, b in bs]}}


def onset(samples, lo_s, hi_s, rate=16000, frac=0.3):
    """lo_s–hi_s 秒之间“哔”的起点：每 10 毫秒取最大绝对值，超过这一段峰值的 frac 倍的第一个点"""
    lo, hi = int(lo_s * rate), min(len(samples), int(hi_s * rate))
    if hi <= lo:
        return None
    step = rate // 100
    env = [max(abs(x) for x in samples[i:i + step]) for i in range(lo, hi, step)]
    peak = max(env)
    if peak < 1500:
        return None
    for k, v in enumerate(env):
        if v >= frac * peak:
            return (lo + k * step) / rate
    return None


def main():
    mic_dev = "default"
    if "--mic" in sys.argv:
        mic_dev = sys.argv[sys.argv.index("--mic") + 1]
    only_align = "--only-align" in sys.argv
    use_speakers = "--speakers" in sys.argv
    long_min = 0
    if "--long" in sys.argv:
        long_min = int(sys.argv[sys.argv.index("--long") + 1])
    from voicenote import config as C
    tmp = Path(tempfile.mkdtemp(prefix="vn-accept-p1-"))
    real = {}
    try:
        real = json.loads(Path("~/.voicenote/config.json").expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    cfg = {"output_dir": str(tmp / "out"), "db_path": str(tmp / "db.sqlite"), "learning_dir": str(tmp / "learning"),
           "upload_dir": str(tmp / "up"), "log_dir": str(tmp / "logs"), "backup_dir": str(tmp / "backups"),
           "live_dir": str(tmp / "live"), "watch_dir": str(tmp / "memos"), "llm_tidy": False, "llm_proofread": False,
           "live_keep_pcm": True, "language": "zh", "hf_token": real.get("hf_token", ""), "gui_port": PORT}
    (tmp / "memos").mkdir()
    (tmp / "home").mkdir()
    (tmp / "home" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    env = dict(os.environ, VOICENOTE_CONFIG=str(tmp / "home" / "config.json"))
    vol = sh("osascript", "-e", "output volume of (get volume settings)").stdout.strip()
    muted = sh("osascript", "-e", "output muted of (get volume settings)").stdout.strip()
    out(f"== 阶段 1 真机验收  {time.strftime('%F %T')}  临时目录 {tmp}")
    out(f"输出音量 {vol}，静音 {muted}")
    restore_vol = None
    if muted == "true" or (vol.isdigit() and int(vol) < 30):
        restore_vol = (vol, muted)
        sh("osascript", "-e", "set volume output volume 45", "-e", "set volume without output muted")
        out("音量太低或静音：临时调到 45，结束后恢复")
    server = None
    from contextlib import ExitStack
    stack = ExitStack()
    try:
        sh("caffeinate", "-u", "-t", "3")      # 唤醒显示器
        time.sleep(1.5)

        def start_server():
            log = open(tmp / "server.log", "ab")
            p = subprocess.Popen([str(ROOT / ".venv" / "bin" / "python"), "-m", "voicenote", "gui", "--port", str(PORT), "--no-open"],
                                 cwd=ROOT, env=env, stdout=log, stderr=log, start_new_session=True)
            for _ in range(60):
                try:
                    if api("GET", "/api/state", timeout=3)[0] == 200:
                        return p
                except OSError:
                    time.sleep(0.5)
            raise SystemExit("服务器没起来，看 " + str(tmp / "server.log"))

        server = start_server()
        out(f"服务器 pid {server.pid}（从终端启动，权限算终端的）")
        st, devs = api("GET", "/api/live/devices")
        out("设备：", devs.get("mics"), "| 电脑声音选项：", [x["id"] for x in devs.get("system", [])])

        # ------------------------------------------------------------ A
        out("\n== A. 线下 + 线上：麦克风 + 系统声音一起录，播放 哔 → 合成语音 → 哔")
        speech = tmp / "speech.aiff"
        sh("say", "-v", "Tingting", "-r", "190", "-o", speech, TEXT)
        dur_speech = float(sh("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", speech).stdout)
        out(f"合成语音 {dur_speech:.0f} 秒")
        from contextlib import nullcontext
        switch = OutputSwitch(audio_dev_runner(tmp)) if use_speakers else None
        out_ctx = switch.temporarily("MacBook Air扬声器") if switch else nullcontext()
        if switch:
            out(f"对齐测试：默认输出临时切到 MacBook Air扬声器（原来是「{switch.run(['get'])}」，结束后切回）")
        stack.enter_context(out_ctx)              # 收尾的 finally 里 stack.close()：不管中途哪一步抛错，输出设备都会切回去
        t0 = time.time()
        st, r = api("POST", "/api/live/start", {"mic": mic_dev, "system": "screencapturekit", "title": "验收A", "language": "zh"})
        out("start:", st, r.get("error") or "ok")
        if st != 200:
            raise SystemExit("开始失败，验收中止")
        sid = r["session"]["sid"]
        time.sleep(3)
        beep = "/System/Library/Sounds/Sosumi.aiff"          # 比 Ping 响、起音干脆
        sh("afplay", "-v", "2", beep)
        time.sleep(1.5)
        sh("afplay", speech)
        time.sleep(2)
        sh("afplay", "-v", "2", beep)
        time.sleep(2)
        procs = pgrep_ours()
        cpu = sh("bash", "-c", "ps -Ao pcpu,comm | grep -E 'ffmpeg|vn-syscapture' | awk '{s+=$1} END {print s+0}'").stdout.strip()
        st, status = api("GET", f"/api/live/{sid}")
        s = status["session"]
        out(f"录了 {s['elapsed']:.0f} 秒，状态 {s['state']}，警告 {s['warnings'] or '无'}；录音相关进程的 CPU 合计 {cpu}%")
        for n, src in s["sources"].items():
            out(f"  {n}: {src['label']} 已录 {src['seconds']:.1f}s 活着={src['alive']}")
        out("遗留进程（录音中应该有）：", [p.split(None, 1)[1][:60] for p in procs])
        stack.close()                                # 播放完了：马上切回原来的输出（后面的步骤不需要扬声器）
        if switch:
            out(f"输出设备已恢复为「{switch.run(['get'])}」")
        t_stop = time.time()
        st, res = api("POST", f"/api/live/{sid}/stop", {})
        out(f"stop: {st} 用时 {time.time() - t_stop:.1f}s", res.get("error") or {k: res[k] for k in ("duration", "path", "job_id", "note") if k in res})
        if st != 200:
            raise SystemExit("保存失败，验收中止")
        d = Path(cfg["live_dir"]) / sid
        meta = json.loads((d / "meta.json").read_text())
        mic = read_pcm(d / "mic.pcm")
        sysp = read_pcm(d / "system.pcm")
        out(f"PCM：mic {len(mic) / 16000:.2f}s，system {len(sysp) / 16000:.2f}s；代码按第一帧时间算的延迟：mic {meta['sources']['mic'].get('delay_ms')}ms，"
            f"system {meta['sources']['system'].get('delay_ms')}ms")
        wall = res.get("duration") or 0
        out(f"文件时长 vs 真实时长：mic {len(mic) / 16000:.1f}s、system {len(sysp) / 16000:.1f}s，录音期间墙钟 {s['elapsed']:.1f}s"
            f"（mic 占 {len(mic) / 16000 / s['elapsed'] * 100:.1f}%，system 占 {len(sysp) / 16000 / s['elapsed'] * 100:.1f}%）")
        cmp = compare_alignment(mic, sysp)
        if "error" in cmp:
            out("对齐 / 漂移：没测成 ——", cmp["error"])
            for w in cmp.get("windows", [])[:6]:
                out(f"    窗口 {w['t']:.0f}s：延迟 {w['lag_pts'] * 20}ms 相关 {w['corr']:.2f} 次高峰 {w['second']:.2f}")
        else:
            est = meta["sources"]["system"].get("delay_ms", 0) - meta["sources"]["mic"].get("delay_ms", 0)
            out("各窗口的偏移（mic 比 system 晚多少毫秒）：", [(round(w["t"]), round(w["offset_ms"]), w["corr"]) for w in cmp["windows"]])
            out(f"对齐：起始偏移 {cmp['offset_ms']:+.0f}ms（mic 晚于 system）；代码按第一帧估计 system 比 mic 晚 {est}ms，"
                f"也就是预期 mic 晚于 system {-est:+d}ms；差 {cmp['offset_ms'] + est:+.0f}ms")
            out(f"漂移：{cmp['span_s']:.0f} 秒内两路偏移变化 {cmp['drift_ms']:+.0f}ms（线性外推 {cmp['drift_ms'] / cmp['span_s'] * 3600:+.0f}ms/小时）")
        saved = Path(res["path"])
        out(f"保存的 m4a：{saved.name}，{saved.stat().st_size / 1e6:.2f} MB，修改时间 {time.strftime('%T', time.localtime(saved.stat().st_mtime))}"
            f"（开始录音 {time.strftime('%T', time.localtime(t0))}）")
        # 转写
        if res.get("job_id") and not only_align:
            out("等自动转写完成（本地 whisper + pyannote，几分钟）…")
            tt = time.time()
            job = None
            while time.time() - tt < 1800:
                jobs = api("GET", "/api/jobs")[1]["jobs"]
                job = next((j for j in jobs if j["id"] == res["job_id"]), None)
                if job and job["status"] in ("done", "failed"):
                    break
                time.sleep(5)
            out(f"转写任务：{job['status']} {job.get('error') or ''}，用时 {time.time() - tt:.0f}s")
            if job and job["status"] == "done":
                tdir = Path(cfg["output_dir"]) / job["transcript_id"]
                data = json.loads((tdir / "transcript.json").read_text(encoding="utf-8"))
                text = "".join(u["text"] for u in data["utterances"])
                import bench_live as b
                out(f"转写稿：时长 {data['duration']}s（录音 {res['duration']}s），{len(data['utterances'])} 句，说话人 {len(data['speakers'])}，"
                    f"错误率 {b.error_rate(TEXT, text):.0%}")
                out("转写稿前 80 字：", text[:80])
        if only_align:
            out("\n== 完成（只测了对齐，没做转写 / B / C）")
            return
        # ------------------------------------------------------------ B
        out("\n== B. 只录麦克风 / 只录系统声音（各 10 秒，期间播放测试语音）")
        for name, body in (("只录麦克风", {"mic": "default", "system": None}), ("只录系统声音", {"mic": None, "system": "screencapturekit"})):
            st, r = api("POST", "/api/live/start", {**body, "title": "验收B-" + name, "language": "zh"})
            if st != 200:
                out(f"{name}: start {st} {r.get('error')}")
                continue
            sid2 = r["session"]["sid"]
            subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
            time.sleep(10)
            st, res2 = api("POST", f"/api/live/{sid2}/stop", {})
            d2 = Path(cfg["live_dir"]) / sid2
            pcms = {p.name: len(read_pcm(p)) / 16000 for p in d2.glob("*.pcm")}
            out(f"{name}: stop {st} {res2.get('error') or ''} 时长 {res2.get('duration')}s PCM {pcms}")
        # ------------------------------------------------------------ C
        out("\n== C. 服务器被 kill -9：遗留进程、中断提示、保存已录的部分")
        st, r = api("POST", "/api/live/start", {"mic": "default", "system": "screencapturekit", "title": "验收C", "language": "zh"})
        sid3 = r["session"]["sid"]
        time.sleep(6)
        before = pgrep_ours()
        os.killpg(server.pid, signal.SIGKILL)
        server.wait()
        time.sleep(1)
        orphans = pgrep_ours()
        out(f"kill -9 之后录音进程还在（预期，要等恢复来清）：{len(orphans)} 个")
        server = start_server()
        time.sleep(1)
        left = pgrep_ours()
        st, status = api("GET", "/api/live")
        s3 = status["session"]
        out(f"重启后：状态 {s3['state']}，提示：{s3.get('error')}；遗留的录音相关进程 {len(left)} 个 {left}")
        st, res3 = api("POST", f"/api/live/{sid3}/stop", {})
        out(f"保存已录的部分：{st} {res3.get('error') or ''} 时长 {res3.get('duration')}s（录了约 6 秒）")
        out(f"最后：遗留进程 {pgrep_ours()}")
        # ------------------------------------------------------------ 长时间
        if long_min:
            out(f"\n== D. 长时间录音 {long_min} 分钟（播放合成语音循环）")
            st, r = api("POST", "/api/live/start", {"mic": "default", "system": "screencapturekit", "title": "验收D长时间", "language": "zh"})
            sid4 = r["session"]["sid"]
            end = time.time() + long_min * 60
            player = None
            samples = []
            while time.time() < end:
                if player is None or player.poll() is not None:
                    player = subprocess.Popen(["afplay", speech])
                time.sleep(30)
                cpu = sh("bash", "-c", "ps -Ao pcpu,comm | grep -E 'ffmpeg|vn-syscapture' | awk '{s+=$1} END {print s+0}'").stdout.strip()
                free = shutil.disk_usage(tmp).free / 1e9
                sstat = api("GET", f"/api/live/{sid4}")[1]["session"]
                samples.append((sstat["elapsed"], cpu, free, sstat["warnings"]))
                out(f"  {sstat['elapsed']:.0f}s  CPU {cpu}%  磁盘剩余 {free:.1f}GB  警告 {sstat['warnings'] or '无'}")
            player.terminate()
            st, res4 = api("POST", f"/api/live/{sid4}/stop", {})
            out(f"长时间 stop: {st} {res4.get('error') or ''} 时长 {res4.get('duration')}s，{Path(res4['path']).stat().st_size / 1e6:.1f} MB" if st == 200 else f"stop {st} {res4}")
        out("\n== 完成")
    finally:
        try:
            stack.close()                          # 输出设备：兜底恢复（正常流程里已经恢复过，重复调用没有副作用）
        except Exception as e:
            out("⚠", e)
        if restore_vol:
            sh("osascript", "-e", f"set volume output volume {restore_vol[0]}")
            if restore_vol[1] == "true":
                sh("osascript", "-e", "set volume with output muted")
        if server and server.poll() is None:
            os.killpg(server.pid, signal.SIGTERM)
        for p in pgrep_ours():
            out("⚠ 收尾时还有遗留进程：", p)
        out(f"临时目录保留在 {tmp}（里面有原始 PCM，可以自己看；确认后删除）")


if __name__ == "__main__":
    main()
