"""实时转录：会话管理（开始、状态、结束、放弃、恢复）。规格：docs/realtime-transcription-plan.md

只用标准库（被 gui.py 导入，CI 里什么都没装）。外部的东西（启动进程、ffmpeg、时钟、转录队列、磁盘）都放在 Deps 里，测试里换成假的。

原则：**录音优先**。任何错误都不会删除或截断已经录下的 PCM；只有在 m4a 写好、时长校验通过之后才删 PCM。
每个会话一个目录 live_dir/<sid>/：meta.json、mic.pcm、system.pcm、capture.log。同一时间只允许一个会话在录。
"""
import datetime
import json
import os
import re
import secrets
import shutil
import threading
import time
import traceback
from pathlib import Path

from . import activity
from . import config as C
from . import live_capture as lc
from . import transcript as T

SID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}\Z")   # \Z 不是 $：$ 会放过末尾的换行
LANG_RE = re.compile(r"(auto|multi|[a-z]{2,3}(-[A-Za-z]{2,4})?)\Z")
ACTIVE = ("recording", "stopping", "finalizing")
PCM_NAMES = ("mic.pcm", "system.pcm")
DURATION_TOLERANCE = 1.0          # 编码后的时长和 PCM 推算的时长最多差几秒
NO_GROWTH_WARN = 5.0              # 录音进程活着但这么多秒没写新数据：警告
QUIET_WARN = 10.0                 # 一路最近这么多秒完全没有声音：警告
QUIET_PEAK = 0.003
MIN_FREE_STOP_GB = 0.3            # 录音中剩余空间低于这个值：自动结束并保存
VIRTUAL_RE = re.compile(r"blackhole|loopback|soundflower|teams audio|aggregate|multi-output|多输出", re.I)
EXIT_HINTS = {4: "没有“屏幕与系统录音”权限：系统设置 → 隐私与安全性 → 屏幕与系统录音，打开运行 VoiceNote 的程序（通常是“终端”）"}


class LiveError(ValueError):
    """操作没有做成（界面里作为提示显示）"""


class Busy(LiveError):
    """已经有一段实时录音在进行"""


class Deps:
    """外部依赖。测试里用关键字参数替换其中任何一个"""

    def __init__(self, **kw):
        self.launcher = lc.Launcher()
        self.clock = time.time
        self.sleep = time.sleep
        self.devices = lc.list_audio_devices
        self.ensure_syscapture = lambda cfg: lc.ensure_syscapture(C.CONFIG_PATH.parent)
        self.encode = lc.encode_mix
        self.probe = lc.probe_duration
        self.submit = None                    # submit(items, **kw) -> 新建的任务列表（gui 里接到转录队列）
        self.hold = lambda: None              # 录音期间暂停开始新的转录任务
        self.release = lambda: None
        self.disk_free = lambda path: shutil.disk_usage(path).free
        self.server_pid = os.getpid
        self.process_cmdline = lc.process_cmdline
        self.same_command = lc.same_command
        self.kill_pid = lc.kill_pid
        self.stop_process = lc.stop_process
        self.caffeinate = True                # 录音期间阻止显示器 / 系统休眠
        self.threads = True                   # 是否起监控线程（测试里关掉，直接调 tick）
        self.startup_wait = 8.0               # 启动后最多等多久，每一路都要有第一批数据
        self.__dict__.update(kw)


# ---------------------------------------------------------------- 路径、编号、meta
def live_dir(cfg) -> Path:
    return Path(cfg["live_dir"])


def new_sid(now: float, token: str = None) -> str:
    return datetime.datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S") + "-" + (token or secrets.token_hex(2))


def session_dir(cfg, sid) -> Path:
    """会话目录。sid 必须是我们生成的格式，并且解析之后必须直接在 live_dir 里面（防路径穿越和符号链接）"""
    if not isinstance(sid, str) or not SID_RE.match(sid):
        raise LiveError("无效的会话编号")
    root = live_dir(cfg).resolve()
    d = root / sid
    if d.resolve().parent != root:
        raise LiveError("会话目录不在 live_dir 里面")
    return d


