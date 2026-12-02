"""测试用的小工具：隔离的配置目录、假的大模型服务、造一份转写稿。只用标准库。

用法：python -m unittest discover -s tests -p "test_app_*.py" -v
（tests/test_core.py 是需要 ffmpeg / numpy 的集成脚本，不在这里面。）
"""
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY", "ASSEMBLYAI_API_KEY", "DEEPGRAM_API_KEY", "HF_TOKEN"):
    os.environ.pop(_k, None)   # 测试绝不能碰到真的大模型

from voicenote import config as C  # noqa: E402
from voicenote import llm as _llm  # noqa: E402
from voicenote import transcript as T  # noqa: E402

_llm.RETRY_WAIT = 0   # 测试里重试不用等


class FakeLLMServer:
    """假的大模型服务（Anthropic Messages 格式）。handler(system, user) -> 返回字典（会被序列化成 JSON 文本）。
    也可以返回 ("raw", 文本) 或 ("status", 状态码, 内容) 来模拟异常。"""

    def __init__(self, handler):
        self.calls = []
        self.headers = []   # 每次请求的请求头（看用的是哪个 key）
        self.local = threading.local()   # handler 里用 srv.local.body 读“这一次”的请求（并发时 calls[-1] 不一定是自己）
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls.append(body)
                outer.local.body = body
                outer.headers.append({k.lower(): v for k, v in self.headers.items()})
                if "messages" in body and body["messages"] and body.get("system") is not None:
                    system, user = body["system"], body["messages"][0]["content"]
                else:   # OpenAI 格式
                    system, user = body["messages"][0]["content"], body["messages"][1]["content"]
                out = handler(system, user)
                if isinstance(out, tuple) and out[0] == "drop":   # 不回复就断开（模拟网关中途掐断）
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                if isinstance(out, tuple) and out[0] == "sleep":   # 拖很久才回复（模拟网关 / 模型很慢）
                    import time
                    time.sleep(out[1])
                    out = out[2]
                status, stop = 200, "end_turn"
                if isinstance(out, tuple) and out[0] == "status":
                    status, payload = out[1], out[2]
                elif isinstance(out, tuple) and out[0] == "raw":
                    payload = {"content": [{"type": "text", "text": out[1]}], "stop_reason": "end_turn"}
                elif isinstance(out, tuple) and out[0] == "truncated":
                    payload = {"content": [{"type": "text", "text": out[1]}], "stop_reason": "max_tokens"}
                else:
                    text = json.dumps(out, ensure_ascii=False)
                    payload = {"content": [{"type": "text", "text": text}], "stop_reason": stop,
                               "choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass   # 客户端已经不等了（超时测试）

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)   # 可以同时处理几个请求（测并发）
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def tidy_handler(table=None):
    """整理口语的假回复：table 里有的句子按 table 返回，其余原样加个句号。核对（Vocabulary 开头）返回没有改动"""
    table = table or {}

    def h(system, user):
        if user.startswith("Lines:"):
            items = []
            for m in re.finditer(r"\[#(\d+)\] (.*)", user):
                t = m.group(2)
                items.append({"id": int(m.group(1)), "sentences": table.get(t, [t])})
            return {"items": items}
        return {"fixes": []}
    return h


