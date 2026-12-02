"""实时转录的识别进程：边录边出文字（草稿）。规格：docs/realtime-transcription-plan.md 第 5.5 节、第 14 节

用法：python -m voicenote.live_worker <会话目录> [--config <config.json>]
由 live.Manager 在开始录音后启动，和录音进程一样被监控、被停止。**它崩溃、跟不上、出错，都只影响实时文字，不影响录音。**

做什么：读会话目录里的 mic.pcm / system.pcm（边录边增长）→ 按两路第一帧的时间差对齐、相加成一路 →
每 0.5 秒喂一次语音检测 → 按停顿切段（停顿 ≥0.5 秒或满 15 秒）→ 每段识别一次 → 追加写 text.jsonl。
每段只识别一次，出来就不再改（Whisper 不管多短都按 30 秒补齐，反复识别同一段太贵）。
识别跟不上时：等待识别的语音落后超过 live_max_lag 秒，就丢掉最早的，写一条 skipped，保证文字不会越落越远。

文件（都在会话目录里）：text.jsonl（每段一行）、worker.json（心跳和状态，每秒刷新）。
本模块顶层只用标准库（纯逻辑部分在 CI 里测）；numpy / faster_whisper（语音检测）/ mlx_whisper（识别）只在真实的检测器和识别器里懒加载。
"""
import array
import json
import math
import os
import re
import signal
import sys
import time
from pathlib import Path

RATE = 16000
CHUNK = 512                       # Silero 一次看 512 个样本
CHUNK_S = CHUNK / RATE            # 0.032 秒：一个语音概率对应的时长
BLOCK_S = 0.5                     # 读音频、喂检测器的单位
BLOCK = int(RATE * BLOCK_S)
PAD = 0.2                         # 每段前后多留一点，免得切掉字头字尾
KEEP_S = 90.0                     # 音频缓冲最多留多久（要大于最长一段 + 最大落后）
CONTEXT_S = 3.0                   # 每次给检测器看最近几秒（它每次调用状态清零，要有点上下文）
MODEL_DEFAULT = "mlx-community/whisper-large-v3-turbo"


# ---------------------------------------------------------------- 切段
class Segmenter:
    """把“每 32 毫秒一个语音概率”切成一段一段的话。

    开始：概率 ≥ on。继续：概率 ≥ off（滞回：中间稍微低一点不算断）。结束：连续静音 ≥ min_silence 秒。
    一段超过 max_len 秒就强行切开（接着往下说，下一段紧接着开始）。语音不足 min_speech 秒的当噪声丢掉。
    返回的 (起点, 终点) 前后各加 PAD 秒，并保证相邻两段不重叠。"""

    def __init__(self, min_silence=0.5, max_len=15.0, min_speech=0.3, on=0.5, off=0.35):
        self.min_silence, self.max_len, self.min_speech, self.on, self.off = min_silence, max_len, min_speech, on, off
        self.speech = False
        self.start = 0.0
        self.last_voice = 0.0
        self.prev_end = 0.0

    def feed(self, probs, t0: float) -> list:
        """probs[i] 是 [t0 + i*CHUNK_S, t0 + (i+1)*CHUNK_S) 这一小块的语音概率。返回这次结束的段 [(起点, 终点)]"""
        out = []
        for i, p in enumerate(probs):
            t = t0 + i * CHUNK_S
            end_of_chunk = t + CHUNK_S
            if not self.speech:
                if p >= self.on:
                    self.speech, self.start, self.last_voice = True, t, end_of_chunk
                continue
            if p >= self.off:
                self.last_voice = end_of_chunk
            if end_of_chunk - self.last_voice >= self.min_silence:
                self._close(out, self.last_voice)
                self.speech = False
            elif end_of_chunk - self.start >= self.max_len:
                self._close(out, end_of_chunk)
                self.start, self.last_voice = end_of_chunk, end_of_chunk      # 还在说：下一段紧接着
        return out

    def flush(self, t_now: float) -> list:
        """录音结束：把还没结束的那一段收尾"""
        out = []
        if self.speech:
            self._close(out, max(self.last_voice, min(t_now, self.last_voice + self.min_silence)))
            self.speech = False
        return out

    def _close(self, out, end):
        if end - self.start >= self.min_speech:
            a = max(self.prev_end, self.start - PAD)
            b = end + PAD
            out.append((a, b))
            self.prev_end = b


