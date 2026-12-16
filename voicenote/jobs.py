"""后台转写队列：一次只转写一条（模型很占内存），其余排队。界面轮询 snapshot() 显示进度。"""
import json
import os
import queue
import re
import statistics
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import activity
from . import config as _config
from . import frozen
from .config import load_config

DEFAULT_RATIO = 2.0     # 还没有历史时的假设：转录用时 ≈ 录音时长的 2 倍（本机 CPU 实测约 2.3 倍）
KEEP_SPEEDS = 8         # 只看最近几次，换了设备 / 设置后很快就能跟上
MIN_DUR, MIN_RATIO, MAX_RATIO = 20.0, 0.05, 12.0   # 太短的录音（固定开销占比大）、快得不正常（没真的转）或慢得离谱的数据，不拿来估速度


def _speed_path() -> Path:
    return _config.CONFIG_PATH.parent / "speed.json"   # 每次现取：测试里会把 CONFIG_PATH 换成临时目录


def _probe_duration(path, timeout=15):
    """录音时长（秒）。读不出来返回 None（没有 ffprobe 等）。只用标准库，测试环境里没有 ffprobe 也没关系"""
    try:                                   # 延迟导入：audio 依赖 numpy，而单元测试只用标准库
        from .audio import ffprobe
        probe = ffprobe()
    except Exception:
        probe = None
    if not probe:
        return None
    try:
        r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        v = float(r.stdout.strip())
        return v if v > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def load_speeds(cfg=None) -> list:
    """历史转录速度：[{"ratio": 用时 / 录音时长, "secs", "audio", "backend", "device", "at"}…]，最新的在最后。
    还没有记录时，从操作日志里的“转录完成”（带用时和时长）补一份"""
    try:
        data = json.loads(_speed_path().read_text(encoding="utf-8"))
        return [x for x in data.get("speeds", []) if isinstance(x.get("ratio"), (int, float))]
    except (OSError, ValueError):
        pass
    out = []
    if cfg:
        try:
            for i in reversed(activity.recent(cfg, 500)):
                msg = i.get("msg") or ""
                m = re.match(r"(\d+):(\d\d):(\d\d)", msg)
                secs = i.get("secs") or 0
                if i.get("op") == "转录完成" and m and secs > 0 and "引擎 local" in msg:
                    audio = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
                    if audio >= MIN_DUR and MIN_RATIO <= secs / audio <= MAX_RATIO:
                        out.append({"ratio": secs / audio, "secs": secs, "audio": audio, "backend": "local", "device": "cpu", "at": i.get("ts")})
        except Exception:   # 日志读不了就用默认值，不影响转录
            pass
    return out[-KEEP_SPEEDS:]


