"""下载本地转写用的模型（faster-whisper / CTranslate2 权重）。

为什么要自己做：Hugging Face 在国内单连接常常只有 0.1–0.2 MB/s，一个 large-v3-turbo 要下两个多小时，
还动不动断在半路。这里用**多连接分段下载 + 断点续传**，同样的网络能快 5–10 倍；下完把本地目录写进
配置（`whisper_model`），faster-whisper 直接读本地目录，之后启动不再联网。

用法：
    voicenote download-model                     # 默认 large-v3-turbo
    voicenote download-model medium --set        # 下完顺便把配置改成它
    voicenote download-model --endpoint https://hf-mirror.com
"""
import json
import os
import threading
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_ENDPOINT = os.environ.get("VOICENOTE_HF_ENDPOINT") or "https://huggingface.co"
USER_AGENT = "VoiceNote/0.3 (+local download)"
CHUNK = 4 << 20          # 每段 4 MB
WORKERS = 16             # 同时开几个连接
TIMEOUT = 60

# faster-whisper 的模型名 → Hugging Face 上的 CT2 仓库（和 faster_whisper.utils._MODELS 一致）
REPOS = {
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v2": "Systran/faster-whisper-large-v2",
    "large": "Systran/faster-whisper-large-v2",
    "medium": "Systran/faster-whisper-medium",
    "small": "Systran/faster-whisper-small",
    "base": "Systran/faster-whisper-base",
    "tiny": "Systran/faster-whisper-tiny",
}
# 转写真正需要的文件（仓库里还有 README 之类）
NEEDED = (".bin", ".json", ".txt")


def resolve_repo(name: str) -> str:
    """模型名 → 仓库。已经是 owner/repo 形式就原样返回"""
    name = str(name or "").strip()
    if "/" in name:
        return name
    return REPOS.get(name, name)


