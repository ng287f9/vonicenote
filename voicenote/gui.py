"""本地网页界面（只用 Python 标准库）。运行：voicenote gui   或   python -m voicenote gui

只监听 127.0.0.1。因为界面能改文件、能调用你的 API key，所以对本机其它网页做了防护：
- 只接受 Host 为 127.0.0.1:端口 / localhost:端口 的请求（防 DNS rebinding）
- 所有写操作必须带自定义请求头 X-Requested-With（跨站网页发不出带这个头的请求）
- 写操作带 Origin 时必须与本机地址一致
"""
import json
import mimetypes
import re
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import config as C
from . import activity, frozen, hardware, learning, library, llm, notes, store
from . import transcript as T
from .console import setup_stdio
from .jobs import JobManager

STATIC = Path(__file__).parent / "static"
STATIC_FILES = {"app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8"}
MAX_JSON = 1 << 20
MAX_UPLOAD = 2 << 30
BACKENDS = ("local", "assemblyai", "deepgram")
AUDIO_TYPES = {".m4a": "audio/mp4", ".mp4": "audio/mp4", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".aac": "audio/aac"}
LANG_RE = re.compile(r"^(auto|multi|[a-z]{2,3}(-[A-Za-z]{2,4})?)$")

JOBS = JobManager()
STARTUP_WARNINGS = []   # 启动时发现的数据问题（数据放在程序目录里、升级前备份失败…），界面打开时显示

# 设置页可修改的项：{键: (类型, 可选值)}。secret 类的值不会发给浏览器，只告诉它“是否已设置”
SETTINGS = {
    "library_dir": ("text", None), "watch_dir": ("text", None), "backend": ("choice", BACKENDS), "language": ("text", None),
    "self_name": ("text", None), "notes_language": ("choice", tuple(notes.LANGS)),
    "device": ("choice", ("auto", "cuda", "cpu", "mps")),
    "whisper_model": ("text", None), "whisper_batch_size": ("int", (0, 64)), "whisper_cpu_threads": ("int", (0, 64)),
    "diarization": ("choice", ("auto", "on", "off")),
    "llm_provider": ("choice", ("anthropic", "openai")), "llm_model": ("text", None),
    "llm_base_url": ("text", None), "llm_api_key": ("secret", None), "llm_proofread": ("bool", None), "llm_tidy": ("bool", None),
    "llm_max_output_tokens": ("int", (256, 200000)),
    "llm_review_model": ("text", None), "llm_concurrency": ("int", (1, 16)), "llm_extra_body": ("json", None),
    "assemblyai_api_key": ("secret", None), "deepgram_api_key": ("secret", None), "hf_token": ("secret", None),
}


def settings_view(cfg: dict) -> dict:
    out = {}
    for key, (kind, _) in SETTINGS.items():
        out[key] = {"set": bool(cfg.get(key))} if kind == "secret" else cfg.get(key, "")
    return out


def apply_settings(body: dict) -> None:
    updates = {}
    for key, value in body.items():
        if key not in SETTINGS:
            raise ValueError(f"不能修改这一项：{key}")
        kind, choices = SETTINGS[key]
        if kind == "secret":
            if value is None:
                updates[key] = ""            # null = 清除
            elif not isinstance(value, str):
                raise ValueError(f"{key} 必须是字符串")
            elif value.strip():              # 空字符串 = 不修改
                updates[key] = value.strip()
            continue
        if kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{key} 必须是 true 或 false")
            updates[key] = value
            continue
        if kind == "json":
            if not isinstance(value, str):
                raise ValueError(f"{key} 必须是字符串")
            v = value.strip()
            if v:
                try:
                    obj = json.loads(v)
                except ValueError:
                    raise ValueError("「附加请求参数」不是合法的 JSON，例如 {\"thinking\": {\"type\": \"disabled\"}}") from None
                if not isinstance(obj, dict):
                    raise ValueError("「附加请求参数」必须是 JSON 对象（用 { } 括起来）")
                v = json.dumps(obj, ensure_ascii=False)
            updates[key] = v
            continue
        if kind == "int":
            lo, hi = choices
            try:
                n = int(str(value).strip())
            except ValueError:
                raise ValueError(f"{key} 必须是整数") from None
            if not lo <= n <= hi:
                raise ValueError(f"{key} 应在 {lo} 到 {hi} 之间")
            updates[key] = n
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} 必须是字符串")
        value = value.strip()
        if kind == "choice" and value not in choices:
            raise ValueError(f"{key} 只能是：{', '.join(choices)}")
        if key in ("watch_dir", "library_dir") and value and not Path(value).expanduser().is_dir():
            raise ValueError(f"文件夹不存在：{value}")
        if key == "library_dir" and value:
            value = str(Path(value).expanduser().resolve())
        if key == "language" and not LANG_RE.match(value):
            raise ValueError("语言只能是 auto / zh / en 这类代码")
        if key == "llm_base_url" and value and not re.match(r"^https?://", value):
            raise ValueError("llm_base_url 必须以 http:// 或 https:// 开头")
        if key in ("self_name", "llm_model") and not value:
            raise ValueError(f"{key} 不能为空")
        if key == "self_name":
            value = T.sanitize_name(value)
        updates[key] = value
    if updates:
        C.save_config(updates)