def record_speed(secs, audio, backend="local", device="cpu") -> None:
    if not audio or audio < MIN_DUR or not (MIN_RATIO <= secs / audio <= MAX_RATIO):
        return
    try:
        cur = load_speeds(None)[-(KEEP_SPEEDS - 1):]
        cur.append({"ratio": round(secs / audio, 3), "secs": round(secs, 1), "audio": round(audio, 1),
                    "backend": backend, "device": device, "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
        p = _speed_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        from .transcript import write_atomic
        write_atomic(p, json.dumps({"speeds": cur}, ensure_ascii=False))
    except OSError:
        pass


def _device_of(cfg, backend):
    """这条任务用什么设备算。只有本地转录受 device 影响（Whisper、说话人分离、声纹）；云端引擎和设备无关。

    配置是 auto 时要落到具体设备（cuda / mps / cpu），否则和转写稿里记下的实际设备永远对不上，
    “同设备的历史速度”一条也找不到，预计用时永远是粗估。具体设备由探测过的缓存给出（不 import torch）"""
    if backend != "local":
        return "-"
    want = str((cfg or {}).get("device") or "auto").strip().lower()
    if want in ("cpu", "mps"):
        return "cpu"
    try:
        from . import hardware
        cached = hardware.cached(cfg)
        if cached.get("probed"):
            return cached["whisper_device"]
    except Exception:
        pass
    return want


def _actual_device(out) -> str:
    """转写稿里记下的实际设备（cuda / cpu / mps）。auto 落到哪张卡，只有子进程知道"""
    try:
        from .transcript import load
        return str(load(out).get("device") or "")
    except Exception:
        return ""


def estimate(cfg=None, backend="local") -> tuple:
    """(预计“用时 / 录音时长”, 是不是有同引擎、同设备的历史)。
    换了设备（cpu ↔ mps）速度差很多，所以只拿同设备的历史；没有就退回别的设备的历史或默认值，并标明这是粗估"""
    dev = _device_of(cfg, backend)
    rows = [x for x in load_speeds(cfg) if x.get("backend", "local") == backend]
    same = [x["ratio"] for x in rows if x.get("device", "cpu") == dev]
    if same:
        return statistics.median(same[-KEEP_SPEEDS:]), True
    other = [x["ratio"] for x in rows]
    return (statistics.median(other[-KEEP_SPEEDS:]) if other else DEFAULT_RATIO), False


def estimate_ratio(cfg=None, backend="local") -> float:
    """预计“用时 / 录音时长”（兼容旧调用）"""
    return estimate(cfg, backend)[0]


RUNNER_PROGRESS = "@@progress "
RUNNER_RESULT = "@@result "


def _consume(lines, progress=None) -> str:
    """读转写子进程的输出：@@progress 交给回调，@@result 给出结果，其余留作报错时的现场。返回转写稿目录"""
    out, tail = None, []
    for raw in lines:
        line = raw.rstrip("\n")
        if line.startswith(RUNNER_PROGRESS):
            if progress:
                progress(json.loads(line[len(RUNNER_PROGRESS):]))
        elif line.startswith(RUNNER_RESULT):
            data = json.loads(line[len(RUNNER_RESULT):])
            if data.get("error"):
                raise RuntimeError(data["error"])
            out = data.get("out")
        else:
            tail = (tail + [line])[-20:]
    if not out:
        raise RuntimeError("转写子进程没有给出结果" + ("：\n" + "\n".join(tail[-8:]) if tail else ""))
    return out


def _default_run(src, cfg, **kw):
    """在子进程里转写这一条：进程退出时，模型占的内存全部还给系统。

    不这么做的话，转完之后模型一直留在服务器进程里（实测一条 8 分钟的录音之后占 6.2 GB，
    在同一个进程里清掉模型也只收回 70 MB，内存被原生库攥着）。

    子进程一律用 UTF-8：Windows 控制台默认 GBK，进度里的「✔」「⚠️」会让子进程直接崩，
    父进程按 GBK 解码也会把中文进度读成乱码（见 console.py）。"""
    from .console import child_env

    progress = kw.pop("progress", None)
    opts = {"path": str(src), "config": str(_config.CONFIG_PATH), **kw}
    argv = frozen.module_argv("job_runner", json.dumps(opts, ensure_ascii=False))
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace", bufsize=1, env=child_env()) as proc:
        try:
            out = _consume(proc.stdout, progress)
        finally:
            code = proc.wait()
    if code != 0:
        raise RuntimeError(f"转写子进程异常退出（退出码 {code}）")
    return out


class JobManager:
    def __init__(self, run=None, keep=100):
        self._run = run or _default_run
        self._q = queue.Queue()
        self._jobs = []          # 按提交顺序，最新的在最后
        self._lock = threading.Lock()
        self._worker = None
        self._keep = keep
        self._seq = 0
        self._closed = False     # close() 之后不再接新任务、不再开始排队的任务
        self._retranscribing = False

    def reserve_retranscription(self):
        with self._lock:
            if self._closed or self._retranscribing or any(j["status"] in ("queued", "running") for j in self._jobs):
                raise ValueError("已有转录任务正在运行或排队，请完成后再重新转录")
            self._retranscribing = True

    def release_retranscription(self):
        with self._lock:
            self._retranscribing = False

    def submit(self, items: list, backend="", language="", num_speakers=None) -> list:
        """items: library.scan 返回的录音条目。已在排队或进行中的录音会被跳过。返回新建的任务。"""
        created = []
        with self._lock:
            if self._closed:
                return created
            if items and self._retranscribing:
                raise ValueError("正在重新转录，请完成后再提交普通转录")
            active = {j["rec_id"] for j in self._jobs if j["status"] in ("queued", "running")}
            for it in items:
                if it["id"] in active:
                    continue
                self._seq += 1
                job = {"id": self._seq, "rec_id": it["id"], "title": it["title"], "path": it["path"],
                       "recorded": it.get("recorded"), "duration": it.get("duration"), "status": "queued", "stage": "排队中", "error": None,
                       "transcript_id": None, "backend": backend or None, "language": language or None,
                       "num_speakers": int(num_speakers) if num_speakers else None,
                       "queued_at": time.time(), "started_at": None, "finished_at": None}
                self._jobs.append(job)
                self._q.put(job)
                created.append(dict(job))
            # 只清理最旧的已结束任务；排队中、运行中的任务永远保留，界面才看得到它们的进度
            extra = len(self._jobs) - self._keep
            if extra > 0:
                keep = []
                for j in self._jobs:
                    if extra > 0 and j["status"] in ("done", "failed"):
                        extra -= 1
                        continue
                    keep.append(j)
                self._jobs = keep
            if created and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(target=self._loop, name="voicenote-worker", daemon=True)
                self._worker.start()
        return created

    def close(self, timeout=30, *, only_idle=False) -> bool:
        """关闭队列并等待 worker 收尾。only_idle 为真时，有任务在转写或排队就返回 False。"""
        with self._lock:
            if only_idle and any(j["status"] in ("queued", "running") for j in self._jobs):
                return False
            self._closed = True
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout)
        return True

    def clear_finished(self) -> int:
        """只清除已完成 / 失败的进度记录；排队中和运行中的任务及实际转写文件不受影响。"""
        with self._lock:
            before = len(self._jobs)
            self._jobs = [j for j in self._jobs if j["status"] not in ("done", "failed")]
            return before - len(self._jobs)

    def snapshot(self, cfg=None) -> list:
        """所有任务。运行中和排队的带 est_secs（预计总用时）；queue_ahead_secs 是排在前面的任务预计还要多久"""
        with self._lock:
            jobs = [dict(j) for j in self._jobs]
        now = time.time()
        ahead = 0.0
        for j in jobs:
            dur = j.get("duration")
            be = j.get("backend") or (cfg or {}).get("backend", "local")
            ratio, known = estimate(dict(cfg or {}, device=j.get("device") or (cfg or {}).get("device", "cpu")), be)
            est = round(dur * ratio) if dur else None
            j["est_secs"], j["ratio"], j["est_rough"] = est, round(ratio, 2), not known
            if j["status"] == "running":
                ahead += max(0.0, (est or 0) - (now - (j.get("started_at") or now)))
            elif j["status"] == "queued":
                j["wait_secs"] = round(ahead) if est else None
                ahead += est or 0
        return jobs

    def _set(self, job, **kw):
        with self._lock:
            job.update(kw)

    def _loop(self):
        idle = 0.0
        while True:
            if self._closed:
                with self._lock:
                    self._worker = None
                return
            try:
                job = self._q.get(timeout=0.2)
                idle = 0.0
            except queue.Empty:
                idle += 0.2
                if idle < 5.0:       # 空闲 5 秒才退出（以前是 get 等 5 秒；现在 0.2 秒一醒，好随时响应 close）
                    continue
                with self._lock:
                    if self._q.empty():
                        self._worker = None  # 空闲退出；下次提交会再启动
                        return
                idle = 0.0
                continue
            self._set(job, status="running", stage="开始", started_at=time.time())
            cfg = None
            try:
                cfg = load_config()  # 每条任务重新读配置，设置里改了立即生效
                self._set(job, device=_device_of(cfg, job.get("backend") or cfg.get("backend", "local")))
                if not job.get("duration"):   # 上传的文件没有语音备忘录里的时长：读一下，用来估计要多久
                    self._set(job, duration=_probe_duration(job["path"]))
                out = self._run(job["path"], cfg, backend=job["backend"], language=job["language"],
                                num_speakers=job["num_speakers"], title=job["title"], recorded=job["recorded"],
                                progress=lambda s, j=job, c=cfg: self._progress(j, c, s))
                finished_at = time.time()
                elapsed = finished_at - job["started_at"]
                be = job.get("backend") or cfg.get("backend", "local")
                actual = _actual_device(out) or _device_of(cfg, be)
                self._set(job, transcript_id=Path(out).name, device=actual)
                record_speed(elapsed, job.get("duration"), be, actual)
                activity.log(cfg, "转录完成", _summary(out, job), target=job["title"], secs=elapsed)
                self._set(job, status="done", stage="完成", finished_at=finished_at)
            except Exception as e:
                traceback.print_exc(file=sys.stderr)
                finished_at = time.time()
                error = f"{type(e).__name__}: {e}"
                try:   # 连配置都读不出来时也别让后台线程退出
                    activity.error(cfg or load_config(), "转录失败", error, target=job["title"],
                                   secs=finished_at - job["started_at"])
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                self._set(job, status="failed", stage="失败", error=error, finished_at=finished_at)


    def _progress(self, job, cfg, s):
        s = str(s)
        self._set(job, stage=s.lstrip("▶ ").strip())
        if s.lstrip().startswith("⚠"):   # 转录中某一步失败但不影响结果（比如大模型整理出错）：也记成报错
            activity.error(cfg, "转录", s.lstrip("⚠ ").strip(), target=job["title"])


def _summary(out, job) -> str:
    """转录完成那条日志的内容：多长、几句、几个人、用的什么引擎"""
    try:
        from .transcript import fmt_ts, load
        data = load(out)
        return (f"{fmt_ts(data.get('duration', 0))}，{len(data['utterances'])} 句，{len(data['speakers'])} 位说话人，"
                f"引擎 {data.get('backend') or job.get('backend') or '默认'}")
    except Exception:
        return "完成"