def _get(url: str, headers=None, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    return urllib.request.urlopen(req, timeout=timeout)


def list_files(repo: str, endpoint: str = DEFAULT_ENDPOINT) -> list:
    """仓库里的文件与大小：[(文件名, 字节数)]。只要转写需要的那些"""
    url = f"{endpoint.rstrip('/')}/api/models/{repo}?blobs=true"
    with _get(url) as r:
        info = json.loads(r.read().decode("utf-8"))
    out = []
    for s in info.get("siblings") or []:
        name = s.get("rfilename") or ""
        if not name or not name.endswith(NEEDED) or "/" in name:
            continue
        size = s.get("size")
        if isinstance(s.get("lfs"), dict):
            size = size or s["lfs"].get("size")
        out.append((name, int(size or 0)))
    out.sort()
    return out


def file_url(repo: str, name: str, endpoint: str = DEFAULT_ENDPOINT) -> str:
    return f"{endpoint.rstrip('/')}/{repo}/resolve/main/{urllib.parse.quote(name)}"


def _download_range(url: str, path: Path, start: int, end: int, errors: list):
    """下载 [start, end] 这一段，写进 path 的对应位置（写失败就记下原因，别炸掉别的段）"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            with open(path, "r+b") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    block = r.read(min(1 << 20, left))
                    if not block:
                        raise IOError("连接提前断开")
                    f.write(block)
                    left -= len(block)
    except Exception as e:      # noqa: BLE001  记录后由上层决定要不要重试
        errors.append(f"{start}-{end}: {type(e).__name__}: {e}")


def download_file(url: str, dest: Path, size: int, workers: int = WORKERS, progress=print) -> Path:
    """把 url 下到 dest。已有部分内容就接着下（断点续传）；下完校验大小。"""
    say = progress or (lambda *a, **k: None)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if dest.exists() and size and dest.stat().st_size == size:
        say(f"  已有：{dest.name}")
        return dest
    if not size:
        with _get(url) as r, open(part, "wb") as f:
            while True:
                block = r.read(1 << 20)
                if not block:
                    break
                f.write(block)
        part.replace(dest)
        say(f"  ✔ {dest.name}")
        return dest

    # 按已有的 .part 大小决定从哪继续
    done = part.stat().st_size if part.exists() else 0
    if done > size:
        done = 0
        part.unlink(missing_ok=True)
    with open(part, "ab") as f:      # 先让文件有需要的长度（后面按段随机写）
        f.truncate(size)

    spans = [(s, min(s + CHUNK - 1, size - 1)) for s in range(0, size, CHUNK)]
    todo = [(s, e) for s, e in spans if e >= done]
    if todo and todo[0][0] < done:      # 第一段从断点接着下，不重复下已经有的部分
        todo[0] = (done, todo[0][1])
    if not todo:
        part.replace(dest)
        return dest
    errors, threads = [], []
    lock = threading.Lock()
    counter = {"done": size - (todo[0][0] if todo else size)}

    def worker(spans_left):
        while True:
            with lock:
                if not spans_left or errors:
                    return
                s, e = spans_left.pop(0)
            _download_range(url, part, s, e, errors)
            with lock:
                counter["done"] += e - s + 1

    queue_ = list(todo)
    for _ in range(max(1, min(workers, len(queue_)))):
        t = threading.Thread(target=worker, args=(queue_,), daemon=True)
        threads.append(t)
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise IOError(f"{dest.name} 有 {len(errors)} 段没下成功（可以再运行一次接着下）：{errors[0]}")
    if part.stat().st_size != size:
        raise IOError(f"{dest.name} 大小不对：{part.stat().st_size} != {size}")
    part.replace(dest)
    say(f"  ✔ {dest.name}（{size / 1048576:.0f} MB）")
    return dest


def download_repo(model: str, dest_dir=None, workers: int = WORKERS, endpoint: str = DEFAULT_ENDPOINT,
                  progress=print) -> Path:
    """下载一个模型仓库需要的文件，返回本地目录"""
    repo = resolve_repo(model)
    target = Path(dest_dir).expanduser() if dest_dir else None
    if target is None:
        from . import config as C
        target = C.CONFIG_PATH.parent / "models" / repo.split("/")[-1]
    target.mkdir(parents=True, exist_ok=True)
    progress(f"模型 {repo} → {target}（{workers} 个连接）")
    files = list_files(repo, endpoint)
    if not files:
        raise RuntimeError(f"{repo} 里没有找到模型文件（检查模型名，或在 {endpoint} 上能否访问）")
    total = sum(size for _, size in files)
    progress(f"共 {len(files)} 个文件，{total / 1048576:.0f} MB")
    for name, size in files:
        download_file(file_url(repo, name, endpoint), target / name, size, workers=workers, progress=progress)
    return target


def main(args=None):
    import argparse
    from .console import setup_stdio
    setup_stdio()
    ap = argparse.ArgumentParser(prog="voicenote download-model", description="下载本地转写模型（多连接、断点续传）")
    ap.add_argument("model", nargs="?", default=None, help="large-v3-turbo（默认）/ medium / small / owner/repo")
    ap.add_argument("--dir", help="存到哪个目录（默认 ~/.voicenote/models/<仓库名>）")
    ap.add_argument("--workers", type=int, default=WORKERS, help=f"同时几个连接（默认 {WORKERS}）")
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="镜像地址，例如 https://hf-mirror.com")
    ap.add_argument("--set", action="store_true", help="下完把配置里的 whisper_model 改成这个本地目录")
    a = ap.parse_args(args)
    from .config import load_config, save_config
    cfg = load_config()
    model = a.model or cfg.get("whisper_model") or "large-v3-turbo"
    if Path(str(model)).expanduser().is_dir():
        print(f"{model} 已经是本地目录，不用下载")
        return 0
    target = download_repo(model, a.dir, workers=a.workers, endpoint=a.endpoint)
    print(f"✔ 已下载到 {target}")
    if a.set:
        save_config({"whisper_model": str(target)})
        print("✔ 配置里的 whisper_model 已改成这个目录，之后不再联网下载")
    else:
        print(f"要让程序用它：voicenote download-model {model} --set")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())