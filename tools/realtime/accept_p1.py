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
        t0 = time.time()
        st, r = api("POST", "/api/live/start", {"mic": "default", "system": "screencapturekit", "title": "验收A", "language": "zh"})
        out("start:", st, r.get("error") or "ok")
        if st != 200:
            raise SystemExit("开始失败，验收中止")
        sid = r["session"]["sid"]
        time.sleep(3)
        sh("afplay", "/System/Library/Sounds/Ping.aiff")
        time.sleep(1.5)
        sh("afplay", speech)
        time.sleep(2)
        sh("afplay", "/System/Library/Sounds/Ping.aiff")
        time.sleep(2)
        procs = pgrep_ours()
        cpu = sh("bash", "-c", "ps -Ao pcpu,comm | grep -E 'ffmpeg|vn-syscapture' | awk '{s+=$1} END {print s+0}'").stdout.strip()
        st, status = api("GET", f"/api/live/{sid}")
        s = status["session"]
        out(f"录了 {s['elapsed']:.0f} 秒，状态 {s['state']}，警告 {s['warnings'] or '无'}；录音相关进程的 CPU 合计 {cpu}%")
        for n, src in s["sources"].items():
            out(f"  {n}: {src['label']} 已录 {src['seconds']:.1f}s 活着={src['alive']}")
        out("遗留进程（录音中应该有）：", [p.split(None, 1)[1][:60] for p in procs])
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
        total = len(mic) / 16000
        m1, s1 = onset(mic, 1, 8), onset(sysp, 1, 8)
        m2, s2 = onset(mic, total - 12, total), onset(sysp, len(sysp) / 16000 - 12, len(sysp) / 16000)
        out(f"第一个“哔”的起点：mic {m1}，system {s1}；最后一个：mic {m2}，system {s2}")
        if None not in (m1, s1, m2, s2):
            true_delay = (m1 - s1) * 1000       # 系统声音比麦克风晚开始多少毫秒（真实值）
            est = meta["sources"]["system"].get("delay_ms", 0) - meta["sources"]["mic"].get("delay_ms", 0)
            drift = ((m2 - s2) - (m1 - s1)) * 1000
            out(f"对齐：真实延迟（system 晚于 mic）{true_delay:.0f}ms；代码估计 {est}ms；差 {est - true_delay:+.0f}ms")
            out(f"漂移：{len(mic) / 16000:.0f} 秒里两路相差变化了 {drift:+.0f}ms（{drift / (len(mic) / 16000) * 3600:+.0f}ms/小时，线性外推）")
        saved = Path(res["path"])
        out(f"保存的 m4a：{saved.name}，{saved.stat().st_size / 1e6:.2f} MB，修改时间 {time.strftime('%T', time.localtime(saved.stat().st_mtime))}"
            f"（开始录音 {time.strftime('%T', time.localtime(t0))}）")
        # 转写
        if res.get("job_id"):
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
