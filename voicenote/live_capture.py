"""实时转录的录音部分：设备列表、录音命令、进程启动 / 停止、读音量、混音编码命令。

只用标准库（被 gui.py 导入，CI 里什么都没装）。所有外部程序都用**参数列表**启动，从不经过 shell；
设备名只接受设备列表里出现过的。启动进程、跑外部命令都可以注入，测试里换成假的。
外部程序：ffmpeg / ffprobe（录麦克风、混音、读时长）、vn-syscapture（ScreenCaptureKit 录系统声音，见 native/syscapture.swift）、
caffeinate（录音时不让 Mac 空闲睡眠）、ps（核对进程的命令行）。
"""
import array
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

SR = 16000
BYTES_PER_SEC = SR * 2            # 16 kHz、单声道、16 位
SYSTEM_SCK = "screencapturekit"
DEVICE_PREFIX = "device:"
MIC_DEFAULT = "default"
LOG_LIMIT = 64 * 1024             # capture.log 最多留多少字节
UNKILLABLE = "仍没退出"           # stop_process 返回的说明里带这几个字，就表示 SIGKILL 之后进程还活着


class CaptureError(ValueError):
    """录音相关的错误（界面里作为提示显示）"""


# ---------------------------------------------------------------- 设备列表
_DEV_LINE = re.compile(r"\[(\d+)\]\s+(.*\S)\s*$")


def parse_avfoundation_devices(text: str) -> list:
    """解析 `ffmpeg -f avfoundation -list_devices true -i ""` 的输出，返回音频输入设备名（按编号顺序）。
    输出里有“video devices”和“audio devices”两段，只取后一段；每行形如 `[AVFoundation indev @ 0x…] [2] MacBook Air麦克风`"""
    out, in_audio = [], False
    for line in text.splitlines():
        low = line.lower()
        if "avfoundation audio devices" in low:
            in_audio = True
            continue
        if "avfoundation video devices" in low:
            in_audio = False
            continue
        if not in_audio:
            continue
        m = _DEV_LINE.search(line.split("] ", 1)[1] if line.startswith("[AVFoundation") and "] " in line else line)
        if m:
            out.append((int(m.group(1)), m.group(2)))
    return [name for _, name in sorted(out)]


_DEVICE_CACHE = {"at": 0.0, "names": []}


