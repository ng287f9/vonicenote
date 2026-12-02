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
import sys
import threading
import time
import traceback
from pathlib import Path

from . import activity
from . import config as C
from . import live_capture as lc
from . import transcript as T

SID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}\Z")   # \Z 不是 $（$ 会放过末尾的换行）；[0-9] 不是 \d（\d 会匹配别的文字里的数字）
LANG_RE = re.compile(r"(auto|multi|[a-z]{2,3}(-[A-Za-z]{2,4})?)\Z")
ACTIVE = ("recording", "stopping", "finalizing")
PCM_NAMES = ("mic.pcm", "system.pcm")
DURATION_TOLERANCE = 1.0          # 编码后的时长和 PCM 推算的时长最多差几秒
NO_GROWTH_WARN = 5.0              # 录音进程活着但这么多秒没写新数据：警告
QUIET_WARN = 10.0                 # 一路最近这么多秒完全没有声音：警告
QUIET_PEAK = 0.003
MIN_FREE_STOP_GB = 0.3            # 录音中剩余空间低于这个值：自动结束并保存
WORKER_SILENT_S = 20.0            # 识别进程这么久没有心跳：提示“没有响应”
WORKER_GRACE_S = 3.0              # 结束时先让识别进程自己收尾（把已经切好的最后一两句写出来）最多等这么久，不行再发信号
WORKER_HUNG_S = 60.0              # 超过这么久没有心跳：它挂住了，杀掉按重启流程处理（加载模型时心跳是 state=loading，同样要保持新鲜）
WORKER_LAG_WARN = 8.0             # 实时文字落后这么多秒：提示
WORKER_MAX_RESTARTS = 1           # 识别进程崩了自动重启几次（之后只录音）
VIRTUAL_RE = re.compile(r"blackhole|loopback|soundflower|teams audio|aggregate|multi-output|多输出", re.I)
EXIT_HINTS = {4: "没有“屏幕与系统录音”权限：系统设置 → 隐私与安全性 → 屏幕与系统录音，打开运行 VoiceNote 的程序（通常是“终端”）"}


class LiveError(ValueError):
    """操作没有做成（界面里作为提示显示）"""

    logged = False      # 已经写进日志了（不重复记）


class Busy(LiveError):
    """已经有一段实时录音在进行"""


class Deps:
    """外部依赖。测试里用关键字参数替换其中任何一个"""

    def __init__(self, **kw):
        self.launcher = lc.Launcher()
        self.clock = time.time                # 墙上时间：写进记录、算录音时间
        self.mono = None                      # 单调时钟：只用来比较两路“第一帧到达”的先后（默认 time.monotonic；测试里和 clock 同一个）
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
        self.process_started = lc.process_started
        self.same_command = lc.same_command
        self.same_module_command = lc.same_module_command
        self.kill_pid = lc.kill_pid
        self.stop_process = lc.stop_process
        self.caffeinate = True                # 录音期间阻止显示器 / 系统休眠
        self.threads = True                   # 是否起监控线程（测试里关掉，直接调 tick）
        self.startup_wait = 8.0               # 启动后最多等多久，每一路都要有第一批数据
        self.worker_argv = lambda sdir: [sys.executable, "-m", "voicenote.live_worker", str(sdir), "--config", str(C.CONFIG_PATH),
                                         "--sid", Path(sdir).name]       # 会话编号（纯 ASCII）：主目录是中文时，命令行里别的部分区分不开不同会话
        self.__dict__.update(kw)
        if self.mono is None:
            self.mono = time.monotonic if self.clock is time.time else self.clock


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
        self.stop_event = threading.Event()
        self.thread = None
        self.held = False
        self.starting = False              # 正在启动录音进程：这期间不能结束或放弃
        self.worker_gave_up = False        # 识别进程崩了、重启过了还是不行：不再管它（录音继续）
        self.worker_note = ""
        self.last_size = {}
        self.last_growth = {}
        self.peak10 = {}
        self.warnings = []
        self.tick_n = 0


