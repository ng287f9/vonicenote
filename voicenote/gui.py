"""本地网页界面（只用 Python 标准库）。运行：voicenote gui   或   python -m voicenote gui

只监听 127.0.0.1。因为界面能改文件、能调用你的 API key，所以对本机其它网页做了防护：
- 只接受 Host 为 127.0.0.1:端口 / localhost:端口 的请求（防 DNS rebinding）
- 所有写操作必须带自定义请求头 X-Requested-With（跨站网页发不出带这个头的请求）
- 写操作带 Origin 时必须与本机地址一致
"""
import json
import mimetypes
import re
import sys
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import config as C
from . import learning, library, llm, notes, store
from . import transcript as T
from .jobs import JobManager

STATIC = Path(__file__).parent / "static"
STATIC_FILES = {"app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8"}
MAX_JSON = 1 << 20
MAX_UPLOAD = 2 << 30
BACKENDS = ("local", "assemblyai", "deepgram")
AUDIO_TYPES = {".m4a": "audio/mp4", ".mp4": "audio/mp4", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".aac": "audio/aac"}
LANG_RE = re.compile(r"^(auto|multi|[a-z]{2,3}(-[A-Za-z]{2,4})?)$")

JOBS = JobManager()

# 设置页可修改的项：{键: (类型, 可选值)}。secret 类的值不会发给浏览器，只告诉它“是否已设置”
SETTINGS = {
    "watch_dir": ("text", None), "backend": ("choice", BACKENDS), "language": ("text", None),
    "self_name": ("text", None), "notes_language": ("choice", tuple(notes.LANGS)),
    "llm_provider": ("choice", ("anthropic", "openai")), "llm_model": ("text", None),
    "llm_base_url": ("text", None), "llm_api_key": ("secret", None), "llm_proofread": ("bool", None), "llm_tidy": ("bool", None),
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
        if not isinstance(value, str):
            raise ValueError(f"{key} 必须是字符串")
        value = value.strip()
        if kind == "choice" and value not in choices:
            raise ValueError(f"{key} 只能是：{', '.join(choices)}")
        if key == "watch_dir" and value and not Path(value).expanduser().is_dir():
            raise ValueError(f"文件夹不存在：{value}")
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


def known_people(cfg: dict) -> list:
    names = set(learning.llm_context(cfg)["people"])
    names.add(cfg.get("self_name", ""))
    try:  # 声纹库里的人（没装 numpy 时跳过）
        from .voiceprint import VoiceDB
        names.update(n for n, _, _ in VoiceDB(cfg["db_path"]).people())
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
                        fn(self, query, *[unquote(g) if g is not None else "" for g in hit.groups()])
                        return
            self._error(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器中途取消（比如拖动播放进度条），不是错误
        except store.NotFound as e:
            self._safe_error(404, str(e))
        except store.MergeConflict as e:
            self._json({"error": str(e), "conflict": e.info}, 409)
        except store.Stale as e:
            self._json({"error": str(e), "stale": True}, 409)
        except llm.LLMNotConfigured as e:
            self._safe_error(400, str(e))
        except llm.LLMError as e:
            self._safe_error(502, str(e))
        except ValueError as e:
            self._safe_error(400, str(e))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._safe_error(500, "内部错误，详情见运行 voicenote 的终端")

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
                    "language": cfg["language"]})

    def h_recordings(self, q):
        self._json(library.scan(C.load_config()))

    def h_sync(self, q):
        self._json(library.scan(C.load_config(), download=True, mark_seen=True))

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
        self._json({"created": len(created), "skipped": skipped})

    def h_jobs(self, q):
        self._json({"jobs": JOBS.snapshot()})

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
        self._json(store.reidentify(C.load_config(), tid))

    def h_identify_rest(self, q, tid):
        body = self._body_json()
        self._json(store.identify_rest(C.load_config(), tid, body.get("upto")))

    def h_llm_review(self, q, tid):
        self._body_json()
        self._json(store.llm_review(C.load_config(), tid))

    def h_undo(self, q, tid, op):
        self._body_json()
        cfg = C.load_config()
        self._json(store.undo(cfg, tid) if op == "undo" else store.redo(cfg, tid))

    def h_title(self, q, tid):
        body = self._body_json()
        self._json(store.rename_title(C.load_config(), tid, body.get("title")))

    def h_generate(self, q, tid, kind):
        cfg, body = C.load_config(), self._body_json()
        d = store.resolve_dir(cfg, tid)
        if kind == "summary":
            lang = body.get("language") or cfg["notes_language"]
            res = notes.generate(cfg, d, "summary", lang)
        else:  # 教练没有语言选项：按你说的话决定
            me = T.sanitize_name(body["me"]) if str(body.get("me") or "").strip() else ""
            res = notes.generate(cfg, d, "coach", me=me)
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

    def h_note_check(self, q, tid, lang):
        """在摘要里勾选 / 取消勾选一条行动项（直接写回 summary.<语言>.md）"""
        cfg, body = C.load_config(), self._body_json()
        d = store.resolve_dir(cfg, tid)
        self._json(notes.set_check(d, lang, body.get("line"), body.get("checked"), body.get("expect")))

    def h_audio(self, q, tid):
        cfg = C.load_config()
        d = store.resolve_dir(cfg, tid)
        p = store.audio_path(d, T.load(d))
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
        apply_settings(self._body_json())
        self._json(settings_view(C.load_config()))


ROUTES = [
    ("GET", r"/api/state", Handler.h_state),
    ("GET", r"/api/recordings", Handler.h_recordings),
    ("POST", r"/api/sync", Handler.h_sync),
    ("POST", r"/api/upload", Handler.h_upload),
    ("POST", r"/api/transcribe", Handler.h_transcribe),
    ("GET", r"/api/jobs", Handler.h_jobs),
    ("GET", r"/api/transcripts", Handler.h_transcripts),
    ("GET", r"/api/transcripts/([^/]+)", Handler.h_transcript),
    ("PATCH", r"/api/transcripts/([^/]+)/speaker", Handler.h_speaker),
    ("PATCH", r"/api/transcripts/([^/]+)/utterance/(\d+)", Handler.h_utterance),
    ("POST", r"/api/transcripts/([^/]+)/(summary|coach)", Handler.h_generate),
    ("POST", r"/api/transcripts/([^/]+)/utterance/(\d+)/(split|merge|delete|proofread)", Handler.h_structure),
    ("POST", r"/api/transcripts/([^/]+)/reidentify", Handler.h_reidentify),
    ("POST", r"/api/transcripts/([^/]+)/identify-rest", Handler.h_identify_rest),
    ("POST", r"/api/transcripts/([^/]+)/llm-review", Handler.h_llm_review),
    ("POST", r"/api/transcripts/([^/]+)/(undo|redo)", Handler.h_undo),
    ("PATCH", r"/api/transcripts/([^/]+)/title", Handler.h_title),
    ("GET", r"/api/transcripts/([^/]+)/note/(summary|coach)(?:/(zh|en))?", Handler.h_note),
    ("POST", r"/api/transcripts/([^/]+)/note/summary/(zh|en)/check", Handler.h_note_check),
    ("GET", r"/api/transcripts/([^/]+)/audio", Handler.h_audio),
    ("GET", r"/api/learning", Handler.h_learning),
    ("POST", r"/api/learning/rules", Handler.h_rules),
    ("GET", r"/api/settings", Handler.h_get_settings),
    ("PUT", r"/api/settings", Handler.h_put_settings),
]


def make_server(port: int) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    return srv


def serve(port=None, open_browser=True):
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