# ---------------------------------------------------------------- 读两路 PCM
class Reader:
    """读会话目录里的 mic.pcm / system.pcm（边录边增长），按两路第一帧的时间差对齐，相加（限幅）成一路，每 0.5 秒一块。

    delays：{来源名: 这一路比最早的那一路晚开始多少秒}。混音时间线的 0 点 = 最早出第一帧的那一路。
    一块要等所有“还活着”的来源都有足够的数据才给；某一路超过 stall_s 秒没有新数据，或者被标成死了（录音进程退出），就不再等它（按静音算）。
    纯 Python（array），不需要 numpy。"""

    def __init__(self, session_dir, delays: dict, clock=time.time, stall_s=3.0):
        self.dir = Path(session_dir)
        self.delay = {n: int(round(d * RATE)) for n, d in delays.items()}
        self.clock = clock
        self.stall_s = stall_s
        self.pos = 0                                   # 下一块在混音时间线上的起点（样本数）
        self.dead = set()
        self._last_size = {n: 0 for n in delays}
        self._last_growth = {n: clock() for n in delays}

    @property
    def end_time(self) -> float:
        return self.pos / RATE

    def mark_dead(self, name):
        self.dead.add(name)

    def _size(self, name) -> int:
        try:
            n = (self.dir / f"{name}.pcm").stat().st_size // 2
        except OSError:
            n = 0
        if n > self._last_size[name]:
            self._last_growth[name] = self.clock()
        self._last_size[name] = n
        return n

    def _load(self, name, lo, hi):
        """这一路的样本 [lo, hi)（自己的时间线，可以超出文件范围：超出的部分是 0）"""
        out = array.array("h", [0]) * (hi - lo)
        a, b = max(lo, 0), min(hi, self._last_size[name])
        if b > a:
            try:
                with open(self.dir / f"{name}.pcm", "rb") as f:
                    f.seek(a * 2)
                    data = f.read((b - a) * 2)
            except OSError:
                return out
            data = data[: len(data) // 2 * 2]
            chunk = array.array("h")
            chunk.frombytes(data)
            if sys.byteorder == "big":
                chunk.byteswap()
            out[a - lo:a - lo + len(chunk)] = chunk
        return out

    def _ready(self, name, end) -> bool:
        """这一路的数据够不够做到混音时间 end（样本）这一块"""
        return self._last_size[name] >= end - self.delay[name]

    def _waiting_on(self, end):
        """还在等哪些来源（已经死了、或者停滞太久的不算）"""
        now = self.clock()
        out = []
        for n in self.delay:
            if n in self.dead or self._ready(n, end):
                continue
            if now - self._last_growth[n] >= self.stall_s and self._last_size[n] > 0:
                continue                                # 开始录了又停了：不等它
            if now - self._last_growth[n] >= self.stall_s * 3:
                continue                                # 一直没有数据（比如启动失败）：也别一直等
            out.append(n)
        return out

    def read_blocks(self) -> list:
        """现在能给的所有整块：[(起点秒, array('h'))]"""
        for n in self.delay:
            self._size(n)
        out = []
        while True:
            end = self.pos + BLOCK
            if self._waiting_on(end):
                break
            if all(self._last_size[n] <= max(0, self.pos - self.delay[n]) for n in self.delay if n not in self.dead) and \
                    all(not self._ready(n, end) for n in self.delay if n not in self.dead):
                break                                   # 没有一路有新数据：别凭空造静音块
            out.append((self.pos / RATE, self._mix(self.pos, end)))
            self.pos = end
        return out

    def _mix(self, lo, hi):
        mixed = array.array("i", [0]) * (hi - lo)
        for n in self.delay:
            if n in self.dead and self._last_size[n] <= max(0, lo - self.delay[n]):
                continue
            seg = self._load(n, lo - self.delay[n], hi - self.delay[n])
            for i, v in enumerate(seg):
                mixed[i] += v
        return array.array("h", [32767 if v > 32767 else -32768 if v < -32768 else v for v in mixed])

    def flush(self) -> list:
        """录音结束：把最后不足一块的尾巴也给出来（至少 0.1 秒）"""
        for n in self.delay:
            self._size(n)
        have = max((self._last_size[n] + self.delay[n] for n in self.delay), default=0)
        if have - self.pos < RATE // 10:
            return []
        lo, hi = self.pos, have
        out = [(lo / RATE, self._mix(lo, hi))]
        self.pos = hi
        return out


# ---------------------------------------------------------------- 音频缓冲
class AudioStore:
    """最近一段混音（按时间切片）。切段、识别都从这里取"""

    def __init__(self):
        self.t0 = 0.0
        self.buf = array.array("h")

    def append(self, t: float, block):
        if not self.buf:
            self.t0 = t
        self.buf.extend(block)

    @property
    def end_time(self) -> float:
        return self.t0 + len(self.buf) / RATE

    def slice(self, a: float, b: float):
        i, j = max(0, int(round((a - self.t0) * RATE))), min(len(self.buf), int(round((b - self.t0) * RATE)))
        return self.buf[i:j] if j > i else array.array("h")

    def recent(self, seconds: float):
        return self.buf[-int(seconds * RATE):]

    def slice_samples(self, lo: int, hi: int):
        """按“混音时间线上的样本序号”切（lo、hi 是从会话 0 点算起的样本数）；超出缓冲的部分丢掉"""
        base = int(round(self.t0 * RATE))
        i, j = max(0, lo - base), min(len(self.buf), hi - base)
        return self.buf[i:j] if j > i else array.array("h")

    def trim(self, before: float):
        cut = int(round((before - self.t0) * RATE))
        if cut > 0:
            del self.buf[:cut]
            self.t0 += cut / RATE


# ---------------------------------------------------------------- 幻觉过滤
_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def looks_hallucinated(text: str, segments: list) -> bool:
    """Whisper 在静音 / 噪声上常常编出“谢谢观看”“Thank you.”之类，或者陷进重复的循环。这些不能当成会议内容。
    规则（宁可漏掉也别冤枉真话）：没有任何文字；整段“很可能没人说话”且识别信心低；重复的循环（压缩率很高）"""
    if not text or not _PUNCT.sub("", text):
        return True
    segs = segments or []
    if segs:
        no_speech = sum(s.get("no_speech_prob", 0.0) for s in segs) / len(segs)
        logprob = sum(s.get("avg_logprob", 0.0) for s in segs) / len(segs)
        ratio = max(s.get("compression_ratio", 0.0) for s in segs)
        if no_speech > 0.6 and logprob < -1.0:
            return True
        if ratio > 2.8 and _repeats(text):
            return True
    return False


def _repeats(text: str) -> bool:
    """同一小段文字连续重复很多次"""
    t = _PUNCT.sub("", text)
    if len(t) < 12:
        return False
    for size in range(1, 9):
        chunk = t[:size]
        if chunk and t.count(chunk) * size >= len(t) * 0.8 and t.count(chunk) >= 5:
            return True
    words = text.lower().split()
    return len(words) >= 8 and len(set(words)) <= max(2, len(words) // 5)


# ---------------------------------------------------------------- 主循环
class Worker:
    META_FAILS = 5                    # 连续这么多次读不了 meta.json 才算会话没了（写 meta 的瞬间可能读到半截）
    MAX_ERRORS_IN_ROW = 5             # 连续这么多段识别出错：停下来，把原因写进 worker.json（录音不受影响）
    FINISH_S = 20.0                   # 会话结束后最多再花这么久把已经切好的段识别完；识别不完的完整转写里会有
    CTX_CHUNKS = int(CONTEXT_S / CHUNK_S)

    def __init__(self, session_dir, cfg, reader, detector, recognizer, clock=time.time, sleep=time.sleep,
                 display_offset=0.0, model="", prompt="", apply_text=None):
        self.dir = Path(session_dir)
        self.cfg = cfg
        self.reader, self.detector, self.recognizer = reader, detector, recognizer
        self.clock, self.sleep = clock, sleep
        self.display_offset = display_offset
        self.model, self.prompt = model, prompt
        self.apply_text = apply_text or (lambda t: t)
        self.language = cfg.get("language") or "auto"
        self.max_lag = float(cfg.get("live_max_lag", 30))
        self.store = AudioStore()
        self.seg = Segmenter(max_len=float(cfg.get("live_max_segment", 10)))
        self.pending = []               # [(起点, 终点)]
        self.vad_chunks = 0             # 已经喂给检测器的 chunk 数
        self.n_lines = 0
        self.segments_done = 0
        self.skipped_seconds = 0.0
        self.errors = 0
        self.errors_in_row = 0
        self.last_error = ""
        self.finished = False
        self.state = "running"
        self.closing = False
        self.closing_since = None
        self.stop_requested = False
        self.meta_fails = 0
        self._last_meta = 0.0
        self._last_beat = 0.0
        self._server_pid = None

    # ---------- 会话状态
    def server_alive(self) -> bool:
        pid = self._server_pid
        if not pid:
            return True
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return True              # 没权限查：当作还活着

    def check_session(self, force=False):
        """每秒看一次会话记录：不在录了就收尾；某一路的录音进程退出了就别等它；服务器没了就结束"""
        now = self.clock()
        if not force and now - self._last_meta < 1.0:
            return
        self._last_meta = now
        try:
            meta = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
            self.meta_fails = 0
        except (OSError, ValueError):
            self.meta_fails += 1
            if self.meta_fails >= self.META_FAILS:
                self._finish("finished", "读不到会话记录，结束")
            return
        self._server_pid = meta.get("server_pid")
        for name, src in (meta.get("sources") or {}).items():
            if src.get("exit") is not None and name in self.reader.delay:
                self.reader.mark_dead(name)
        if not self.server_alive():
            self._finish("finished", "服务器已经退出")
        elif meta.get("state") != "recording" and not self.closing:
            self.closing, self.closing_since = True, now

    # ---------- 一步
    def step(self) -> bool:
        """做一件事。返回这次有没有做事（没有就让调用方睡一会儿）"""
        if self.finished:
            return False
        if self.stop_requested:
            self._finish("finished", "")
            return True
        self.check_session()
        if self.finished:
            return True
        did = self._read_and_detect()
        self._enforce_lag()
        if self.closing and not did and not self.pending:
            self._finish_closing()
            return True
        if self.pending:
            if self.closing and self.clock() - self.closing_since >= self.FINISH_S:
                self._finish("finished", "")
                return True
            self._recognize(self.pending.pop(0))
            did = True
        self.heartbeat()
        return did

    def _read_and_detect(self) -> bool:
        blocks = self.reader.read_blocks()
        if self.closing:
            if not blocks:
                blocks = self.reader.flush()
        for t, block in blocks:
            self.store.append(t, block)
        if not blocks:
            if self.closing:
                self.pending += self.seg.flush(self.reader.end_time)
            return False
        avail = int(round(self.store.end_time * RATE)) // CHUNK
        step = self.CTX_CHUNKS // 2          # 检测器每次最多看 CTX_CHUNKS 个：新的最多 step 个，前面留 step 个当上下文
        while self.vad_chunks < avail:       # 积压很多（识别期间音频一直在录）就分批：一次喂不完的话前面的会被漏掉
            upto = min(avail, self.vad_chunks + step)
            n = upto - self.vad_chunks
            recent = self.store.slice_samples(max(0, upto - self.CTX_CHUNKS) * CHUNK, upto * CHUNK)
            probs = self.detector.probs(recent, n)
            self.pending += self.seg.feed(probs, upto * CHUNK_S - len(probs) * CHUNK_S)
            self.vad_chunks = upto
        self.store.trim(max(0.0, self.store.end_time - KEEP_S))
        return True

    def _enforce_lag(self):
        """等着识别的语音落后太多：丢掉最早的，保证文字不会越落越远"""
        newest = self.reader.end_time
        while self.pending and newest - self.pending[0][1] > self.max_lag:
            a, b = self.pending.pop(0)
            self.skipped_seconds += b - a
            self._write({"i": self.n_lines, "start": round(a + self.display_offset, 2), "end": round(b + self.display_offset, 2),
                         "skipped": True})

    def _recognize(self, seg):
        a, b = seg
        audio = self.store.slice(a, b)
        if len(audio) < RATE // 5:
            return
        try:
            text, lang, parts = self.recognizer.transcribe(audio, self.language, self.prompt)
        except Exception as e:
            self.errors += 1
            self.errors_in_row += 1
            self.last_error = f"{type(e).__name__}: {e}"
            if self.errors_in_row >= self.MAX_ERRORS_IN_ROW:
                self._finish("failed", f"连续 {self.errors_in_row} 段识别出错：{self.last_error}")
            return
        self.errors_in_row = 0
        self.segments_done += 1
        text = (text or "").strip()
        if looks_hallucinated(text, parts):
            return
        self._write({"i": self.n_lines, "start": round(a + self.display_offset, 2), "end": round(b + self.display_offset, 2),
                     "text": self.apply_text(text), "lang": lang or ""})

    def _write(self, entry: dict):
        """追加一行。只追加、一次写完整的一行并 flush：读的人要么看到整行，要么看不到"""
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(self.dir / "text.jsonl", "ab") as f:
            f.write(line.encode("utf-8"))
            f.flush()
        self.n_lines += 1

    # ---------- 收尾和心跳
    def _finish_closing(self):
        self._finish("finished", "")

    def _finish(self, state, error):
        self.finished = True
        self.state = state
        if error:
            self.last_error = error
        self.heartbeat(force=True)

    def heartbeat(self, force=False):
        now = self.clock()
        if not force and now - self._last_beat < 1.0:
            return
        self._last_beat = now
        newest = self.reader.end_time
        lag = max(0.0, newest - self.pending[0][1]) if self.pending else 0.0
        st = {"pid": os.getpid(), "model": self.model, "state": self.state, "ts": now,
              "processed_to": round(newest, 2), "lag": round(lag, 1), "segments": self.segments_done,
              "skipped_seconds": round(self.skipped_seconds, 1), "errors": self.errors, "error": self.last_error}
        tmp = self.dir / "worker.json.tmp"
        try:
            tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.dir / "worker.json")
        except OSError:
            pass

    def request_stop(self, *_):
        self.stop_requested = True

    def run(self):
        while not self.finished:
            if not self.step():
                self.sleep(0.1)


# ---------------------------------------------------------------- 真实的语音检测器和识别器（懒加载 numpy / faster_whisper / mlx_whisper）
class SileroDetector:
    """Silero VAD（faster-whisper 自带的 onnx 模型）。每次调用状态清零，所以每次给它最近几秒的音频，只取最后 n 个概率"""

    def __init__(self):
        from faster_whisper.vad import get_vad_model
        import numpy as np
        self.np = np
        self.model = get_vad_model()

    def probs(self, recent, n):
        if n <= 0 or len(recent) < CHUNK:
            return []
        np = self.np
        usable = len(recent) // CHUNK * CHUNK
        audio = np.frombuffer(recent[-usable:].tobytes(), dtype=np.int16).astype(np.float32) / 32768.0
        out = np.asarray(self.model(audio)).reshape(-1)
        return [float(x) for x in out[-n:]]


class MlxRecognizer:
    """mlx-whisper（Apple GPU）。每段识别一次，不带上一段的内容（condition_on_previous_text=False：错误不会传染）"""

    def __init__(self, model=MODEL_DEFAULT):
        import mlx_whisper
        import numpy as np
        self.mlx, self.np, self.model = mlx_whisper, np, model
        self.mlx.transcribe(np.zeros(RATE * 2, dtype=np.float32), path_or_hf_repo=model)      # 预热：加载模型

    def transcribe(self, audio, language, prompt):
        np = self.np
        x = np.frombuffer(audio.tobytes(), dtype=np.int16).astype(np.float32) / 32768.0
        kw = {"path_or_hf_repo": self.model, "condition_on_previous_text": False}
        lang = None if language in ("auto", "multi", "", None) else language.split("-")[0]
        if lang:
            kw["language"] = lang
        if prompt:
            kw["initial_prompt"] = prompt
        r = self.mlx.transcribe(x, **kw)
        return (r.get("text") or "").strip(), r.get("language"), r.get("segments") or []


def build_prompt(cfg, language) -> str:
    """学到的术语和人名，让识别一开始就倾向写对；中文时前面加一句让它输出简体（和 backends.transcribe_local 一致）"""
    from . import learning
    p = learning.initial_prompt(cfg) or ""
    if language.startswith("zh"):
        p = "以下是普通话的句子。" + p
    return p


def build_text_fixer(cfg):
    """套用你以前改出来的词条（和转写完成后一样的规则）"""
    from . import learning

    def fix(text):
        try:
            return learning.apply_to_utterances(cfg, [{"text": text}])[0]["text"]
        except Exception:
            return text
    return fix


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    config_path = None
    if "--config" in argv:
        i = argv.index("--config")
        config_path = argv[i + 1]
        del argv[i:i + 2]
    if len(argv) != 1:
        print("用法：python -m voicenote.live_worker <会话目录> [--config <config.json>]", file=sys.stderr)
        return 2
    sdir = Path(argv[0])
    from . import config as C
    if config_path:
        C.CONFIG_PATH = Path(config_path)
    cfg = C.load_config()
    meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
    srcs = {n: s for n, s in meta["sources"].items() if s.get("first_data") is not None}
    if not srcs:
        print("会话里没有任何一路有声音数据", file=sys.stderr)
        return 2
    base = min(s["first_data"] for s in srcs.values())
    delays = {n: s["first_data"] - base for n, s in srcs.items()}
    base_wall = min((s.get("first_data_wall") or meta["started_wall"]) for s in srcs.values())
    session_cfg = dict(cfg, language=meta.get("language") or cfg.get("language") or "auto")
    model = cfg.get("live_model") or MODEL_DEFAULT
    worker = None
    try:
        recognizer = MlxRecognizer(model)
        detector = SileroDetector()
        reader = Reader(sdir, delays)
        worker = Worker(sdir, session_cfg, reader, detector, recognizer, display_offset=base_wall - meta["started_wall"], model=model,
                        prompt=build_prompt(cfg, session_cfg["language"]), apply_text=build_text_fixer(cfg))
    except Exception as e:
        # 起不来（没装 mlx、模型没下载、没网）：把原因写下来让页面显示，然后退出。录音不受影响
        (sdir / "worker.json").write_text(json.dumps({"pid": os.getpid(), "model": model, "state": "failed", "ts": time.time(),
                                                      "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False), encoding="utf-8")
        print(f"实时识别起不来：{type(e).__name__}: {e}", file=sys.stderr)
        return 3
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, worker.request_stop)
    worker.run()
    return 0 if worker.state != "failed" else 4


if __name__ == "__main__":
    sys.exit(main())
