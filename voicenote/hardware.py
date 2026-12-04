"""这台机器能怎么算：GPU 还是 CPU、用什么精度、一次批几段。

为什么单独一个模块：转写（CTranslate2）、说话人分离和声纹（PyTorch）各要一份设备选择，
写在一个地方才不会三处不一致（以前 Whisper 写死 cpu、pyannote 用配置里的 device，
结果是配置说用 GPU，其实只有一半在用）。

`device` 配置项支持 `auto`（默认）：有 NVIDIA GPU 就用 CUDA，macOS 有 MPS 就用 MPS，否则 CPU。
"""
import json
import os
import sys
from pathlib import Path

_CACHE = {}
_TORCHCODEC_WARNING_OFF = False

# pip 装的 nvidia-*-cu12 wheel 把 cublas / cudnn 的 DLL 放在 site-packages/nvidia/*/bin。
# Windows 不会自己找这些目录，CTranslate2 于是报 “cublas64_12.dll not found” 或 “cudnn_9*.dll
# not found”；这里提前把它们加进 DLL 搜索路径，并把返回的句柄留住（句柄释放，目录就失效了）。
_CUDA_DLL_SUBDIRS = ("cublas", "cudnn", "cuda_runtime", "cuda_nvrtc", "cufft", "curand")


def is_windows() -> bool:
    return os.name == "nt"


def ensure_cuda_dlls() -> list:
    """Windows 上把 pip 自带 CUDA 运行时的 DLL 目录加进搜索路径。返回加进去的目录。"""
    if not is_windows():
        return []
    if "dll_dirs" in _CACHE:
        return _CACHE["dll_dirs"]
    handles, dirs = [], []
    roots = []
    if getattr(sys, "frozen", False):
        # 打包成 exe 后没有 site-packages：CUDA 运行时的 DLL 被放在 exe 目录（或 _MEIPASS）下的 nvidia/
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        for cand in (base / "nvidia", Path(sys.executable).parent / "nvidia"):
            if cand.is_dir():
                roots.append(str(cand))
    else:
        try:
            import importlib.util
            spec = importlib.util.find_spec("nvidia")
            roots = list(spec.submodule_search_locations) if spec and spec.submodule_search_locations else []
        except (ImportError, ValueError, OSError):
            roots = []
    for root in roots:
        for sub in _CUDA_DLL_SUBDIRS:
            for d in (Path(root) / sub / "bin", Path(root) / sub / "lib"):
                if not d.is_dir():
                    continue
                try:
                    handles.append(os.add_dll_directory(str(d)))
                except (AttributeError, OSError):
                    pass
                dirs.append(str(d))
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
    _CACHE["dll_dirs"] = dirs
    _CACHE["dll_handles"] = handles   # 必须留住：句柄被回收，目录就从搜索路径里消失了
    return dirs


