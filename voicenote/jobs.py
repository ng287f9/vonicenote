"""后台转写队列：一次只转写一条（模型很占内存），其余排队。界面轮询 snapshot() 显示进度。"""
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

from . import activity
from .config import load_config


def _default_run(src, cfg, **kw):
    from .pipeline import process  # 延迟导入：numpy / 模型只在真正转写时才加载
    return process(src, cfg, **kw)


class JobManager:
    def __init__(self, run=None, keep=100):
        self._run = run or _default_run
        self._q = queue.Queue()
        self._jobs = []          # 按提交顺序，最新的在最后
        self._lock = threading.Lock()
        self._worker = None
        self._keep = keep
        self._seq = 0
        self._holds = 0          # >0 时不开始新的任务（实时录音期间）；正在转的那条不受影响

    def submit(self, items: list, backend="", language="", num_speakers=None) -> list:
        """items: library.scan 返回的录音条目。已在排队或进行中的录音会被跳过。返回新建的任务。"""
        created = []
        with self._lock:
            active = {j["rec_id"] for j in self._jobs if j["status"] in ("queued", "running")}
            for it in items:
                if it["id"] in active:
                    continue
                self._seq += 1
                job = {"id": self._seq, "rec_id": it["id"], "title": it["title"], "path": it["path"],
                       "recorded": it.get("recorded"), "status": "queued", "stage": "排队中", "error": None,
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

    def hold(self) -> None:
        """暂停开始新任务（可以多次，每次 hold 要对应一次 release）。已经在转的任务继续转完"""
        with self._lock:
            self._holds += 1

    def release(self) -> None:
        with self._lock:
            self._holds = max(0, self._holds - 1)

    def held(self) -> bool:
        with self._lock:
            return self._holds > 0

    def snapshot(self) -> list:
        with self._lock:
            return [dict(j) for j in self._jobs]

    def _set(self, job, **kw):
        with self._lock:
            job.update(kw)

    def _loop(self):
        while True:
            if self.held():     # 等到放开再取下一条；这期间线程不退出，放开后接着干
                time.sleep(0.2)
                continue
            try:
                job = self._q.get(timeout=5)
                if self.held():   # 等在 get 里的时候被 hold 了（审查发现）：放回队首，保持顺序，等放开
                    with self._q.mutex:
                        self._q.queue.appendleft(job)
                    continue
            except queue.Empty:
                with self._lock:
                    if self._q.empty():
                        self._worker = None  # 空闲退出；下次提交会再启动
                        return
                continue
            self._set(job, status="running", stage="开始", started_at=time.time())
            cfg = None
            try:
                cfg = load_config()  # 每条任务重新读配置，设置里改了立即生效
                out = self._run(job["path"], cfg, backend=job["backend"], language=job["language"],
                                num_speakers=job["num_speakers"], title=job["title"], recorded=job["recorded"],
                                progress=lambda s, j=job, c=cfg: self._progress(j, c, s))
                self._set(job, status="done", stage="完成", transcript_id=Path(out).name, finished_at=time.time())
                activity.log(cfg, "转录完成", _summary(out, job), target=job["title"], secs=job["finished_at"] - job["started_at"])
            except Exception as e:
                traceback.print_exc(file=sys.stderr)
                self._set(job, status="failed", stage="失败", error=f"{type(e).__name__}: {e}", finished_at=time.time())
                try:   # 连配置都读不出来时也别让后台线程退出
                    activity.error(cfg or load_config(), "转录失败", job["error"], target=job["title"],
                                   secs=job["finished_at"] - job["started_at"])
                except Exception:
                    traceback.print_exc(file=sys.stderr)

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