def read_meta(d: Path) -> dict:
    try:
        return json.loads((d / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise LiveError("读不到这个会话的记录（meta.json）") from None


def write_meta(d: Path, meta: dict) -> None:
    tmp = d / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, d / "meta.json")


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def default_title(ts: float) -> str:
    return "实时 " + datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H-%M")


def validate_params(cfg, body: dict) -> dict:
    """请求体 → 干净的参数。非法的直接报错"""
    if not isinstance(body, dict):
        raise LiveError("请求内容不对")
    lang = body.get("language") or cfg.get("language") or "auto"
    if not isinstance(lang, str) or not LANG_RE.match(lang):
        raise LiveError("语言只能是 auto / zh / en 这类代码")
    n = body.get("num_speakers")
    if n in (None, "", 0):
        n = None
    elif not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 20):
        raise LiveError("说话人数应为 1–20 的整数")
    title = body.get("title")
    if title is not None and not isinstance(title, str):
        raise LiveError("标题必须是文字")
    title = T.sanitize_name(title)[:60] if title and title.strip() else ""
    return {"language": lang, "num_speakers": n, "title": title, "mic": body.get("mic"), "system": body.get("system")}


# ---------------------------------------------------------------- 会话（内存里的活动会话）
class _Active:
    def __init__(self, sid, d, meta, specs):
        self.sid, self.dir, self.meta, self.specs = sid, d, meta, specs
        self.procs = {}                    # name -> 进程；"caffeinate" 也在里面
        self.mlock = threading.RLock()     # 保护 meta 的读写
        self.oplock = threading.Lock()     # 同一时间只有一个 stop / discard
        self.stop_event = threading.Event()
        self.thread = None
        self.held = False
        self.last_size = {}
        self.last_growth = {}
        self.peak10 = {}
        self.warnings = []
        self.tick_n = 0