# 每个接口在日志里叫什么。KEY_OPS 里的成功了也记一条；其余的只在出错时记
OP_LABELS = {
    "h_state": "读取状态", "h_recordings": "刷新录音列表", "h_sync": "同步 iCloud 录音", "h_upload": "上传录音",
    "h_transcribe": "加入转录队列", "h_jobs": "读取转录进度", "h_transcripts": "读取转写稿列表", "h_transcript": "打开转写稿",
    "h_speaker": "修改说话人", "h_utterance": "修改句子", "h_reidentify": "重新识别声纹", "h_identify_rest": "识别其余句子",
    "h_llm_review": "AI 核对", "h_title": "修改录音名称", "h_note": "读取摘要 / 教练", "h_note_check": "勾选行动项",
    "h_audio": "播放音频", "h_learning": "读取学习记录", "h_rules": "修改学习词条", "h_get_settings": "读取设置",
    "h_put_settings": "修改设置", "h_get_activity": "读取日志", "h_post_activity": "记录界面报错",
    "h_llm_test": "测试大模型连接", "h_export": "导出转写稿", "h_review_progress": "读取 AI 核对进度",
    "h_delete_transcript": "删除转写稿", "h_clear_jobs": "清除已结束进度记录",
}
KEY_OPS = {"h_sync", "h_upload", "h_transcribe", "h_llm_review", "h_generate", "h_reidentify", "h_identify_rest", "h_put_settings",
           "h_delete_transcript"}
_SUB_LABELS = {"split": "拆分句子", "merge": "合并句子", "delete": "删除句子", "proofread": "标记已校对",
               "undo": "撤销", "redo": "重做", "summary": "生成会议摘要", "coach": "生成教练"}


def _op_info(name: str, path: str, groups: list) -> dict:
    """这个请求在日志里怎么写：{name, label, tid}"""
    label = OP_LABELS.get(name)
    if name in ("h_structure", "h_undo", "h_generate"):
        label = _SUB_LABELS.get(groups[-1], name)
    tid = groups[0] if path.startswith("/api/transcripts/") and groups else ""
    return {"name": name, "label": label or path, "tid": tid}


def _title_of(cfg, tid: str) -> str:
    if not tid:
        return ""
    try:
        return T.load(store.resolve_dir(cfg, tid)).get("title") or tid
    except Exception:
        return tid


def known_people(cfg: dict) -> list:
    names = set(learning.llm_context(cfg)["people"])
    names.add(cfg.get("self_name", ""))
    try:  # 声纹库里的人（没装 numpy 时跳过）
        from .voiceprint import VoiceDB
        with VoiceDB(cfg["db_path"]) as db:      # 用完就关：Windows 上没关的连接会占着 db 文件
            names.update(n for n, _, _ in db.people())
    except Exception:
        pass
    return sorted(n for n in names if n)


