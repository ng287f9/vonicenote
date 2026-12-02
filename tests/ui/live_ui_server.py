"""实时转录页面的 UI 测试用服务器：真的 VoiceNote 服务器，但录音进程是假的（持续往 PCM 文件里写声音）。
用法：python tests/ui/live_ui_server.py   → 打印 PORT=<端口>，Ctrl+C 退出。配置和数据都在临时目录里。"""
import array
import json
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
tmp = Path(tempfile.mkdtemp(prefix="vn-ui-"))
os.environ["VOICENOTE_CONFIG"] = str(tmp / "home" / "config.json")
(tmp / "home").mkdir()
(tmp / "home" / "config.json").write_text(json.dumps({
    "output_dir": str(tmp / "out"), "db_path": str(tmp / "db.sqlite"), "learning_dir": str(tmp / "learning"),
    "upload_dir": str(tmp / "up"), "log_dir": str(tmp / "logs"), "backup_dir": str(tmp / "backups"),
    "live_dir": str(tmp / "live"), "watch_dir": str(tmp / "memos"), "llm_tidy": False, "llm_proofread": False}))
(tmp / "memos").mkdir()

from voicenote import gui, live  # noqa: E402


class FeedProc:
    """假的录音进程：每 0.25 秒往文件里写 0.25 秒的声音（音量慢慢起伏）；收到信号就停"""

    def __init__(self, pid, out):
        self.pid, self.out, self.code, self.stop = pid, out, None, threading.Event()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        i = 0
        with open(self.out, "ab") as f:
            while not self.stop.wait(0.25):
                level = int(3000 + 9000 * abs(((i % 20) - 10) / 10))
                f.write(array.array("h", [level] * 4000).tobytes())
                f.flush()
                i += 1

    def poll(self):
        return self.code

    def send_signal(self, sig):
        self.stop.set()
        self.code = 0


class Quiet:
    """假的 caffeinate：什么都不做，收到信号就退出"""

    def __init__(self, pid):
        self.pid, self.code = pid, None

    def poll(self):
        return self.code

    def send_signal(self, sig):
        self.code = 0


class TextFeeder(Quiet):
    """假的识别进程：每 2 秒往 text.jsonl 追加一行（偶尔一行“跳过”），并写心跳"""

    def __init__(self, pid, sdir):
        super().__init__(pid)
        self.dir, self.stop = Path(sdir), threading.Event()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        i = 0
        while not self.stop.wait(2.0):
            entry = {"i": i, "start": 2.0 * i + 1, "end": 2.0 * i + 2.5}
            if i % 5 == 4:
                entry["skipped"] = True
            else:
                entry.update(text=f"第 {i + 1} 句：<b>这不是加粗</b> & 引号\"", lang="zh")
            with open(self.dir / "text.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            (self.dir / "worker.json").write_text(json.dumps({"pid": self.pid, "model": "fake", "state": "running", "ts": time.time(),
                                                                "lag": 0, "skipped_seconds": 0, "segments": i, "error": ""}))
            i += 1

    def send_signal(self, sig):
        self.stop.set()
        self.code = 0


class Launcher:
    n = 0

    def start(self, argv, log_path=None):
        Launcher.n += 1
        if "voicenote.live_worker" in argv:
            return TextFeeder(9500 + Launcher.n, argv[3])
        if argv[0] == "caffeinate":
            return Quiet(9000 + Launcher.n)
        out = argv[1] if argv[0].endswith("vn-syscapture") else argv[-1]
        return FeedProc(8000 + Launcher.n, out)


fail_encode = {"on": False}


def encode(inputs, out):
    if fail_encode["on"]:
        raise RuntimeError("假的编码失败")
    Path(out).write_bytes(b"M4A" * 1000)


import voicenote.live_capture as lc  # noqa: E402

deps = live.Deps(launcher=Launcher(), devices=lambda: ["MacBook Air麦克风", "BlackHole 2ch"], ensure_syscapture=lambda cfg: "/bin/vn-syscapture",
                 encode=encode, probe=lambda p: max(lc.pcm_seconds(x) for x in (tmp / "live").rglob("*.pcm")) if list((tmp / "live").rglob("*.pcm")) else 3.0,
                 submit=lambda items, **kw: [{"id": 1}], startup_wait=3.0)
deps.worker_argv = lambda sdir: [sys.executable, "-m", "voicenote.live_worker", str(sdir)]
gui.LIVE = live.Manager(deps)
gui.LIVE.recover(__import__("voicenote.config", fromlist=["x"]).load_config())
srv = gui.make_server(0)
print(f"PORT={srv.server_address[1]}", flush=True)
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
try:
    srv.serve_forever()
except KeyboardInterrupt:
    pass