class Manager:
    def __init__(self, deps: Deps = None):
        self.deps = deps or Deps()
        self._lock = threading.RLock()
        self._active = {}                  # sid -> _Active

    # ------------------------------------------------------------ 设备
    def devices_info(self, cfg) -> dict:
        """页面上选来源用：麦克风列表、电脑声音的可选方式"""
        names = self.deps.devices()
        system = [{"id": lc.SYSTEM_SCK, "label": "电脑声音（ScreenCaptureKit，推荐）"}]
        system += [{"id": lc.DEVICE_PREFIX + n, "label": f"设备：{n}"} for n in names if VIRTUAL_RE.search(n)]
        return {"mics": names, "system": system, "default_system": cfg.get("live_system_audio") or lc.SYSTEM_SCK}

    # ------------------------------------------------------------ 开始
    def start(self, cfg, body: dict) -> dict:
        d_ = self.deps
        p = validate_params(cfg, body)
        with self._lock:
            if self._active:
                raise Busy("已经有一段实时录音在进行，请先结束它")
            free = d_.disk_free(self._ensure_root(cfg))
            need = float(cfg.get("live_min_free_gb", 1.0)) * 1e9
            if free < need:
                raise LiveError(f"磁盘剩余空间只有 {free / 1e9:.1f} GB，少于 {need / 1e9:.1f} GB，不开始录音")
            devices = d_.devices()
            try:
                mic = lc.resolve_mic(p["mic"], devices)
                system = lc.resolve_system(p["system"], devices)
                sc_bin = str(d_.ensure_syscapture(cfg)) if system and system[0] == lc.SYSTEM_SCK else ""
                now = d_.clock()
                sid = new_sid(now)
                d = session_dir(cfg, sid)
                specs = lc.build_specs(d, mic, system, sc_bin)      # 只构造命令，不碰磁盘：参数不对就不会留下空目录
                d.mkdir(parents=True)
            except lc.CaptureError as e:
                raise LiveError(str(e)) from None
            title = p["title"] or default_title(now)
            meta = {"sid": sid, "title": title, "state": "recording", "language": p["language"], "num_speakers": p["num_speakers"],
                    "started_wall": now, "started": _iso(now), "ended_wall": None, "server_pid": d_.server_pid(),
                    "auto_transcribe": bool(cfg.get("live_auto_transcribe", True)),
                    "max_hours": float(cfg.get("live_max_hours", 6)),
                    "sources": {s.name: {"label": s.label, "argv": s.argv, "pid": None, "first_data": None, "exit": None,
                                         "seconds": 0.0} for s in specs},
                    "caffeinate": None, "error": None, "result": None}
            sess = _Active(sid, d, meta, specs)
            self._active[sid] = sess
            write_meta(d, meta)       # 先写下来：之后哪怕服务器在启动录音进程的中途崩溃，也能找到遗留的进程
        try:
            self._launch(sess)
        except Exception as e:
            self._abort_start(cfg, sess, str(e))
            raise LiveError(str(e)) from None
        d_.hold()
        sess.held = True
        with sess.mlock:
            write_meta(d, meta)
        if d_.threads:
            sess.thread = threading.Thread(target=self._loop, args=(cfg, sess), name=f"live-{sid}", daemon=True)
            sess.thread.start()
        activity.log(cfg, "实时转录：开始", "；".join(s.label for s in specs), target=title)
        return self.summary(cfg, sess=sess)

    def _ensure_root(self, cfg) -> Path:
        root = live_dir(cfg)
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _launch(self, sess: _Active) -> None:
        """启动每一路录音进程，并等到每一路都有第一批数据（记下第一帧到达的时间，混音对齐要用）"""
        d_ = self.deps
        for spec in sess.specs:
            proc = d_.launcher.start(spec.argv, sess.dir / "capture.log")
            sess.procs[spec.name] = proc
            sess.meta["sources"][spec.name]["pid"] = getattr(proc, "pid", None)
            with sess.mlock:
                write_meta(sess.dir, sess.meta)       # 每启动一个进程就记一次 pid
        if d_.caffeinate:
            try:
                argv = lc.build_caffeinate_argv(d_.server_pid())
                proc = d_.launcher.start(argv, None)
                sess.procs["caffeinate"] = proc
                sess.meta["caffeinate"] = {"pid": getattr(proc, "pid", None), "argv": argv}
                with sess.mlock:
                    write_meta(sess.dir, sess.meta)
            except Exception:    # 没有 caffeinate 不影响录音
                pass
        deadline = d_.clock() + d_.startup_wait
        waiting = {s.name for s in sess.specs}
        while waiting:
            for spec in sess.specs:
                if spec.name not in waiting:
                    continue
                if self._note_growth(sess, spec):
                    waiting.discard(spec.name)
                    continue
                code = sess.procs[spec.name].poll()
                if code is not None:
                    raise RuntimeError(f"{spec.label} 启动失败（退出码 {code}）：{self._why(sess, code)}")
            if not waiting:
                break
            if d_.clock() >= deadline:
                names = "、".join(s.label for s in sess.specs if s.name in waiting)
                raise RuntimeError(f"{d_.startup_wait:.0f} 秒内没有收到 {names} 的声音数据：{self._why(sess, None)}")
            d_.sleep(0.05)

    def _why(self, sess, code) -> str:
        if code in EXIT_HINTS:
            return EXIT_HINTS[code]
        tail = lc.tail_text(sess.dir / "capture.log", 600).strip().splitlines()
        return tail[-1] if tail else "没有更多信息（看会话目录里的 capture.log）"

    def _abort_start(self, cfg, sess, reason) -> None:
        for proc in list(sess.procs.values()):
            try:
                self.deps.stop_process(proc, sleep=self.deps.sleep)
            except Exception:
                pass
        with self._lock:
            self._active.pop(sess.sid, None)
        with sess.mlock:
            sess.meta.update(state="failed", error=reason, ended_wall=self.deps.clock(), start_failed=True)   # 没开始录：留着排查，页面上不显示
            try:
                write_meta(sess.dir, sess.meta)
            except OSError:
                pass
        activity.error(cfg, "实时转录：开始失败", reason, target=sess.meta.get("title", ""))

    # ------------------------------------------------------------ 监控
    def _note_growth(self, sess, spec) -> bool:
        """记录这一路文件有没有变大；第一次出现数据时记下时间。返回是否已经有数据"""
        name = spec.name
        try:
            size = spec.out_path.stat().st_size
        except OSError:
            size = 0
        now = self.deps.clock()
        with sess.mlock:
            src = sess.meta["sources"][name]
            if size > sess.last_size.get(name, 0):
                sess.last_growth[name] = now
            elif name not in sess.last_growth:
                sess.last_growth[name] = now          # 还没有数据：从现在开始计“多久没数据”
            sess.last_size[name] = size
            if size > 0 and src["first_data"] is None:
                src["first_data"] = now
            return src["first_data"] is not None

    def _loop(self, cfg, sess) -> None:
        while not sess.stop_event.wait(1.0):
            try:
                self.tick(cfg, sess)
            except Exception:
                traceback.print_exc()

    def tick(self, cfg, sess: _Active) -> None:
        """每秒一次：记录增长、查进程、算警告；到了最长时间或磁盘快满就自动结束"""
        d_ = self.deps
        now = d_.clock()
        warnings = []
        sess.tick_n += 1
        for spec in sess.specs:
            self._note_growth(sess, spec)
            proc = sess.procs.get(spec.name)
            code = proc.poll() if proc else None
            with sess.mlock:
                src = sess.meta["sources"][spec.name]
                if code is not None and src["exit"] is None:
                    src["exit"] = code
                    write_meta(sess.dir, sess.meta)
                    activity.error(cfg, "实时转录：录音进程停了", f"{spec.label}，退出码 {code}：{self._why(sess, code)}",
                                   target=sess.meta["title"])
                last = sess.last_growth.get(spec.name, now)
            if code is not None:
                warnings.append(f"{spec.label}的录音进程已经停止（退出码 {code}），这一路不再有声音")
                continue
            if now - last >= NO_GROWTH_WARN:
                warnings.append(f"{spec.label}已经 {int(now - last)} 秒没有收到声音数据")
            if sess.tick_n % 2 == 0:
                sess.peak10[spec.name] = lc.level_of(lc.read_tail(spec.out_path, QUIET_WARN))
            started = sess.meta["started_wall"]
            if now - started >= QUIET_WARN and sess.peak10.get(spec.name, 1.0) < QUIET_PEAK:
                warnings.append(f"{spec.label}最近 {int(QUIET_WARN)} 秒一直没有声音（检查麦克风、音量、是否静音）")
        sess.warnings = warnings
        elapsed = now - sess.meta["started_wall"]
        if elapsed >= sess.meta["max_hours"] * 3600:
            self._auto_stop(cfg, sess, f"到了最长录音时间（{sess.meta['max_hours']:g} 小时）")
        elif d_.disk_free(live_dir(cfg)) < MIN_FREE_STOP_GB * 1e9:
            self._auto_stop(cfg, sess, "磁盘快满了")

    def _auto_stop(self, cfg, sess, why) -> None:
        sess.stop_event.set()
        activity.log(cfg, "实时转录：自动结束", why, target=sess.meta["title"])
        try:
            self.stop(cfg, sess.sid, reason=why)
        except Exception as e:
            activity.error(cfg, "实时转录：自动结束失败", str(e), target=sess.meta["title"])

    # ------------------------------------------------------------ 状态
    def summary(self, cfg, sid: str = None, sess: _Active = None) -> dict:
        """一个会话现在的情况。没给 sid：当前活动的会话，没有就最近一个"""
        d_ = self.deps
        if sess is None:
            with self._lock:
                sess = self._active.get(sid) if sid else next(iter(self._active.values()), None)
            if sess is None:
                d = session_dir(cfg, sid) if sid else self._latest_dir(cfg)
                if d is None:
                    return {"session": None}
                return self._summary_from_disk(d)
        with sess.mlock:
            meta = json.loads(json.dumps(sess.meta))
        now = d_.clock()
        end = meta.get("ended_wall") or now
        sources = {}
        for spec in sess.specs:
            proc = sess.procs.get(spec.name)
            alive = proc is not None and proc.poll() is None
            sources[spec.name] = {"label": spec.label, "seconds": round(lc.pcm_seconds(spec.out_path), 1), "alive": alive,
                                  "level": round(lc.tail_level(spec.out_path, 0.5), 3) if alive else 0.0}
        return {"session": {"sid": sess.sid, "title": meta["title"], "state": meta["state"],
                            "elapsed": round(end - meta["started_wall"], 1), "started": meta["started"],
                            "sources": sources, "warnings": list(sess.warnings), "error": meta.get("error"),
                            "result": meta.get("result"), "segments": [], "lag": 0, "skipped_seconds": 0, "worker": None}}

    def _summary_from_disk(self, d: Path) -> dict:
        try:
            meta = read_meta(d)
        except LiveError:
            return {"session": None}
        end = meta.get("ended_wall") or meta["started_wall"]
        sources = {}
        for name, src in meta.get("sources", {}).items():
            sec = lc.pcm_seconds(d / f"{name}.pcm")
            sources[name] = {"label": src.get("label", name), "seconds": round(sec or src.get("seconds", 0.0), 1),
                             "alive": False, "level": 0.0}
        return {"session": {"sid": meta["sid"], "title": meta["title"], "state": meta["state"],
                            "elapsed": round(max(0.0, end - meta["started_wall"]), 1), "started": meta["started"],
                            "sources": sources, "warnings": [], "error": meta.get("error"), "result": meta.get("result"),
                            "segments": [], "lag": 0, "skipped_seconds": 0, "worker": None}}

    def _latest_dir(self, cfg):
        root = live_dir(cfg)
        if not root.is_dir():
            return None
        dirs = sorted((p for p in root.iterdir() if SID_RE.match(p.name) and (p / "meta.json").is_file()), key=lambda p: p.name)
        for d in reversed(dirs):
            try:
                if not read_meta(d).get("start_failed"):
                    return d
            except LiveError:
                continue
        return None

    # ------------------------------------------------------------ 结束
    def stop(self, cfg, sid: str, reason: str = "用户结束") -> dict:
        """结束录音：停进程 → 混音编码 → 校验时长 → 放进上传文件夹 → 删 PCM → 加入转录队列。
        任何一步失败都保留 PCM，会话标成 failed，可以再点“结束”重试。"""
        d_ = self.deps
        d = session_dir(cfg, sid)
        with self._lock:
            sess = self._active.get(sid)
        if sess is None:                       # 不在内存里：服务器重启后的 interrupted，或上次 failed 的
            meta = read_meta(d)
            if meta["state"] not in ("interrupted", "failed"):
                raise LiveError({"done": "这段录音已经保存过了", "discarded": "这段录音已经放弃了"}.get(meta["state"], f"现在不能结束（状态：{meta['state']}）"))
            sess = _Active(sid, d, meta, [])
        if not sess.oplock.acquire(blocking=False):
            raise LiveError("正在结束这段录音，请稍等")
        try:
            return self._stop_locked(cfg, sess, reason)
        finally:
            sess.oplock.release()

    def _stop_locked(self, cfg, sess, reason) -> dict:
        d_ = self.deps
        meta, d = sess.meta, sess.dir
        title = meta["title"]
        try:
            if meta["state"] == "recording":
                with sess.mlock:
                    meta["state"] = "stopping"
                sess.stop_event.set()
                if sess.thread and sess.thread is not threading.current_thread():
                    sess.thread.join(timeout=5)
                self._stop_procs(sess)
                with sess.mlock:
                    meta["ended_wall"] = d_.clock()
                    write_meta(d, meta)
            self._release(sess)
            with sess.mlock:
                meta["state"] = "finalizing"
                meta["error"] = None
                write_meta(d, meta)
            result = self._finalize(cfg, sess)
        except Exception as e:
            msg = str(e) if isinstance(e, LiveError) or isinstance(e, lc.CaptureError) else f"{type(e).__name__}: {e}"
            with sess.mlock:
                meta.update(state="failed", error=msg)
                if meta.get("ended_wall") is None:
                    meta["ended_wall"] = d_.clock()
                try:
                    write_meta(d, meta)
                except OSError:
                    pass
            self._release(sess)
            with self._lock:
                self._active.pop(sess.sid, None)
            activity.error(cfg, "实时转录：结束失败", f"{msg}（录音数据还在 {d}，可以再点“结束”重试）", target=title)
            raise LiveError(f"保存失败：{msg}。录音数据还在，可以再试一次") from None
        with self._lock:
            self._active.pop(sess.sid, None)
        return result

    def _stop_procs(self, sess) -> None:
        d_ = self.deps
        for name, proc in list(sess.procs.items()):
            try:
                how = d_.stop_process(proc, sleep=d_.sleep)
            except Exception as e:
                how = f"停止时出错：{e}"
            if name in sess.meta["sources"]:
                code = proc.poll()
                sess.meta["sources"][name]["exit"] = code if code is not None else sess.meta["sources"][name]["exit"]
                sess.meta["sources"][name]["stopped_by"] = how

    def _release(self, sess) -> None:
        if sess.held:
            sess.held = False
            self.deps.release()

    def _finalize(self, cfg, sess) -> dict:
        d_ = self.deps
        meta, d = sess.meta, sess.dir
        srcs = meta["sources"]
        have = {n: s for n, s in srcs.items() if (d / f"{n}.pcm").is_file() and (d / f"{n}.pcm").stat().st_size >= lc.BYTES_PER_SEC // 2}
        if not have:
            raise LiveError("没有录到任何声音（每一路都不到半秒）")
        base = min(s["first_data"] if s.get("first_data") is not None else meta["started_wall"] for s in have.values())
        inputs, expected = [], 0.0
        for n, s in have.items():
            first = s["first_data"] if s.get("first_data") is not None else base
            delay = max(0, int(round((first - base) * 1000.0)))
            secs = lc.pcm_seconds(d / f"{n}.pcm")
            srcs[n]["seconds"] = round(secs, 2)
            srcs[n]["delay_ms"] = round(delay)
            inputs.append((d / f"{n}.pcm", delay))
            expected = max(expected, delay / 1000.0 + secs)
        up = Path(cfg["upload_dir"])
        up.mkdir(parents=True, exist_ok=True)
        stem = (T.sanitize_name(meta["title"]) or default_title(meta["started_wall"]))[:60]
        dest, n = up / f"{stem}.m4a", 1
        while dest.exists():
            n += 1
            dest = up / f"{stem} ({n}).m4a"
        part = up / f".{dest.stem}.part.m4a"
        try:
            d_.encode(inputs, part)
            dur = d_.probe(part)
            if abs(dur - expected) > DURATION_TOLERANCE:
                raise LiveError(f"编码后的时长（{dur:.1f} 秒）和录到的时长（{expected:.1f} 秒）对不上，没有保存")
            os.replace(part, dest)
        finally:
            part.unlink(missing_ok=True)
        os.utime(dest, (meta["started_wall"], meta["started_wall"]))      # 上传录音的“录音时间”取文件修改时间：用开始录音的时间
        for name in PCM_NAMES:                                              # 到这里 m4a 已经好了，才删 PCM
            (d / name).unlink(missing_ok=True)
        rec_id = _rec_id(dest)
        job_id, note = None, None
        if meta.get("auto_transcribe", True) and d_.submit:
            try:
                made = d_.submit([{"id": rec_id, "title": meta["title"], "path": str(dest), "recorded": meta["started"]}],
                                 language=meta["language"],
                                 num_speakers=meta.get("num_speakers"))
                job_id = made[0]["id"] if made else None
            except Exception as e:                  # 录音已经保存好了：加不进队列只提示，不当作失败
                note = f"录音已保存，但没能加入转录队列：{e}"
                activity.error(cfg, "实时转录：加入转录队列失败", str(e), target=meta["title"])
        result = {"rec_id": rec_id, "job_id": job_id, "path": str(dest), "duration": round(dur, 1), "note": note}
        with sess.mlock:
            meta.update(state="done", result=result, error=None)
            write_meta(d, meta)
        parts = "，".join(f"{srcs[k]['label']} {srcs[k]['seconds']:.0f}s" for k in have)
        activity.log(cfg, "实时转录：结束", f"{meta['title']}，{dur:.0f} 秒（{parts}）；已保存为 {dest.name}" +
                     ("，已加入转录队列" if job_id else ""), target=meta["title"], secs=dur)
        return result

    # ------------------------------------------------------------ 放弃
    def discard(self, cfg, sid: str, confirm=False) -> dict:
        """放弃：停录音，删掉这个会话的 PCM。已经保存的（done）不能放弃"""
        if confirm is not True:
            raise LiveError("放弃录音需要确认（confirm: true）")
        d = session_dir(cfg, sid)
        with self._lock:
            sess = self._active.get(sid)
        if sess is None:
            meta = read_meta(d)
            if meta["state"] not in ("interrupted", "failed"):
                raise LiveError({"done": "这段录音已经保存了，不能放弃", "discarded": "已经放弃过了"}.get(meta["state"], f"现在不能放弃（状态：{meta['state']}）"))
            sess = _Active(sid, d, meta, [])
        if not sess.oplock.acquire(blocking=False):
            raise LiveError("正在结束这段录音，不能放弃")
        try:
            if sess.meta["state"] in ("finalizing",):
                raise LiveError("正在保存，不能放弃")
            sess.stop_event.set()
            if sess.thread and sess.thread is not threading.current_thread():
                sess.thread.join(timeout=5)
            self._stop_procs(sess)
            for name in PCM_NAMES:
                (d / name).unlink(missing_ok=True)
            with sess.mlock:
                sess.meta.update(state="discarded", ended_wall=self.deps.clock())
                write_meta(d, sess.meta)
            self._release(sess)
            with self._lock:
                self._active.pop(sid, None)
            activity.log(cfg, "实时转录：放弃", "录音数据已删除", target=sess.meta["title"])
            return {"ok": True}
        finally:
            sess.oplock.release()

    # ------------------------------------------------------------ 恢复
    def recover(self, cfg) -> list:
        """服务器启动时调用：找到上次还在录的会话，结束遗留的录音进程（先核对 pid 的命令行确实是我们当初启动的），
        把会话标成 interrupted，等用户选择保存还是放弃。返回处理了哪些 sid"""
        d_ = self.deps
        root = live_dir(cfg)
        done = []
        if not root.is_dir():
            return done
        for d in sorted(root.iterdir()):
            if not SID_RE.match(d.name) or not (d / "meta.json").is_file():
                continue
            try:
                meta = read_meta(d)
            except LiveError:
                continue
            if meta.get("state") not in ACTIVE or d.name in self._active:
                continue
            owner = meta.get("server_pid")
            if owner and owner != d_.server_pid() and "voicenote" in d_.process_cmdline(owner):
                continue                    # 另一个 VoiceNote 还活着，会话是它的
            killed = []
            procs = [(n, s) for n, s in meta.get("sources", {}).items()]
            if meta.get("caffeinate"):
                procs.append(("caffeinate", meta["caffeinate"]))
            for name, s in procs:
                pid, argv = s.get("pid"), s.get("argv")
                if pid and d_.same_command(pid, argv):
                    d_.kill_pid(pid, sleep=d_.sleep)
                    killed.append(f"{name}（pid {pid}）")
            meta.update(state="interrupted", ended_wall=meta.get("ended_wall") or max(
                (p.stat().st_mtime for p in d.glob("*.pcm")), default=meta["started_wall"]),
                error="服务器重启时这段录音还没结束（已保存的部分还在）")
            try:
                write_meta(d, meta)
            except OSError:
                continue
            activity.error(cfg, "实时转录：发现中断的录音", f"{meta['title']}；结束了遗留进程：{'、'.join(killed) or '无'}", target=meta["title"])
            done.append(d.name)
        return done


def _rec_id(path) -> str:
    from .library import rec_id_for
    return rec_id_for(path)