def _parse_range(header: str, size: int):
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):                       # bytes=-N：最后 N 个字节
        n = int(m.group(2))
        return max(size - n, 0), size - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    return (start, min(end, size - 1)) if start < size and start <= end else None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ---------------------------------------------------------------- 响应
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        if code < 300:
            self._log_ok()   # 先记日志再回复：界面一收到结果去看日志，就已经有这一条
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _error(self, code, msg):
        self.close_connection = True  # 出错时请求体可能没读完，断开连接避免下一个请求错位
        self._json({"error": msg}, code)

    def _body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_JSON:
            raise ValueError("请求太大")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise ValueError("请求内容不是合法的 JSON") from None
        if not isinstance(body, dict):
            raise ValueError("请求内容必须是 JSON 对象")
        return body

    # ---------------------------------------------------------------- 分发
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _allowed(self, method) -> bool:
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False
        if method != "GET":
            if self.headers.get("X-Requested-With") != "voicenote":
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return False
        return True

    def _dispatch(self, method):
        self._op, self._op_seen, self.log_msg, self._t0 = None, None, None, time.time()
        active_write = False
        try:
            if not self._allowed(method):
                self.close_connection = True
                self._send(403, b'{"error": "forbidden"}')
                return
            parsed = urlparse(self.path)
            path, query = parsed.path, parse_qs(parsed.query)
            if method == "GET" and path in ("/", "/index.html"):
                self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8",
                           {"Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; media-src 'self'"})
                return
            if method == "GET" and path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if method == "GET" and path.startswith("/static/") and path[8:] in STATIC_FILES:
                self._send(200, (STATIC / path[8:]).read_bytes(), STATIC_FILES[path[8:]])
                return
            for m, pattern, fn in ROUTES:
                if m == method:
                    hit = re.fullmatch(pattern, path)
                    if hit:
                        # 打开和导出旧稿也可能迁移说话人数据。
                        writes = method != "GET" or fn in (Handler.h_transcript, Handler.h_export)
                        if writes and fn is not Handler.h_quit:
                            with self.server.quit_lock:
                                if self.server.quitting:
                                    self._error(409, "VoiceNote 正在退出")
                                    return
                                self.server.active_writes += 1
                                active_write = True
                        groups = [unquote(g) if g is not None else "" for g in hit.groups()]
                        self._op = self._op_seen = _op_info(fn.__name__, path, groups)
                        fn(self, query, *groups)
                        self._log_ok()
                        return
            self._log_fail(f"没有这个接口：{method} {path}")
            self._error(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器中途取消（比如拖动播放进度条），不是错误
        except store.NotFound as e:
            self._log_fail(str(e))   # 先记日志再回复：界面显示报错时，日志里已经有了
            self._safe_error(404, str(e))
        except store.MergeConflict as e:
            self._json({"error": str(e), "conflict": e.info}, 409)   # 只是请用户确认要不要合并，不算报错
        except store.Stale as e:
            self._log_fail(str(e))
            self._json({"error": str(e), "stale": True}, 409)
        except llm.LLMNotConfigured as e:
            self._log_fail(str(e))
            self._safe_error(400, str(e))
        except llm.LLMError as e:
            self._log_fail(str(e))
            self._safe_error(502, str(e))
        except ValueError as e:
            self._log_fail(str(e))
            self._safe_error(400, str(e))
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self._log_fail(f"内部错误 {type(e).__name__}: {e}")
            self._safe_error(500, "内部错误，详情见「日志」或运行 voicenote 的终端")
        finally:
            if active_write:
                with self.server.quit_lock:
                    self.server.active_writes -= 1

    # ---------------------------------------------------------------- 日志
    def _log_ok(self):
        op, self._op = self._op, None   # 每个请求只记一次
        if op and op["name"] in KEY_OPS:
            cfg = C.load_config()
            activity.log(cfg, op["label"], self.log_msg or "完成", target=_title_of(cfg, op["tid"]),
                         secs=time.time() - self._t0)

    def _log_fail(self, message: str):
        """出错的请求都记一条（被拒绝的跨站请求不记，免得别的网页能往日志里灌东西）"""
        op = self._op or getattr(self, "_op_seen", None) or {"label": "请求", "tid": ""}
        try:
            cfg = C.load_config()
            activity.error(cfg, op["label"], message, target=_title_of(cfg, op["tid"]), secs=time.time() - self._t0)
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def _safe_error(self, code, msg):
        try:
            self._error(code, msg)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ---------------------------------------------------------------- 录音与转写任务
    def h_state(self, q):
        cfg = C.load_config()
        self._json({"llm_configured": bool(cfg.get("llm_api_key")), "backend": cfg["backend"],
                    "self_name": cfg["self_name"], "notes_language": cfg["notes_language"],
                    "language": cfg["language"], "warnings": list(STARTUP_WARNINGS),
                    # 界面按平台改文案：Windows 没有语音备忘录/iCloud，「同步」按钮就是重新扫描
                    "platform": sys.platform, "can_sync_icloud": sys.platform == "darwin",
                    "hardware": hardware.cached(cfg)})

    def h_hardware(self, q):
        """探测本机硬件（要不要用 GPU、批多大）。refresh=1 时跑一次真实的 torch 探测，
        这样才能确定显卡；探测放在子进程里，网页进程自己不 import torch（省内存、不占显存）。"""
        cfg = C.load_config()
        if (q.get("refresh") or ["0"])[0] in ("1", "true", "yes"):
            code, out, err = _run_hw_probe()
            if code != 0:
                activity.error(cfg, "探测硬件", (err or out or "").strip()[-500:] or f"退出码 {code}")
                self._json({"ok": False, "error": (err or out or "").strip()[-500:], "hardware": hardware.cached(cfg)})
                return
            try:
                info = json.loads(out.strip().splitlines()[-1])
            except (ValueError, IndexError):
                info = hardware.cached(cfg)
            self._json({"ok": True, "hardware": info})
            return
        self._json({"ok": True, "hardware": hardware.cached(cfg)})

    def h_quit(self, q):
        if self._body_json().get("confirm") is not True:
            raise ValueError("请确认退出 VoiceNote")
        with self.server.quit_lock:
            if self.server.quitting:
                self._error(409, "VoiceNote 正在退出")
                return
            if self.server.active_writes:
                self._error(409, "有上传、保存或其他操作正在进行，请完成后再退出")
                return
            if not JOBS.close(only_idle=True):
                self._error(409, "还有转写任务正在进行或排队，请完成后再退出")
                return
            self.server.quitting = True
        try:
            self.close_connection = True
            self._json({"ok": True})
        finally:
            self.server.shutdown()    # HTTP 请求线程可以结束主线程的 serve_forever()

    def h_hide_recordings(self, q):
        from . import editing
        body = self._body_json()
        res = editing.hide_recordings(C.load_config(), body.get("ids", []),
                                      confirm=body.get("confirm"), restore=body.get("restore") is True)
        self._json(res)

    def h_editing(self, q, tid, operation):
        from . import editing
        cfg, body = C.load_config(), self._body_json()
        if operation == "delete-selected":
            result = editing.delete_selected(cfg, tid, body.get("ids"), body.get("rev"), body.get("confirm"))
        elif operation == "replace-preview":
            result = editing.replace_preview(cfg, tid, body.get("find"), body.get("replacement"),
                                             body.get("match_case", False))
        elif operation == "retranscribe-preview":
            manager = JOBS
            manager.reserve_retranscription()
            try:
                result = editing.retranscribe_preview(cfg, tid, body.get("ids"))
            finally:
                manager.release_retranscription()
        else:
            result = editing.apply_plan(cfg, tid, body.get("token"), body.get("confirm"))
        self._json(result)

    def h_recordings(self, q):
        self._json(library.scan(C.load_config(), download=q.get("download") == ["1"]))

    def h_sync(self, q):
        cfg = C.load_config()
        res = library.scan(cfg, download=True, mark_seen=True)
        self.log_msg = f"共 {len(res['items'])} 条录音，{res.get('new_count', 0)} 条新的、未转录"
        for w in res.get("warnings") or []:   # 同步中的问题（找不到文件夹、下载失败）单独记成报错
            activity.error(cfg, "同步 iCloud 录音", w)
        self._json(res)

    def h_upload(self, q):
        cfg = C.load_config()
        name = Path((q.get("name") or ["audio.m4a"])[0]).name
        suffix = Path(name).suffix.lower()
        if suffix not in library.AUDIO_EXT:
            raise ValueError(f"不支持的音频格式：{suffix or '(无扩展名)'}")
        size = int(self.headers.get("Content-Length") or 0)
        if size <= 0 or size > MAX_UPLOAD:
            raise ValueError("文件为空或超过 2GB")
        up = library.upload_dir(cfg)
        up.mkdir(parents=True, exist_ok=True)
        stem = T.sanitize_name(Path(name).stem)[:60]
        dest, n = up / f"{stem}{suffix}", 1
        while dest.exists():
            n += 1
            dest = up / f"{stem} ({n}){suffix}"
        tmp = dest.with_name("." + dest.name + ".part")
        try:
            left = size
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise ValueError("上传中断")
                    f.write(chunk)
                    left -= len(chunk)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        self.log_msg = f"{dest.name}（{size / 1048576:.1f} MB）"
        self._json({"ok": True, "name": dest.name})

    def h_transcribe(self, q):
        cfg = C.load_config()
        body = self._body_json()
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids:
            raise ValueError("请先选择要转录的录音")
        backend, language = body.get("backend") or "", body.get("language") or ""
        if backend and backend not in BACKENDS:
            raise ValueError(f"未知的转写引擎：{backend}")
        if language and not LANG_RE.match(str(language)):
            raise ValueError("语言只能是 auto / zh / en 这类代码")
        n = body.get("num_speakers")
        if n not in (None, "", 0) and not (isinstance(n, int) and 1 <= n <= 20):
            raise ValueError("说话人数应为 1–20 的整数")
        by_id = {i["id"]: i for i in library.scan(cfg)["items"]}
        todo, skipped = [], []
        for rid in ids:
            it = by_id.get(rid)
            if not it:
                skipped.append({"id": rid, "reason": "找不到这条录音"})
            elif it["transcript_id"]:
                skipped.append({"id": rid, "reason": "已经转录过"})
            elif it["state"] != "ready":
                skipped.append({"id": rid, "reason": "还在同步中，稍后再试"})
            else:
                todo.append(it)
        created = JOBS.submit(todo, backend=backend, language=language, num_speakers=n or None)
        names = "、".join(j["title"] for j in created[:10]) + ("…" if len(created) > 10 else "")
        self.log_msg = f"{len(created)} 条" + (f"：{names}" if names else "") + \
            (f"（跳过 {len(skipped)} 条：" + "；".join(sorted({x['reason'] for x in skipped})) + "）" if skipped else "") + \
            (f"，引擎 {backend}" if backend else "")
        self._json({"created": len(created), "skipped": skipped})

    def h_jobs(self, q):
        self._json({"jobs": JOBS.snapshot(C.load_config()), "now": time.time()})

    def h_clear_jobs(self, q):
        """清除已结束的进度记录；不影响排队 / 运行中的任务，也不删除录音或转写稿。"""
        cleared = JOBS.clear_finished()
        self.log_msg = f"清除了 {cleared} 条已结束进度记录"
        self._json({"cleared": cleared})

    # ---------------------------------------------------------------- 转写稿
    def h_transcripts(self, q):
        self._json({"items": store.list_transcripts(C.load_config())})

    def h_transcript(self, q, tid):
        cfg = C.load_config()
        data = store.get(cfg, tid)
        self._json({"data": data, "notes": notes.status(store.resolve_dir(cfg, tid), data),
                    "people": known_people(cfg), "self_name": cfg["self_name"],
                    "notes_language": cfg["notes_language"]})

    def h_speaker(self, q, tid):
        body = self._body_json()
        res = store.rename_speaker(C.load_config(), tid, str(body.get("speaker", "")), body.get("name"),
                                   merge=body.get("merge") is True)
        self._json(res)

    # 路径里的数字是“句子编号 id”（不是第几句）；浏览器页面过期时，按位置会改到别的句子
    def h_utterance(self, q, tid, uid):
        body, cfg = self._body_json(), C.load_config()
        if "text" in body:
            res = store.edit_utterance(cfg, tid, int(uid), body["text"], expect=body.get("expect"))
        elif "speaker_name" in body:
            res = store.reassign_utterance(cfg, tid, int(uid), body["speaker_name"])
        else:
            raise ValueError("需要 text 或 speaker_name")
        self._json(res)

    def h_structure(self, q, tid, uid, op):
        body, cfg = self._body_json(), C.load_config()
        if op == "merge":
            res = store.merge_with_previous(cfg, tid, int(uid), prev=body.get("prev"))
        elif op == "delete":
            res = store.delete_utterance(cfg, tid, int(uid))
        elif op == "proofread":
            res = store.mark_proofread(cfg, tid, int(uid))
        else:
            res = store.split_utterance(cfg, tid, int(uid), body.get("left"), body.get("right"), expect=body.get("expect"))
        self._json(res)

    def h_reidentify(self, q, tid):
        self._body_json()
        res = store.reidentify(C.load_config(), tid)
        self.log_msg = f"{len(res.get('changes') or [])} 位说话人有变化" + \
            (f"；提醒：{'；'.join(str(w) for w in res['warnings'])}" if res.get("warnings") else "")
        self._json(res)

    def h_identify_rest(self, q, tid):
        body = self._body_json()
        res = store.identify_rest(C.load_config(), tid, body.get("upto"))
        self.log_msg = (f"参照 {res.get('references', 0)} 句，检查 {res.get('checked', 0)} 句，改了 {len(res.get('changes') or [])} 句，"
                        f"拿不准 {res.get('uncertain', 0)} 句")
        self._json(res)

    def h_llm_review(self, q, tid):
        self._body_json()
        res = store.llm_review(C.load_config(), tid)
        st = res.get("stats") or {}
        self.log_msg = (f"模型 {res.get('model')}：整理 {st.get('changed', 0)} 句，多断出 {st.get('split', 0)} 句，删掉 {st.get('removed', 0)} 句；"
                        f"按学习记录修正 {len(res.get('fixes') or [])} 句" + (f"；{res['already']} 句上次已整理过，跳过" if res.get("already") else ""))
        sk = res.get("skipped")
        if sk:
            self.log_msg += f"。没有全部完成：{sk['tidy']} 句没整理、{sk['proofread']} 句没核对（{sk['reason']}）"
        self._json(res)

    def h_review_progress(self, q, tid):
        store.resolve_dir(C.load_config(), tid)
        self._json(store.review_progress(tid))

    def h_undo(self, q, tid, op):
        body = self._body_json()
        cfg = C.load_config()
        seq = body.get("expected_seq")
        if seq is not None and (type(seq) is not int or seq < 1):
            raise ValueError("撤销步骤编号无效")
        self._json(store.undo(cfg, tid, seq) if op == "undo" else store.redo(cfg, tid))

    def h_title(self, q, tid):
        body = self._body_json()
        self._json(store.rename_title(C.load_config(), tid, body.get("title")))

    def h_delete_transcript(self, q, tid):
        """永久删除转写稿。只删转写稿，不碰「语音备忘录」里的录音"""
        body = self._body_json()
        if body.get("confirm") is not True:
            raise ValueError("删除需要确认（confirm: true）")
        cfg = C.load_config()
        d = store.resolve_dir(cfg, tid)   # 先确认它存在
        data = T.load(d)
        title, rec_id = data.get("title") or tid, data.get("rec_id")
        if rec_id and any(j["rec_id"] == rec_id and j["status"] in ("queued", "running") for j in JOBS.snapshot()):
            raise ValueError("这条录音正在转录，等转录完成再删除")
        res = store.delete_transcript(cfg, tid)
        self.log_msg = f"永久删除了转写稿「{title}」（声纹 {res['voiceprints_removed']} 条）；录音没有动"
        self._json(res)

    def h_generate(self, q, tid, kind):
        cfg, body = C.load_config(), self._body_json()
        d = store.resolve_dir(cfg, tid)
        if kind == "summary":
            lang = body.get("language") or cfg["notes_language"]
            res = notes.generate(cfg, d, "summary", lang)
            self.log_msg = f"{notes.LANGS.get(lang, lang)}，模型 {cfg.get('llm_model')}"
        else:  # 教练没有语言选项：按你说的话决定
            me = T.sanitize_name(body["me"]) if str(body.get("me") or "").strip() else ""
            res = notes.generate(cfg, d, "coach", me=me)
            self.log_msg = f"分析「{res['meta'].get('speaker', me)}」的发言，模型 {cfg.get('llm_model')}"
            if me and me != cfg["self_name"]:
                C.save_config({"self_name": me})  # 生成成功后才记住“分析谁的发言”
        self._json({**res, "notes": notes.status(d, T.load(d))})

    def h_note(self, q, tid, kind, lang):
        cfg = C.load_config()
        d = store.resolve_dir(cfg, tid)
        note = notes.read(d, kind, lang)
        if note is None:
            raise store.NotFound("还没有生成")
        if not q.get("download"):
            self._json(note)
            return
        title = T.sanitize_name(T.load(d).get("title", tid))
        suffix = kind if kind == "coach" else f"{kind}.{lang}"
        self._send(200, note["markdown"].encode("utf-8"), "text/markdown; charset=utf-8",
                   {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(f"{title}.{suffix}.md")})

    def h_export(self, q, tid):
        """把转写稿导出成 Markdown（现在保存着的内容，包括你的修改）。?download=1 作为文件下载；?timestamps=0 不带时间"""
        cfg = C.load_config()
        data = store.get(cfg, tid)
        text = T.export_md(data, timestamps=(q.get("timestamps") or ["1"])[0] != "0")
        if not q.get("download"):
            self._send(200, text.encode("utf-8"), "text/markdown; charset=utf-8")
            return
        title = T.sanitize_name(data.get("title") or tid)
        self._send(200, text.encode("utf-8"), "text/markdown; charset=utf-8",
                   {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(f"{title}.transcript.md")})

    def h_note_check(self, q, tid, lang):
        """在摘要里勾选 / 取消勾选一条行动项（直接写回 summary.<语言>.md）"""
        cfg, body = C.load_config(), self._body_json()
        d = store.resolve_dir(cfg, tid)
        self._json(notes.set_check(d, lang, body.get("line"), body.get("checked"), body.get("expect")))

    def h_audio(self, q, tid):
        cfg = C.load_config()
        d = store.resolve_dir(cfg, tid)
        p = store.audio_path(d, T.load(d), cfg)
        if p is None:
            raise store.NotFound("没有可播放的音频")
        size = p.stat().st_size
        ctype = AUDIO_TYPES.get(p.suffix.lower()) or mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        start, end, code = 0, size - 1, 200
        if rng:  # Safari 播放音频必须支持 Range
            parsed = _parse_range(rng, size)
            if parsed is None:
                self._send(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
                return
            (start, end), code = parsed, 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(p, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # ---------------------------------------------------------------- 学习、设置
    def h_learning(self, q):
        self._json(learning.snapshot(C.load_config()))

    def h_rules(self, q):
        body, cfg = self._body_json(), C.load_config()
        learning.rule_action(cfg, str(body.get("action", "")), str(body.get("wrong", "")),
                             str(body.get("right", "")), body.get("enabled"))
        self._json(learning.snapshot(cfg))

    def h_get_settings(self, q):
        self._json(settings_view(C.load_config()))

    def h_put_settings(self, q):
        body = self._body_json()
        before = C.load_config()
        apply_settings(body)
        after = C.load_config()
        changed = []
        for k in body:   # 只记改了哪几项；密钥只写“已更新 / 已清除”，不写值
            if before.get(k) == after.get(k):
                continue
            if SETTINGS[k][0] == "secret":
                changed.append(f"{k}（{'已更新' if after.get(k) else '已清除'}）")
            else:
                changed.append(f"{k} = {after.get(k)}")
        self.log_msg = "改了：" + "；".join(changed) if changed else "没有改动"
        self._json(settings_view(after))

    def h_llm_test(self, q):
        """用设置页里现在填的值（还没保存也行）测试大模型接口。API key 留空 = 用已保存的。不保存任何东西"""
        body = self._body_json()
        cfg = C.load_config()
        test = dict(cfg)
        for key in ("llm_provider", "llm_model", "llm_base_url", "llm_api_key", "llm_extra_body"):
            if key not in body:
                continue
            v = body[key]
            if not isinstance(v, str):
                raise ValueError(f"{key} 必须是字符串")
            v = v.strip()
            if key == "llm_api_key" and not v:
                continue                      # 留空：用已保存的 key
            if key == "llm_provider" and v not in SETTINGS["llm_provider"][1]:
                raise ValueError("大模型接口只能是：" + "、".join(SETTINGS["llm_provider"][1]))
            if key == "llm_base_url" and v and not re.match(r"^https?://", v):
                raise ValueError("接口地址必须以 http:// 或 https:// 开头")
            test[key] = v
        res = llm.ping(test)
        res["key_source"] = "填写的" if str(body.get("llm_api_key") or "").strip() else ("已保存的" if cfg.get("llm_api_key") else "无")
        line = f"{res['provider']} / {res['model'] or '（未填模型）'} @ {res['url']}：{res['message']}"
        if res["ok"]:
            activity.log(cfg, "测试大模型连接", line, secs=res["ms"] / 1000)
        else:
            activity.error(cfg, "测试大模型连接", line + (f"（{res['hint']}）" if res["hint"] else ""), secs=res["ms"] / 1000)
        self._json(res)

    def h_get_activity(self, q):
        cfg = C.load_config()
        try:
            limit = max(1, min(int((q.get("limit") or ["300"])[0]), 1000))
        except ValueError:
            limit = 300
        self._json({"items": activity.recent(cfg, limit, errors_only=(q.get("errors") or [""])[0] == "1"),
                    "path": str(activity._dir(cfg) / "activity.jsonl")})

    def h_post_activity(self, q):
        """界面里自己发现的报错（比如音频播放不了），没有经过服务器，由界面报上来"""
        body = self._body_json()
        msg = body.get("message")
        if not isinstance(msg, str) or not msg.strip():
            raise ValueError("message 不能为空")
        op = body.get("op") if isinstance(body.get("op"), str) else ""
        activity.error(C.load_config(), ("界面：" + op.strip())[:60] if op.strip() else "界面", msg)
        self._json({"ok": True})


ROUTES = [
    ("GET", r"/api/state", Handler.h_state),
    ("GET", r"/api/hardware", Handler.h_hardware),
    ("POST", r"/api/quit", Handler.h_quit),
    ("POST", r"/api/recordings/hide", Handler.h_hide_recordings),
    ("POST", r"/api/transcripts/([^/]+)/(delete-selected|replace-preview|retranscribe-preview|apply-preview)", Handler.h_editing),
    ("GET", r"/api/recordings", Handler.h_recordings),
    ("POST", r"/api/sync", Handler.h_sync),
    ("POST", r"/api/upload", Handler.h_upload),
    ("POST", r"/api/transcribe", Handler.h_transcribe),
    ("GET", r"/api/jobs", Handler.h_jobs),
    ("DELETE", r"/api/jobs/completed", Handler.h_clear_jobs),
    ("GET", r"/api/transcripts", Handler.h_transcripts),
    ("GET", r"/api/transcripts/([^/]+)", Handler.h_transcript),
    ("PATCH", r"/api/transcripts/([^/]+)/speaker", Handler.h_speaker),
    ("PATCH", r"/api/transcripts/([^/]+)/utterance/(\d+)", Handler.h_utterance),
    ("POST", r"/api/transcripts/([^/]+)/(summary|coach)", Handler.h_generate),
    ("POST", r"/api/transcripts/([^/]+)/utterance/(\d+)/(split|merge|delete|proofread)", Handler.h_structure),
    ("POST", r"/api/transcripts/([^/]+)/reidentify", Handler.h_reidentify),
    ("POST", r"/api/transcripts/([^/]+)/identify-rest", Handler.h_identify_rest),
    ("POST", r"/api/transcripts/([^/]+)/llm-review", Handler.h_llm_review),
    ("GET", r"/api/transcripts/([^/]+)/llm-review/progress", Handler.h_review_progress),
    ("POST", r"/api/transcripts/([^/]+)/(undo|redo)", Handler.h_undo),
    ("PATCH", r"/api/transcripts/([^/]+)/title", Handler.h_title),
    ("POST", r"/api/transcripts/([^/]+)/delete", Handler.h_delete_transcript),
    ("GET", r"/api/transcripts/([^/]+)/note/(summary|coach)(?:/(zh|en))?", Handler.h_note),
    ("POST", r"/api/transcripts/([^/]+)/note/summary/(zh|en)/check", Handler.h_note_check),
    ("GET", r"/api/transcripts/([^/]+)/export", Handler.h_export),
    ("GET", r"/api/transcripts/([^/]+)/audio", Handler.h_audio),
    ("GET", r"/api/learning", Handler.h_learning),
    ("POST", r"/api/learning/rules", Handler.h_rules),
    ("GET", r"/api/settings", Handler.h_get_settings),
    ("PUT", r"/api/settings", Handler.h_put_settings),
    ("POST", r"/api/llm/test", Handler.h_llm_test),
    ("GET", r"/api/activity", Handler.h_get_activity),
    ("POST", r"/api/activity", Handler.h_post_activity),
]


class VoiceNoteServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port):
        self.quit_lock = threading.Lock()
        self.active_writes = 0
        self.quitting = False
        super().__init__(("127.0.0.1", port), Handler)


def _run_hw_probe(timeout=120) -> tuple:
    """在子进程里探测硬件：网页进程不 import torch（省内存，也不提前占住显存）"""
    from .console import child_env
    try:
        r = subprocess.run(frozen.module_argv("hardware_probe"),
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, env=child_env(),
                           creationflags=0x08000000 if sys.platform == "win32" else 0)
        return r.returncode, r.stdout or "", r.stderr or ""
    except (OSError, subprocess.SubprocessError) as e:
        return 1, "", f"{type(e).__name__}: {e}"


def make_server(port: int) -> VoiceNoteServer:
    return VoiceNoteServer(port)


def serve(port=None, open_browser=True):
    setup_stdio()          # Windows 控制台是 GBK：先把标准流换成 UTF-8，否则带符号的提示会崩
    cfg = C.load_config()
    port = port or int(cfg.get("gui_port", 8778))
    srv = make_server(port)
    url = f"http://127.0.0.1:{port}"
    print(f"VoiceNote 已启动：{url}（Ctrl+C 退出）")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        srv.server_close()