def gpu_info() -> tuple:
    """(有没有可用的 CUDA 卡, 名字, 显存 MB)。没装 torch 或没有卡时返回 (False, "", 0)"""
    if "gpu" in _CACHE:
        return _CACHE["gpu"]
    ensure_cuda_dlls()
    info = (False, "", 0)
    try:
        import torch
        if torch.cuda.is_available() and torch.cuda.device_count() > 0:
            props = torch.cuda.get_device_properties(0)
            info = (True, torch.cuda.get_device_name(0), int(props.total_memory // 1048576))
    except Exception:   # 没装 torch、驱动不对、DLL 缺失：都当作没有 GPU，用 CPU 照样能跑
        pass
    _CACHE["gpu"] = info
    return info


def mps_available() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import torch
        return bool(torch.backends.mps.is_available())
    except Exception:
        return False


def resolve_device(cfg=None) -> str:
    """配置里的 device 落到实际可用的设备：auto | cuda | mps | cpu"""
    want = str((cfg or {}).get("device") or "auto").strip().lower()
    if want in ("cpu", "mps"):
        return want
    if want == "cuda":
        return "cuda" if gpu_info()[0] else "cpu"   # 配了 cuda 但这台机器没有：退回 cpu，不报错
    if gpu_info()[0]:
        return "cuda"
    return "mps" if mps_available() else "cpu"


def torch_device(cfg=None):
    """PyTorch 用的设备对象（pyannote 的 Pipeline / Inference）；pipeline 里的设备字符串给 CTranslate2"""
    import torch
    return torch.device(resolve_device(cfg))


def import_pyannote():
    """导入 pyannote.audio。Windows 上它导入时会抱怨 torchcodec 没装好（系统里没有 FFmpeg 共享库），
    这个警告和我们无关：程序只往里传内存里的波形，从不让它去解码文件。这里把这条警告永久静默掉。"""
    import warnings

    global _TORCHCODEC_WARNING_OFF
    if not _TORCHCODEC_WARNING_OFF:
        # pyannote 这条警告的文字以换行开头，所以正则前面要允许空白
        warnings.filterwarnings("ignore", message=r"\s*torchcodec is not installed correctly")
        # pyannote 会自己把 TF32 关掉（为可复现性）；这一条只是通知，不是问题
        warnings.filterwarnings("ignore", message=r"\s*TensorFloat-32 \(TF32\) has been disabled")
        _TORCHCODEC_WARNING_OFF = True
    import pyannote.audio
    return pyannote.audio


def whisper_device(cfg=None) -> str:
    """Whisper（CTranslate2）实际用的设备：只有 cuda 和 cpu。

    和 resolve_device 不是一回事：macOS 上 resolve_device 可以是 mps（给 PyTorch 的 pyannote 用），
    但 CTranslate2 不认 mps（faster-whisper 的 device 只有 cpu / cuda / auto），传进去会直接报错。"""
    return "cuda" if resolve_device(cfg) == "cuda" else "cpu"


def whisper_compute_type(cfg=None, device=None) -> str:
    """CTranslate2 的计算精度：GPU 用 float16（比 int8_float16 更快且更准），CPU 用 int8。
    device 是 Whisper 实际用的设备（见 whisper_device）；mps 之类 CTranslate2 用不了的，按 CPU 算"""
    device = device or whisper_device(cfg)
    want = str((cfg or {}).get("whisper_compute_type") or "auto").strip().lower()
    if device in ("cpu", "mps") and want in ("float16", "int8_float16"):
        return "int8"
    if want not in ("", "auto"):
        return want
    return "float16" if device == "cuda" else "int8"


def whisper_batch_size(cfg=None, device=None) -> int:
    """批处理转写一次看几段（BatchedInferencePipeline）。**默认 0 = 不用批处理**。

    为什么不默认开：batch 模式先用 VAD 把音频切块、再整段判断语言、逐块解码，实测在中文夹英文的
    录音上会整句漏掉“非主流”的那门语言（同一段 25 秒音频：逐段解码 4 句、批处理只剩 2 句英文），
    而且这台机器上它并不更快（8 分钟音频：逐段 5.0 秒，批处理 7.9 秒）。逐段已经到 90+ 倍实时，
    精度优先。确实很长的单语言录音可以在设置里开到 8–16 试试。"""
    try:
        n = int((cfg or {}).get("whisper_batch_size") or 0)
    except (TypeError, ValueError):
        n = 0
    return max(0, n)


def cpu_threads(cfg=None) -> int:
    """CPU 兜底时 CTranslate2 用几个线程。i7-13700K 是 8P+8E 24 线程，给 16 个最划算；
    再往上加，P 核已经排满，E 核反而拖慢同步开销。"""
    try:
        n = int((cfg or {}).get("whisper_cpu_threads") or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        return n
    return max(1, min(16, os.cpu_count() or 4))


def diarization_enabled(cfg=None) -> bool:
    """说话人分离：auto（能用就用，模型下不下来都能转写）/ on（必须用，失败就报错）/ off（不区分）"""
    return str((cfg or {}).get("diarization") or "auto").strip().lower() != "off"


def tune_torch(cfg=None) -> None:
    """让 GPU 少做没用的保真：tf32 矩阵乘、fp32 精度设置。只影响速度，不影响转写文字"""
    try:
        import torch
        if resolve_device(cfg) == "cuda":
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.allow_tf32 = True
            torch.set_grad_enabled(False)
        elif resolve_device(cfg) == "cpu":
            torch.set_grad_enabled(False)
    except Exception:
        pass


def describe(cfg=None) -> dict:
    """给 doctor、界面的「设置」和日志用的一段硬件说明"""
    device = resolve_device(cfg)              # PyTorch（说话人分离、声纹）用的设备
    wdev = whisper_device(cfg)                # Whisper 用的设备
    has_cuda, name, vram = gpu_info()
    return {
        "os": "windows" if is_windows() else sys.platform,
        "python": sys.version.split()[0],
        "cpu_threads": cpu_threads(cfg),
        "gpu": name if has_cuda else "",
        "vram_mb": vram,
        "has_mps": mps_available(),
        "device": device,
        "whisper_device": wdev,
        "compute_type": whisper_compute_type(cfg, wdev),
        "batch_size": whisper_batch_size(cfg, wdev),
        "diarization": diarization_enabled(cfg),
    }


def summary(cfg=None) -> str:
    """一行话，写在转录日志和 doctor 里"""
    d = describe(cfg)
    if d["whisper_device"] == "cuda":
        extra = f"，批 {d['batch_size']}" if d["batch_size"] else ""
        return f"GPU {d['gpu']}（{d['vram_mb']} MB，{d['compute_type']}{extra}）"
    if d["device"] == "mps":
        return f"转写用 CPU（{d['cpu_threads']} 线程，{d['compute_type']}），说话人分离和声纹用 Apple GPU"
    return f"CPU（{d['cpu_threads']} 线程，{d['compute_type']}）"


# ---------------------------------------------------------------- 缓存：让网页界面不必为了显示显卡名去 import torch
# 网页界面是常驻进程，import torch 会常驻几百 MB 内存、还会建 CUDA 上下文占显存，
# 而它只需要“显示”这些信息。所以真正探测过 torch 的进程（doctor、转写子进程）把结果写进
# ~/.voicenote/hardware.json，界面读这个文件。
def cache_path() -> Path:
    from . import config as C
    return C.CONFIG_PATH.parent / "hardware.json"


def save_cache(cfg=None) -> dict:
    info = describe(cfg)
    try:
        p = cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        from .transcript import write_atomic
        write_atomic(p, json.dumps(info, ensure_ascii=False, indent=2))
    except OSError:
        pass
    return info


def cached(cfg=None) -> dict:
    """界面用：能读到缓存就带上显卡信息，读不到就只报配置（不 import torch）"""
    cheap = {
        "os": "windows" if is_windows() else sys.platform,
        "python": sys.version.split()[0],
        "cpu_threads": cpu_threads(cfg),
        "device": str((cfg or {}).get("device") or "auto"),
        "compute_type": whisper_compute_type(cfg, str((cfg or {}).get("device") or "auto")),
        "diarization": diarization_enabled(cfg),
        "gpu": "", "vram_mb": 0, "batch_size": 0, "whisper_device": "", "probed": False,
    }
    try:
        info = json.loads(cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cheap
    if not isinstance(info, dict):
        return cheap
    want = cheap["device"].strip().lower()
    cuda = bool(info.get("gpu")) or info.get("device") == "cuda"
    mps = bool(info.get("has_mps")) or info.get("device") == "mps"
    device = want if want in ("cpu", "mps") else (
        "cuda" if cuda else "mps" if want == "auto" and mps else "cpu"
    )
    wdev = "cuda" if device == "cuda" else "cpu"
    cheap.update(gpu=info.get("gpu", ""), vram_mb=info.get("vram_mb", 0), device=device, whisper_device=wdev,
                 compute_type=whisper_compute_type(cfg, wdev), batch_size=whisper_batch_size(cfg, wdev), probed=True)
    return cheap