def list_audio_devices(run=subprocess.run, clock=time.time, max_age=5.0) -> list:
    """现在能用的音频输入设备名。结果缓存几秒，免得页面频繁刷新时反复启动 ffmpeg"""
    now = clock()
    if _DEVICE_CACHE["names"] and now - _DEVICE_CACHE["at"] < max_age:
        return list(_DEVICE_CACHE["names"])
    try:
        p = run(["ffmpeg", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        raise CaptureError(f"读不到音频设备列表：{e}（需要 macOS 和 ffmpeg）") from None
    names = parse_avfoundation_devices((p.stderr or "") + (p.stdout or ""))
    _DEVICE_CACHE.update(at=now, names=names)
    return list(names)


# ---------------------------------------------------------------- 录音命令
@dataclass
class CaptureSpec:
    name: str            # "mic" / "system"
    argv: list           # 完整的命令（参数列表）
    out_path: Path       # PCM 文件
    label: str           # 给人看的：“麦克风：MacBook Air麦克风”


def build_mic_argv(device: str, out_path) -> list:
    """用 ffmpeg 录一个 avfoundation 音频输入：16 kHz 单声道 16 位小端，边录边写（flush_packets）"""
    # -af aresample=async=1000：真机实测 avfoundation 的时间戳比采样钟慢，不补的话文件只有真实时长的 87%（一小时少 7 分钟，
    # 两路混音会错位）；有了它是 99%。时间戳有空洞就用静音补齐，让文件时长跟着墙钟走
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "avfoundation", "-i", f":{device}",
            "-af", "aresample=async=1000", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-flush_packets", "1", "-y", str(out_path)]


def resolve_mic(value, devices: list) -> str:
    """请求里的麦克风设置 → 设备名。None 表示不录；"default" 是系统默认；其余必须在设备列表里"""
    if value in (None, "", "none"):
        return ""
    if value == MIC_DEFAULT:
        return MIC_DEFAULT
    if not isinstance(value, str) or value not in devices:
        raise CaptureError(f"没有这个麦克风：{value!r}（现有设备：{'、'.join(devices) or '无'}）")
    return value


def resolve_system(value, devices: list):
    """请求里的系统声音设置 → (种类, 设备名)。None / "none" 表示不录；"screencapturekit"；"device:<名称>" """
    if value in (None, "", "none"):
        return None
    if value == SYSTEM_SCK:
        return (SYSTEM_SCK, "")
    if isinstance(value, str) and value.startswith(DEVICE_PREFIX):
        name = value[len(DEVICE_PREFIX):]
        if name not in devices:
            raise CaptureError(f"没有这个音频设备：{name!r}（现有设备：{'、'.join(devices) or '无'}）")
        return ("device", name)
    raise CaptureError(f"不认识的系统声音来源：{value!r}")


def build_specs(session_dir: Path, mic: str, system, syscapture_bin: str = "") -> list:
    """按（已校验的）麦克风和系统声音设置，生成录音命令。至少要有一路"""
    specs = []
    if mic:
        out = session_dir / "mic.pcm"
        specs.append(CaptureSpec("mic", build_mic_argv(mic, out), out,
                                 "麦克风：" + ("系统默认" if mic == MIC_DEFAULT else mic)))
    if system:
        out = session_dir / "system.pcm"
        kind, name = system
        if kind == SYSTEM_SCK:
            if not syscapture_bin:
                raise CaptureError("没有 vn-syscapture（录系统声音的小程序）")
            specs.append(CaptureSpec("system", [str(syscapture_bin), str(out)], out, "电脑声音（ScreenCaptureKit）"))
        else:
            specs.append(CaptureSpec("system", build_mic_argv(name, out), out, f"电脑声音（设备：{name}）"))
    if not specs:
        raise CaptureError("麦克风和电脑声音至少要选一个")
    return specs


def syscapture_paths(config_dir) -> tuple:
    """(源码, 编译出来的程序)。源码随程序一起安装；程序编到配置目录里（~/.voicenote/bin/vn-syscapture）"""
    return Path(__file__).parent / "native" / "syscapture.swift", Path(config_dir) / "bin" / "vn-syscapture"


def ensure_syscapture(config_dir, run=subprocess.run) -> Path:
    """确保 vn-syscapture 已编译且不比源码旧；第一次用时编译（约 1 秒）。返回程序路径。
    编译失败（没装 Xcode 命令行工具）抛 CaptureError，带说明"""
    src, dst = syscapture_paths(config_dir)
    if not src.is_file():
        raise CaptureError(f"找不到录系统声音的源码 {src}")
    try:
        if dst.is_file() and os.access(dst, os.X_OK) and dst.stat().st_mtime >= src.stat().st_mtime:
            return dst
    except OSError:
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".building")
    try:
        p = run(["swiftc", "-O", "-swift-version", "5", "-o", str(tmp), str(src)], capture_output=True, text=True, timeout=300)
    except FileNotFoundError:
        raise CaptureError("编译不了录系统声音的小程序：没有 swiftc。请先安装 Xcode 命令行工具（终端里运行 xcode-select --install）") from None
    except (OSError, subprocess.SubprocessError) as e:
        raise CaptureError(f"编译录系统声音的小程序失败：{e}") from None
    if p.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise CaptureError(f"编译录系统声音的小程序失败：{(p.stderr or '').strip()[-400:]}")
    os.chmod(tmp, 0o755)
    os.replace(tmp, dst)
    return dst


def build_caffeinate_argv(server_pid: int) -> list:
    """录音期间不让显示器休眠（-d）、不让 Mac 空闲睡眠（-i）；服务器退出时它自己也会退出（-w）。
    显示器休眠时 ScreenCaptureKit 看不到任何显示器，系统声音就录不下去，所以 -d 是必须的"""
    return ["caffeinate", "-d", "-i", "-w", str(int(server_pid))]


# ---------------------------------------------------------------- 进程
class Launcher:
    """启动进程。测试里换成假的（接口：start(argv, log_path) -> 有 pid / poll() / send_signal() / wait(timeout) 的对象）"""

    def start(self, argv: list, log_path=None):
        log = open(log_path, "ab") if log_path else subprocess.DEVNULL
        try:
            return subprocess.Popen([str(a) for a in argv], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=log, shell=False, start_new_session=True)
        except OSError as e:
            raise CaptureError(f"启动不了 {argv[0]}：{e}") from None
        finally:
            if log_path:
                log.close()


def stop_process(proc, sleep=time.sleep, term_after=5.0, kill_after=3.0, step=0.1) -> str:
    """停掉一个进程：先 SIGINT（让 ffmpeg 把数据写完整），等不到就 SIGTERM，再不行 SIGKILL。返回怎么停的。
    进程已经退出就什么都不做"""
    if proc.poll() is not None:
        return "已退出"
    for sig, wait, how in ((signal.SIGINT, term_after, "SIGINT"), (signal.SIGTERM, kill_after, "SIGTERM"),
                           (signal.SIGKILL, kill_after, "SIGKILL")):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            return how
        waited = 0.0
        while waited < wait:
            if proc.poll() is not None:
                return how
            sleep(step)
            waited += step
    return f"SIGKILL（{UNKILLABLE}）"


def process_cmdline(pid: int, run=subprocess.run) -> str:
    """某个 pid 现在的完整命令行（`ps -ww -o command= -p`）；进程不存在返回空字符串"""
    try:
        p = run(["ps", "-ww", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return (p.stdout or "").strip() if p.returncode == 0 else ""


def process_started(pid: int, run=subprocess.run) -> str:
    """进程的启动时间（`ps -o lstart=`）。pid 被复用时启动时间一定不同，和命令行一起核对更可靠"""
    try:
        p = run(["ps", "-ww", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5,
                env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return (p.stdout or "").strip() if p.returncode == 0 else ""


def trim_log(path, limit=1 << 20, keep=LOG_LIMIT) -> None:
    """日志文件超过 limit 就只留最后 keep 字节（录音进程可能一直往里写报错）"""
    try:
        if Path(path).stat().st_size <= limit:
            return
        tail = tail_text(path, keep).encode("utf-8", "replace")
        Path(path).write_bytes(tail)
    except OSError:
        pass


def ascii_signature(text: str) -> list:
    """命令行里只含 ASCII 的那些词。ps 在非 UTF-8 的环境里会把中文转义成 M-x / M^x，没法和原来的参数逐字比较
    （审查发现：设备名带中文时，核对永远通不过，遗留的录音进程就杀不掉）。
    两边都用这个函数处理：带非 ASCII 字符或带 ps 转义的词一律丢掉，剩下的（可执行文件、选项、会话目录里的文件路径）逐个比较"""
    return [w for w in text.split() if w.isascii() and "M-" not in w and "M^" not in w]


def same_module_command(pid: int, argv: list, run=subprocess.run) -> bool:
    """用 `python -m 模块 …` 启动的进程：Homebrew / python.org 的 Python 在 ps 里显示成 `…/Python.app/Contents/MacOS/Python`，
    和我们记的 sys.executable 不一样（审查实测）。所以只比较 `-m` 以后的参数（模块名、会话编号等纯 ASCII 的部分）"""
    if not pid or "-m" not in argv:
        return False
    want = ascii_signature(" ".join(str(a) for a in argv[argv.index("-m"):]))
    got = ascii_signature(process_cmdline(pid, run))
    return bool(want) and "-m" in got and got[got.index("-m"):] == want


def same_command(pid: int, argv: list, run=subprocess.run) -> bool:
    """这个 pid 现在运行的，确实是我们当初用 argv 启动的那个命令吗？（pid 可能被系统复用给别的程序）
    只比较 ASCII 部分；带会话编号的输出路径（20261202-103000-ab12/mic.pcm）在里面，所以别的会话的同类进程也不会误判"""
    if not pid or not argv:
        return False
    want = ascii_signature(" ".join(str(a) for a in argv))
    got = ascii_signature(process_cmdline(pid, run))
    return bool(want) and want == got


def kill_pid(pid: int, sleep=time.sleep, wait=3.0) -> None:
    """按 pid 结束进程（恢复遗留会话时用）：SIGTERM，等一会儿，还在就 SIGKILL。调用前必须先用 same_command 核对"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        waited = 0.0
        while waited < wait:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            sleep(0.1)
            waited += 0.1


# ---------------------------------------------------------------- 读 PCM
def pcm_seconds(path) -> float:
    try:
        return Path(path).stat().st_size / BYTES_PER_SEC
    except OSError:
        return 0.0


def read_tail(path, seconds: float) -> array.array:
    """PCM 文件最后 seconds 秒的 16 位样本（文件在增长时也安全：只读，按偶数字节对齐）"""
    n = int(seconds * BYTES_PER_SEC) // 2 * 2
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - n))
            data = f.read(n)
    except OSError:
        return array.array("h")
    data = data[: len(data) // 2 * 2]
    a = array.array("h")
    a.frombytes(data)
    if sys.byteorder == "big":
        a.byteswap()
    return a


def level_of(samples) -> float:
    """音量 0–1（最大绝对值 / 32768）。没有数据是 0"""
    return max((abs(x) for x in samples), default=0) / 32768.0


def tail_level(path, seconds: float = 0.5) -> float:
    return level_of(read_tail(path, seconds))


# ---------------------------------------------------------------- 混音编码
def build_mix_argv(inputs: list, out_path) -> list:
    """把一到两路 PCM 混成一个 m4a（AAC，16 kHz 单声道 64 kbps）。
    inputs = [(pcm 路径, 延迟毫秒)]：晚开始的那一路前面补静音对齐。两路相加不做归一化（normalize=0），再限幅防爆音"""
    if not 1 <= len(inputs) <= 2:
        raise CaptureError("混音需要一到两路音频")
    argv = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    for path, _ in inputs:
        argv += ["-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", str(path)]
    chains = []
    for i, (_, delay_ms) in enumerate(inputs):
        d = max(0, int(round(delay_ms)))
        chains.append(f"[{i}:a]adelay={d}[a{i}]" if d else f"[{i}:a]anull[a{i}]")
    if len(inputs) == 1:
        graph = ";".join(chains) + ";[a0]alimiter=limit=0.95[m]"
    else:
        graph = ";".join(chains) + ";[a0][a1]amix=inputs=2:normalize=0:duration=longest,alimiter=limit=0.95[m]"
    return argv + ["-filter_complex", graph, "-map", "[m]", "-c:a", "aac", "-b:a", "64k", "-ar", str(SR), "-ac", "1",
                   str(out_path)]


def build_probe_argv(path) -> list:
    return ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)]


def probe_duration(path, run=subprocess.run) -> float:
    """音频文件的时长（秒）。读不出来时抛 CaptureError"""
    try:
        p = run(build_probe_argv(path), capture_output=True, text=True, timeout=60)
        return float((p.stdout or "").strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        raise CaptureError(f"读不出 {Path(path).name} 的时长") from None


def encode_mix(inputs: list, out_path, run=subprocess.run) -> None:
    """混音编码。ffmpeg 失败时抛 CaptureError（带 ffmpeg 的报错）"""
    argv = build_mix_argv(inputs, out_path)
    try:
        p = run(argv, capture_output=True, text=True, timeout=3600)
    except (OSError, subprocess.SubprocessError) as e:
        raise CaptureError(f"混音失败：{e}") from None
    if p.returncode != 0:
        raise CaptureError(f"混音失败（ffmpeg 退出码 {p.returncode}）：{(p.stderr or '').strip()[-400:]}")


def tail_text(path, limit=LOG_LIMIT) -> str:
    """日志文件最后一段文字（排查用）"""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - limit))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""