class Manager:
    def __init__(self, deps: Deps = None):
        self.deps = deps or Deps()
        self._lock = threading.RLock()     # 只保护下面几个字典 / 标志，里面不跑外部命令
        self._active = {}                  # sid -> _Active
        self._starting = False             # 有一个 start 正在进行（慢的外部命令在锁外跑）
        self._oplocks = {}                 # sid -> Lock：同一个会话同一时间只有一个 stop / discard（包括从磁盘重试的）

    def _oplock(self, sid) -> threading.Lock:
        with self._lock:
            return self._oplocks.setdefault(sid, threading.Lock())

    # ------------------------------------------------------------ 设备
    def devices_info(self, cfg) -> dict:
        """页面上选来源用：麦克风列表、电脑声音的可选方式"""
        names = self.deps.devices()
        system = [{"id": lc.SYSTEM_SCK, "label": "电脑声音（ScreenCaptureKit，推荐）"}]
        system += [{"id": lc.DEVICE_PREFIX + n, "label": f"设备：{n}"} for n in names if VIRTUAL_RE.search(n)]
        return {"mics": names, "system": system, "default_system": cfg.get("live_system_audio") or lc.SYSTEM_SCK}

    # ------------------------------------------------------------ 开始
    def start(self, cfg, body: dict) -> dict:
        with self._lock:
            if self._active or self._starting:
                raise Busy("已经有一段实时录音在进行，请先结束它")
            self._starting = True
        try:
            sess = self._prepare(cfg, body)             # 校验、磁盘、设备、编译小程序：慢，在锁外
        except LiveError as e:
            with self._lock:
                self._starting = False
            if not e.logged:
                activity.error(cfg, "实时转录：开始失败", str(e))
                e.logged = True
            raise
        except BaseException:
            with self._lock:
                self._starting = False
            raise
        try:
            self._launch(sess)
        except Exception as e:
            self._abort_start(cfg, sess, str(e))
            err = LiveError(str(e))
            err.logged = True
            raise err from None
        finally:
            with self._lock:
                self._starting = False
        d_ = self.deps
        d_.hold()
        sess.held = True
        self._start_worker(cfg, sess)           # 录音都稳了才启动识别；它起不来也不影响录音
        with sess.mlock:
            write_meta(sess.dir, sess.meta)
        sess.starting = False
        if d_.threads:
            self._start_thread(cfg, sess)
        activity.log(cfg, "实时转录：开始", "；".join(s.label for s in sess.specs), target=sess.meta["title"])
        return self.summary(cfg, sess=sess)

    def _prepare(self, cfg, body) -> _Active:
        d_ = self.deps
        p = validate_params(cfg, body)
        root = live_dir(cfg)
        root.mkdir(parents=True, exist_ok=True)
        free = d_.disk_free(root)
        need = float(cfg.get("live_min_free_gb", 1.0)) * 1e9
        if free < need:
            raise LiveError(f"磁盘剩余空间只有 {free / 1e9:.1f} GB，少于 {need / 1e9:.1f} GB，不开始录音")
        try:
            devices = d_.devices()
            mic = lc.resolve_mic(p["mic"], devices)
            system = lc.resolve_system(p["system"], devices)
            sc_bin = str(d_.ensure_syscapture(cfg)) if system and system[0] == lc.SYSTEM_SCK else ""
        except lc.CaptureError as e:
            raise LiveError(str(e)) from None
        now = d_.clock()
        for _ in range(20):                              # 同一秒内的随机后缀碰撞（2^-16）：换一个，不要变成 500
            sid = new_sid(now)
            d = session_dir(cfg, sid)
            try:
                specs = lc.build_specs(d, mic, system, sc_bin)      # 只构造命令，不碰磁盘：参数不对就不会留下空目录
            except lc.CaptureError as e:
                raise LiveError(str(e)) from None
            try:
                d.mkdir(parents=True)
                break
            except FileExistsError:
                continue
        else:
            raise LiveError("生成不出不重复的会话编号，请再试一次")
        title = p["title"] or default_title(now)
        meta = {"sid": sid, "title": title, "state": "recording", "language": p["language"], "num_speakers": p["num_speakers"],
                "started_wall": now, "started": _iso(now), "ended_wall": None,
                "server_pid": d_.server_pid(), "server_started": d_.process_started(d_.server_pid()),
                "auto_transcribe": bool(cfg.get("live_auto_transcribe", True)),
                "max_hours": float(cfg.get("live_max_hours", 6)),
                "sources": {s.name: {"label": s.label, "argv": s.argv, "pid": None, "first_data": None, "first_data_wall": None,
                                     "exit": None, "seconds": 0.0} for s in specs},
                "caffeinate": None, "error": None, "result": None}
        sess = _Active(sid, d, meta, specs)
        sess.cfg = cfg
        sess.starting = True
        with self._lock:
            self._active[sid] = sess
        with sess.mlock:
            write_meta(d, meta)       # 先写下来：之后哪怕服务器在启动录音进程的中途崩溃，也能找到遗留的进程
        return sess

    # ------------------------------------------------------------ 实时文字（识别进程）
    def _start_worker(self, cfg, sess, restart=False) -> bool:
        """启动识别进程（python -m voicenote.live_worker）。失败只记日志和提示，绝不影响录音"""
        if not cfg.get("live_text", True):
            return False
        d_ = self.deps
        try:
            argv = d_.worker_argv(sess.dir)
            proc = d_.launcher.start(argv, sess.dir / "worker.log")
        except Exception as e:
            sess.worker_gave_up = True
            sess.worker_note = f"实时文字没能启动（{e}），录音不受影响"
            activity.error(cfg, "实时转录：实时文字启动失败", str(e), target=sess.meta["title"])
            return False
        sess.procs["worker"] = proc
        with sess.mlock:
            prev = (sess.meta.get("worker") or {}).get("restarts", 0)
            sess.meta["worker"] = {"pid": getattr(proc, "pid", None), "argv": argv, "restarts": prev + (1 if restart else 0)}
            try:
                write_meta(sess.dir, sess.meta)
            except OSError:
                pass
        return True

    def _worker_state(self, sess) -> dict:
        """worker.json 的内容（心跳）；读不到、不是对象、字段不是数字都当作没有 / 用默认值：它只是实时文字的状态，不能让录音的监控出错"""
        return _clean_beat(sess.dir)

    def _supervise_worker(self, cfg, sess, warnings) -> None:
        """每秒看一眼识别进程：死了重启一次，再死就不管了（录音继续）；起不来 / 没响应 / 落后太多都提示"""
        proc = sess.procs.get("worker")
        if proc is None:
            if sess.worker_note:
                warnings.append(sess.worker_note)
            return
        st = self._worker_state(sess)
        code = proc.poll()
        if code is not None and not sess.worker_gave_up:
            reason = st.get("error") or f"退出码 {code}"
            restarts = (sess.meta.get("worker") or {}).get("restarts", 0)
            if st.get("state") == "failed" or restarts >= WORKER_MAX_RESTARTS:
                sess.worker_gave_up = True
                sess.worker_note = f"实时文字已停止，录音继续（{reason}）"
                activity.error(cfg, "实时转录：实时文字停了", reason, target=sess.meta["title"])
            else:
                activity.error(cfg, "实时转录：实时文字进程停了，重启", reason, target=sess.meta["title"])
                if not self._start_worker(cfg, sess, restart=True):
                    sess.worker_gave_up = True
        if sess.worker_gave_up:
            warnings.append(sess.worker_note or "实时文字已停止，录音继续")
            return
        if code is None and st:
            age = self.deps.clock() - st.get("ts", 0)
            if age > WORKER_HUNG_S and not sess.worker_gave_up:
                activity.error(cfg, "实时转录：实时文字进程挂住，杀掉", f"{int(age)} 秒没有心跳", target=sess.meta["title"])
                try:
                    self.deps.stop_process(proc, sleep=self.deps.sleep)
                except Exception:
                    pass
                restarts = (sess.meta.get("worker") or {}).get("restarts", 0)
                if restarts >= WORKER_MAX_RESTARTS or not self._start_worker(cfg, sess, restart=True):
                    sess.worker_gave_up = True
                    sess.worker_note = "实时文字已停止，录音继续（识别进程挂住了）"
                    warnings.append(sess.worker_note)
                return
            if age > WORKER_SILENT_S and st.get("state") != "loading":
                warnings.append(f"实时文字进程超过 {int(WORKER_SILENT_S)} 秒没有响应（录音不受影响）")
            elif st.get("lag", 0) >= WORKER_LAG_WARN:
                warnings.append(f"实时文字落后了约 {int(st['lag'])} 秒，录音不受影响；完整转写里不会少")

    def _read_segments(self, d: Path, since):
        """text.jsonl 里第 since 行以后的内容。返回 (段列表, 下一个 since, 本次返回的第一段的序号 from)。
        最后一行没写完（没有换行）先不给。since=None：不要文字，只告诉一共有多少行（页面没打开时用）"""
        try:
            raw = (d / "text.jsonl").read_bytes()
        except OSError:
            return [], 0, 0
        text = raw.decode("utf-8", "replace")
        lines = text.split("\n")
        if not text.endswith("\n"):
            lines = lines[:-1]                  # 最后一段还没写完
        out, idx = [], 0
        want = since is not None
        since = max(0, since) if want else 0
        for ln in lines:
            if not ln.strip():
                continue
            try:
                entry = json.loads(ln)
            except ValueError:
                continue                         # 坏行跳过
            if not isinstance(entry, dict):
                continue
            if want and idx >= since:
                out.append(entry)
            idx += 1
        return out, idx, min(since, idx)

    def _start_thread(self, cfg, sess) -> None:
        sess.stop_event = threading.Event()
        sess.thread = threading.Thread(target=self._loop, args=(cfg, sess), name=f"live-{sess.sid}", daemon=True)
        sess.thread.start()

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
                src["first_data"] = self.deps.mono()      # 单调时钟：只用来比较两路的先后，不受系统改时间的影响
                src["first_data_wall"] = now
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
        try:
            self._supervise_worker(cfg, sess, warnings)           # 识别进程出任何问题都不能让后面的自动结束被跳过
        except Exception as e:
            activity.error(cfg, "实时转录：监督实时文字出错", f"{type(e).__name__}: {e}", target=sess.meta["title"])
        if sess.tick_n % 30 == 0:
            lc.trim_log(sess.dir / "capture.log")             # 录音进程可能一直往日志里写报错
            lc.trim_log(sess.dir / "worker.log")
        with sess.mlock:
            sess.warnings = warnings
        elapsed = now - sess.meta["started_wall"]
        if elapsed >= sess.meta["max_hours"] * 3600:
            self._auto_stop(cfg, sess, f"到了最长录音时间（{sess.meta['max_hours']:g} 小时）")
        elif d_.disk_free(live_dir(cfg)) < MIN_FREE_STOP_GB * 1e9:
            self._auto_stop(cfg, sess, "磁盘快满了")

    def _auto_stop(self, cfg, sess, why) -> None:
        activity.log(cfg, "实时转录：自动结束", why, target=sess.meta["title"])
        try:
            self.stop(cfg, sess.sid, reason=why)
        except Exception as e:
            activity.error(cfg, "实时转录：自动结束失败", str(e), target=sess.meta["title"])

    # ------------------------------------------------------------ 状态
    def summary(self, cfg, sid: str = None, sess: _Active = None, since=0) -> dict:
        """一个会话现在的情况。没给 sid：当前活动的会话，没有就最近一个"""
        d_ = self.deps
        if sess is None:
            with self._lock:
                sess = self._active.get(sid) if sid else next(iter(self._active.values()), None)
            if sess is None:
                d = session_dir(cfg, sid) if sid else self._latest_dir(cfg)
                if d is None:
                    return {"session": None}
                return self._summary_from_disk(d, since)
        with sess.mlock:
            meta = json.loads(json.dumps(sess.meta))
            warnings = list(sess.warnings)
        now = d_.clock()
        end = meta.get("ended_wall") or now
        sources = {}
        for spec in sess.specs:
            proc = sess.procs.get(spec.name)
            alive = proc is not None and proc.poll() is None
            sources[spec.name] = {"label": spec.label, "seconds": round(lc.pcm_seconds(spec.out_path), 1), "alive": alive,
                                  "level": round(lc.tail_level(spec.out_path, 0.5), 3) if alive else 0.0}
        segs, nxt, frm = self._read_segments(sess.dir, since)
        wst = self._worker_state(sess)
        wproc = sess.procs.get("worker")
        worker = None
        if wproc is not None or sess.worker_gave_up or wst:
            worker = {"alive": wproc is not None and wproc.poll() is None, "state": wst.get("state"), "model": wst.get("model"),
                      "gave_up": sess.worker_gave_up}
        return {"session": {"sid": sess.sid, "title": meta["title"], "state": meta["state"],
                            "elapsed": round(end - meta["started_wall"], 1), "started": meta["started"],
                            "sources": sources, "warnings": warnings, "error": meta.get("error"),
                            "result": meta.get("result"), "segments": segs, "next": nxt, "from": frm,
                            "lag": wst.get("lag", 0), "skipped_seconds": wst.get("skipped_seconds", 0), "worker": worker}}

    def _summary_from_disk(self, d: Path, since=0) -> dict:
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
        segs, nxt, frm = self._read_segments(d, since)
        wst = _clean_beat(d)
        return {"session": {"sid": meta["sid"], "title": meta["title"], "state": meta["state"],
                            "elapsed": round(max(0.0, end - meta["started_wall"]), 1), "started": meta["started"],
                            "sources": sources, "warnings": [], "error": meta.get("error"), "result": meta.get("result"),
                            "segments": segs, "next": nxt, "from": frm, "lag": 0, "skipped_seconds": wst.get("skipped_seconds", 0), "worker": None}}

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
    def _load(self, cfg, sid, allow_from_disk) -> _Active:
        """拿到要操作的会话：在内存里的直接用；不在的（服务器重启后的 interrupted，或上次 failed 的）从磁盘载入。
        调用方必须已经持有这个 sid 的操作锁"""
        with self._lock:
            sess = self._active.get(sid)
        if sess is not None:
            if sess.starting:
                raise LiveError("这段录音正在启动，请等它开始后再操作")
            return sess
        d = session_dir(cfg, sid)
        meta = read_meta(d)
        if meta["state"] not in allow_from_disk:
            raise LiveError(self._why_not(meta["state"]))
        return _Active(sid, d, meta, [])

    @staticmethod
    def _why_not(state) -> str:
        return {"done": "这段录音已经保存了", "discarded": "这段录音已经放弃了",
                "finalizing": "正在保存这段录音，请稍等"}.get(state, f"现在不能这样操作（状态：{state}）")

    def stop(self, cfg, sid: str, reason: str = "用户结束") -> dict:
        """结束录音：停进程 → 混音编码 → 校验时长 → 放进上传文件夹 → 删 PCM → 加入转录队列。
        任何一步失败都保留 PCM，会话标成 failed，可以再点“结束”重试。同一个会话同一时间只有一个 stop / discard。"""
        session_dir(cfg, sid)
        lock = self._oplock(sid)
        if not lock.acquire(blocking=False):
            raise LiveError("正在处理这段录音（结束或放弃），请稍等")
        try:
            sess = self._load(cfg, sid, ("interrupted", "failed"))
            return self._stop_locked(cfg, sess, reason)
        finally:
            lock.release()

    def _stop_locked(self, cfg, sess, reason) -> dict:
        d_ = self.deps
        meta, d = sess.meta, sess.dir
        title = meta["title"]
        try:
            if meta["state"] == "recording":
                with sess.mlock:
                    meta["state"] = "stopping"
                    try:
                        write_meta(d, meta)             # 先落盘：识别进程每秒看一次会话状态，看到不是 recording 就自己收尾
                    except OSError:
                        pass                            # 写不了也不影响保存：下面照样会发信号
                sess.stop_event.set()
                if sess.thread and sess.thread is not threading.current_thread():
                    sess.thread.join(timeout=5)
                self._let_worker_finish(sess)
                self._stop_procs(sess)              # 有进程停不掉就抛错：不能一边还在录一边去编码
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
            msg = str(e) if isinstance(e, (LiveError, lc.CaptureError)) else f"{type(e).__name__}: {e}"
            with sess.mlock:
                if self._on_disk_state(d) != "done":      # 磁盘上已经是“已保存”就不要改回失败（别的请求先成功了）
                    meta.update(state="failed" if meta["state"] != "recording" else meta["state"], error=msg)
                    if meta.get("ended_wall") is None:
                        meta["ended_wall"] = d_.clock()
                    try:
                        write_meta(d, meta)
                    except OSError:
                        pass
            self._release(sess)
            if meta["state"] == "failed":
                with self._lock:
                    self._active.pop(sess.sid, None)
            activity.error(cfg, "实时转录：结束失败", f"{msg}（录音数据还在 {d}，可以再点“结束”重试）", target=title)
            err = LiveError(f"保存失败：{msg}。录音数据还在，可以再试一次")
            err.logged = True
            raise err from None
        with self._lock:
            self._active.pop(sess.sid, None)
        return result

    @staticmethod
    def _on_disk_state(d) -> str:
        try:
            return read_meta(d).get("state", "")
        except LiveError:
            return ""

    def _let_worker_finish(self, sess) -> None:
        """给识别进程最多 WORKER_GRACE_S 秒自己收尾退出（它会把已经切好的最后一两句也识别出来写进 text.jsonl）。
        不等也行（只是草稿，完整转写里有），所以只等这么一小会儿；之后不管它退没退出，下面都会去停它"""
        proc = sess.procs.get("worker")
        if proc is None or sess.worker_gave_up:
            return
        waited = 0.0
        while waited < WORKER_GRACE_S and proc.poll() is None:
            self.deps.sleep(0.2)
            waited += 0.2

    def _stop_procs(self, sess) -> None:
        """停掉所有进程，**同时**停（每个进程一个线程）：识别进程可能要几秒才响应（正在识别），不要让录音进程排在它后面等。
        **录音进程**（麦克风、系统声音）停不掉（SIGKILL 之后还活着）：抛错，不继续往下删或编码，因为它还在写 PCM，这时编码会截断数据。
        识别进程和 caffeinate 停不掉：只记日志，不影响保存（最高原则：识别进程不能影响录音）"""
        d_ = self.deps
        results = {}

        def one(name, proc):
            try:
                results[name] = d_.stop_process(proc, sleep=d_.sleep)
            except Exception as e:
                results[name] = f"停止时出错：{e}"

        items = list(sess.procs.items())
        if len(items) == 1:
            one(*items[0])
        else:
            threads = [threading.Thread(target=one, args=it, name=f"stop-{it[0]}", daemon=True) for it in items]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        stuck = []
        for name, proc in items:
            how = results.get(name, "没有结果")
            failed = lc.UNKILLABLE in how or how.startswith("停止时出错")
            if failed:
                if name in sess.meta["sources"]:
                    stuck.append(name)
                else:
                    try:
                        activity.error(self._cfg_for_log(sess), "实时转录：没能停掉辅助进程", f"{name}：{how}（不影响保存录音）",
                                       target=sess.meta.get("title", ""))
                    except Exception:
                        pass
            with sess.mlock:
                if name in sess.meta["sources"]:
                    code = proc.poll()
                    src = sess.meta["sources"][name]
                    src["exit"] = code if code is not None else src["exit"]
                    src["stopped_by"] = how
        if stuck:
            raise LiveError("有录音进程没停下来（" + "、".join(stuck) + "），为了不丢数据没有继续。请在“活动监视器”里结束它们，再试一次")

    def _cfg_for_log(self, sess) -> dict:
        """写日志要 cfg；停进程的地方没有，用会话目录推出 log_dir 不可靠，所以记下启动时的 cfg"""
        cfg = getattr(sess, "cfg", None)
        if cfg is not None:
            return cfg
        try:
            return C.load_config()
        except Exception:
            return {"log_dir": str(Path(sess.dir).parent.parent / "logs")}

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
        # 两路对齐：晚出第一帧的那一路前面补静音。比较用单调时钟；老的记录（没有单调时间）退回墙上时间
        firsts = {n: (s.get("first_data") if s.get("first_data") is not None else meta["started_wall"]) for n, s in have.items()}
        base = min(firsts.values())
        inputs, expected = [], 0.0
        with sess.mlock:
            for n in have:
                delay = max(0, int(round((firsts[n] - base) * 1000.0)))
                secs = lc.pcm_seconds(d / f"{n}.pcm")
                srcs[n]["seconds"] = round(secs, 2)
                srcs[n]["delay_ms"] = delay
                inputs.append((d / f"{n}.pcm", delay))
                expected = max(expected, delay / 1000.0 + secs)
        up = Path(cfg["upload_dir"])
        up.mkdir(parents=True, exist_ok=True)
        stem = (T.sanitize_name(meta["title"]) or default_title(meta["started_wall"]))[:60]
        part = up / f".{stem}.{d.name}.part.m4a"
        try:
            d_.encode(inputs, part)
            dur = d_.probe(part)
            if abs(dur - expected) > DURATION_TOLERANCE:
                raise LiveError(f"编码后的时长（{dur:.1f} 秒）和录到的时长（{expected:.1f} 秒）对不上，没有保存")
            dest = self._place(part, up, stem)
        finally:
            part.unlink(missing_ok=True)
        # 从这里开始 m4a 已经就位：后面任何一步出问题都不能把这次保存当成失败（录音已经安全了）
        try:
            os.utime(dest, (meta["started_wall"], meta["started_wall"]))      # 上传录音的“录音时间”取文件修改时间：用开始录音的时间
        except OSError as e:
            activity.error(cfg, "实时转录：设置录音时间失败", str(e), target=meta["title"])
        with sess.mlock:
            meta.update(state="saved", result={"path": str(dest)})          # 先在磁盘上记一笔：崩溃后恢复时知道已经保存过，不会再存一份
            try:
                write_meta(d, meta)
            except OSError:
                pass
        if not cfg.get("live_keep_pcm"):                                    # m4a 已经好了，才删 PCM（live_keep_pcm：调试用，留着）
            for name in PCM_NAMES:
                try:
                    (d / name).unlink(missing_ok=True)
                except OSError as e:
                    activity.error(cfg, "实时转录：删除原始 PCM 失败", str(e), target=meta["title"])
        rec_id = _rec_id(dest)
        job_id, note = None, None
        if meta.get("auto_transcribe", True) and d_.submit:
            try:
                made = d_.submit([{"id": rec_id, "title": meta["title"], "path": str(dest), "recorded": meta["started"]}],
                                 language=meta["language"], num_speakers=meta.get("num_speakers"))
                job_id = made[0]["id"] if made else None
            except Exception as e:                  # 录音已经保存好了：加不进队列只提示，不当作失败
                note = f"录音已保存，但没能加入转录队列：{e}"
                activity.error(cfg, "实时转录：加入转录队列失败", str(e), target=meta["title"])
        result = {"rec_id": rec_id, "job_id": job_id, "path": str(dest), "duration": round(dur, 1), "note": note}
        with sess.mlock:
            meta.update(state="done", result=result, error=None)
            try:
                write_meta(d, meta)
            except OSError as e:                   # 写不了“已完成”也没关系：m4a、任务都已经有了
                activity.error(cfg, "实时转录：写会话记录失败", str(e), target=meta["title"])
        parts = "，".join(f"{srcs[k]['label']} {srcs[k]['seconds']:.0f}s" for k in have)
        activity.log(cfg, "实时转录：结束", f"{meta['title']}，{dur:.0f} 秒（{parts}）；已保存为 {dest.name}" +
                     ("，已加入转录队列" if job_id else ""), target=meta["title"], secs=dur)
        return result

    @staticmethod
    def _place(part: Path, up: Path, stem: str) -> Path:
        """把编码好的文件放到 upload_dir 里，**绝不覆盖**已有的同名文件：用硬链接（目标已存在就失败），冲突就换 “(2)”“(3)”"""
        n = 1
        while True:
            dest = up / (f"{stem}.m4a" if n == 1 else f"{stem} ({n}).m4a")
            try:
                os.link(part, dest)
                return dest
            except FileExistsError:
                n += 1
                if n > 500:
                    raise LiveError("upload 文件夹里同名文件太多，没法保存") from None
            except OSError:
                if dest.exists():              # 不支持硬链接的文件系统：退回“先判断再改名”（有极小的竞争窗口）
                    n += 1
                    continue
                os.rename(part, dest)
                return dest

    # ------------------------------------------------------------ 放弃
    def discard(self, cfg, sid: str, confirm=False) -> dict:
        """放弃：停录音，删掉这个会话的 PCM。已经保存的（done）不能放弃。先把状态写成“已放弃”，再删文件"""
        if confirm is not True:
            raise LiveError("放弃录音需要确认（confirm: true）")
        d = session_dir(cfg, sid)
        lock = self._oplock(sid)
        if not lock.acquire(blocking=False):
            raise LiveError("正在处理这段录音（结束或放弃），请稍等")
        try:
            sess = self._load(cfg, sid, ("interrupted", "failed"))
            if sess.meta["state"] in ("finalizing", "saved"):
                raise LiveError("正在保存，不能放弃")
            sess.stop_event.set()
            if sess.thread and sess.thread is not threading.current_thread():
                sess.thread.join(timeout=5)
            self._stop_procs(sess)                        # 停不掉就抛错，什么都不删（进程还在录，队列也继续挂着）
            self._release(sess)                           # 进程都停了：不管后面成败，转录队列都要放开
            with sess.mlock:
                sess.meta.update(state="discarded", ended_wall=self.deps.clock())
                try:
                    write_meta(d, sess.meta)              # 写不了状态就不删：PCM 还在，会话标成中断，用户可以再试
                except OSError:
                    sess.meta.update(state="interrupted", error="放弃时写不了会话记录，录音数据没有删除")
                    with self._lock:
                        self._active.pop(sid, None)
                    raise
            with self._lock:
                self._active.pop(sid, None)
            for name in PCM_NAMES:
                (d / name).unlink(missing_ok=True)
            activity.log(cfg, "实时转录：放弃", "录音数据已删除", target=sess.meta["title"])
            return {"ok": True}
        finally:
            lock.release()

    # ------------------------------------------------------------ 服务器退出
    def shutdown(self, cfg) -> list:
        """服务器退出前调用：停掉所有还在录的会话的录音进程（**不删 PCM**），状态标成 interrupted，下次启动后可以保存或放弃。
        否则录音进程会在服务器死后继续录（监控线程也没了，到点不会自动停）。返回处理了哪些 sid"""
        with self._lock:
            sessions = list(self._active.values())
        done = []
        for sess in sessions:
            if sess.starting or sess.meta["state"] != "recording":
                continue
            try:
                sess.stop_event.set()
                self._stop_procs(sess)
            except LiveError:
                pass
            with sess.mlock:
                sess.meta.update(state="interrupted", ended_wall=self.deps.clock(),
                                 error="服务器退出时这段录音还没结束（已录的部分还在）")
                try:
                    write_meta(sess.dir, sess.meta)
                except OSError:
                    pass
            self._release(sess)
            with self._lock:
                self._active.pop(sess.sid, None)
            activity.log(cfg, "实时转录：服务器退出，录音已中断", "已录的部分保留，下次启动后可以保存或放弃", target=sess.meta["title"])
            done.append(sess.sid)
        return done

    # ------------------------------------------------------------ 恢复
    def recover(self, cfg) -> list:
        """服务器启动时调用：找到上次还在录的会话，结束遗留的录音进程（先核对 pid 的命令行确实是我们当初启动的），
        把会话标成 interrupted，等用户选择保存还是放弃。同时清掉 upload 文件夹里遗留的 .part。返回处理了哪些 sid"""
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
            if meta.get("state") not in ACTIVE + ("saved",) or d.name in self._active:
                continue
            if self._owner_alive(meta):
                continue                    # 另一个 VoiceNote 还活着，会话是它的
            killed = []
            procs = [(n, s) for n, s in meta.get("sources", {}).items()]
            if meta.get("caffeinate"):
                procs.append(("caffeinate", meta["caffeinate"]))
            if meta.get("worker"):
                procs.append(("worker", meta["worker"]))
            for name, s in procs:
                pid, argv = s.get("pid"), s.get("argv")
                matches = d_.same_module_command if name == "worker" else d_.same_command
                if pid and matches(pid, argv):
                    d_.kill_pid(pid, sleep=d_.sleep)
                    killed.append(f"{name}（pid {pid}）")
            if meta.get("state") == "saved":       # 上次已经保存了 m4a，只是没来得及写完收尾：当作已保存
                meta.update(state="done", error=None)
            else:
                meta.update(state="interrupted", ended_wall=meta.get("ended_wall") or max(
                    (p.stat().st_mtime for p in d.glob("*.pcm")), default=meta["started_wall"]),
                    error="服务器重启时这段录音还没结束（已保存的部分还在）")
            try:
                write_meta(d, meta)
            except OSError:
                continue
            activity.error(cfg, "实时转录：发现中断的录音", f"{meta['title']}；结束了遗留进程：{'、'.join(killed) or '无'}", target=meta["title"])
            done.append(d.name)
        self._clean_parts(cfg)
        return done

    def _owner_alive(self, meta) -> bool:
        """这个会话是不是另一个还活着的 VoiceNote 服务器的：pid 对得上，并且进程启动时间和当时记的一样（pid 被别的程序复用时启动时间不同）"""
        d_ = self.deps
        owner, started = meta.get("server_pid"), meta.get("server_started")
        if not owner or owner == d_.server_pid() or not started:
            return False
        return d_.process_started(owner) == started

    def _clean_parts(self, cfg) -> None:
        """upload 文件夹里遗留的编码中间文件（.…part.m4a，隐藏文件）。只删我们自己命名的"""
        up = Path(cfg["upload_dir"])
        if not up.is_dir():
            return
        for f in up.glob(".*.part.m4a"):
            try:
                f.unlink()
            except OSError:
                pass


def _clean_beat(d: Path) -> dict:
    try:
        st = json.loads((Path(d) / "worker.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(st, dict):
        return {}
    out = dict(st)
    for key in ("ts", "lag", "skipped_seconds", "processed_to"):
        try:
            v = float(st.get(key, 0) or 0)
            out[key] = v if v == v and abs(v) < 1e12 else 0.0
        except (TypeError, ValueError):
            out[key] = 0.0
    if out.get("state") is not None and not isinstance(out["state"], str):
        out["state"] = ""
    for key in ("error", "model"):
        if not isinstance(out.get(key, ""), str):
            out[key] = str(out.get(key))
    return out


def _rec_id(path) -> str:
    from .library import rec_id_for
    return rec_id_for(path)
