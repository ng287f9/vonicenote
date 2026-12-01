"""后台转写队列：一次只转写一条（模型很占内存），其余排队。界面轮询 snapshot() 显示进度。"""
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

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

    def snapshot(self) -> list:
        with self._lock:
            return [dict(j) for j in self._jobs]

    def _set(self, job, **kw):
        with self._lock:
            job.update(kw)

    def _loop(self):
        while True:
            try:
                job = self._q.get(timeout=5)
            except queue.Empty:
                with self._lock:
                    if self._q.empty():
                        self._worker = None  # 空闲退出；下次提交会再启动
                        return
                continue
            self._set(job, status="running", stage="开始", started_at=time.time())
            try:
                cfg = load_config()  # 每条任务重新读配置，设置里改了立即生效
                out = self._run(job["path"], cfg, backend=job["backend"], language=job["language"],
                                num_speakers=job["num_speakers"], title=job["title"], recorded=job["recorded"],
                                progress=lambda s, j=job: self._set(j, stage=str(s).lstrip("▶ ").strip()))
                self._set(job, status="done", stage="完成", transcript_id=Path(out).name, finished_at=time.time())
            except Exception as e:
                traceback.print_exc(file=sys.stderr)
                self._set(job, status="failed", stage="失败", error=f"{type(e).__name__}: {e}", finished_at=time.time())