class AppTestCase(unittest.TestCase):
    """每个测试一个独立的配置和数据目录；默认不配置大模型"""

    llm_server = None

    def setUp(self):
        _llm._BUDGET.clear()   # 每个测试从默认的输出额度开始
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_config = C.CONFIG_PATH
        C.CONFIG_PATH = self.tmp / "home" / "config.json"
        self.write_config()
        self.cfg = C.load_config()

    def tearDown(self):
        C.CONFIG_PATH = self._old_config
        if self.llm_server:
            self.llm_server.close()
            self.llm_server = None
        self._stop_background()
        self._cleanup_tmp()

    # ---- 后台线程 / 对象：测试结束时必须先让它们停下来，再删临时目录
    # （否则它们还在往临时目录写文件，删目录会遇到 “Directory not empty”，在慢的 CI 机器上让随便哪个测试偶发失败）
    def stop_later(self, closer, label=""):
        """登记一个测试结束时要调用的“停止”函数（比如 jm.close）。按登记的相反顺序调用"""
        self.__dict__.setdefault("_closers", []).append((closer, label or getattr(closer, "__qualname__", "?")))
        return closer

    def job_manager(self, **kw):
        """创建一个 JobManager 并登记：测试结束时自动 close（等 worker 退出）"""
        from voicenote.jobs import JobManager
        jm = JobManager(**kw)
        self.stop_later(lambda: jm.close(timeout=10), "JobManager")
        return jm

    def _stop_background(self):
        problems = []
        for closer, label in reversed(self.__dict__.get("_closers", [])):
            try:
                closer()
            except Exception as e:                       # 停不下来：记下来，清理完目录之后让测试失败并说清楚是谁
                problems.append(f"{label}: {type(e).__name__}: {e}")
        for t in self.__dict__.get("background_threads", []):
            t.join(timeout=5)
            if t.is_alive():
                problems.append(f"线程 {t.name} 5 秒内没有退出")
        self._bg_problems = problems

    def _cleanup_tmp(self):
        import shutil
        import time as _t
        last = None
        for _ in range(20):                              # 后台线程刚收尾时还可能有最后一次写入：重试几次，仍失败再报错
            try:
                shutil.rmtree(self._tmp.name)
                last = None
                break
            except FileNotFoundError:
                last = None
                break
            except OSError as e:
                last = e
                _t.sleep(0.05)
        try:
            self._tmp.cleanup()
        except OSError:
            pass
        if last is not None:
            raise last
        if self._bg_problems:
            raise AssertionError("测试结束时后台资源没有正常停下：" + "；".join(self._bg_problems))

    def write_config(self, **extra):
        conf = {"output_dir": str(self.tmp / "out"), "db_path": str(self.tmp / "db.sqlite"),
                "learning_dir": str(self.tmp / "learning"), "upload_dir": str(self.tmp / "up"), "log_dir": str(self.tmp / "logs"), "backup_dir": str(self.tmp / "backups"),
                "watch_dir": str(self.tmp / "memos"), "llm_tidy": False, "llm_proofread": False,
                "self_name": "周瑜", "llm_model": "m", **extra}
        C.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        C.CONFIG_PATH.write_text(json.dumps(conf), encoding="utf-8")
        self.cfg = C.load_config()

    def use_llm(self, handler, **extra):
        self.llm_server = FakeLLMServer(handler)
        self.write_config(llm_api_key="k", llm_base_url=self.llm_server.url, **extra)
        return self.llm_server

    def make(self, tid, texts, speakers=None, speaker_of=None, **extra):
        """造一份转写稿，每句 10 秒一格。texts 里的元素可以是字符串，或带字段的 dict"""
        d = self.tmp / "out" / tid
        d.mkdir(parents=True, exist_ok=True)
        utts = []
        for i, t in enumerate(texts):
            u = {"speaker": (speaker_of or (lambda i: "S1"))(i), "start": i * 10, "end": i * 10 + 8}
            u.update(t if isinstance(t, dict) else {"text": t})
            utts.append(u)
        data = {"title": tid, "source": "x", "language": "zh", "recorded": "2026-11-30T07:00:00", "rev": 0,
                "duration": len(texts) * 10, "created": "2026", "embedding_model": "m", "utterances": utts,
                "speakers": speakers or {"S1": {"name": "周瑜", "confirmed": True}}, **extra}
        T.save(d, data)
        return d

    def load(self, tid):
        return T.load(self.tmp / "out" / tid)

    def texts(self, tid):
        return [u["text"] for u in self.load(tid)["utterances"]]
