"""下载本地转写用的模型（faster-whisper / CTranslate2 权重）。

为什么要自己做：Hugging Face 在国内单连接常常只有 0.1–0.2 MB/s，一个 large-v3-turbo 要下两个多小时，
还动不动断在半路。这里用**多连接分段下载 + 断点续传**，同样的网络能快 5–10 倍；下完把本地目录写进
配置（`whisper_model`），faster-whisper 直接读本地目录，之后启动不再联网。

用法：
    voicenote download-model                     # 默认 large-v3-turbo
    voicenote download-model medium --set        # 下完顺便把配置改成它
    voicenote download-model --endpoint https://hf-mirror.com

断点续传怎么保证不出错：下载时文件先撑到完整大小（好按段随机写），所以**不能**用文件大小判断下到哪了——
中断后文件“看起来”已经是完整的，其实大部分是零。真正的进度记在旁边的 `<文件>.part.json` 里：
每一段写完才登记，下次只补没登记的段；没有进度文件的 `.part` 一律不信，重新下。
全部下完后，如果仓库给出了 SHA-256（LFS 大文件都有），再校验一遍，对不上就删掉重来。
"""
import hashlib
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_ENDPOINT = os.environ.get("VOICENOTE_HF_ENDPOINT") or "https://huggingface.co"
USER_AGENT = "VoiceNote/0.3 (+local download)"
CHUNK = 4 << 20          # 每段 4 MB
WORKERS = 16             # 同时开几个连接
TIMEOUT = 60
RANGE_TRIES = 3          # 每一段最多试几次（网络抖一下不该让 1.5 GB 的下载整个失败）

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
    """仓库里转写需要的文件：[(文件名, 字节数, sha256)]。sha256 只有 LFS 大文件有，没有就是空串"""
    url = f"{endpoint.rstrip('/')}/api/models/{repo}?blobs=true"
    with _get(url) as r:
        info = json.loads(r.read().decode("utf-8"))
    out = []
    for s in info.get("siblings") or []:
        name = s.get("rfilename") or ""
        if not name or not name.endswith(NEEDED) or "/" in name:
            continue
        size, sha = s.get("size"), ""
        if isinstance(s.get("lfs"), dict):
            size = size or s["lfs"].get("size")
            sha = str(s["lfs"].get("sha256") or "")
        out.append((name, int(size or 0), sha))
    out.sort()
    return out


def file_url(repo: str, name: str, endpoint: str = DEFAULT_ENDPOINT) -> str:
    return f"{endpoint.rstrip('/')}/{repo}/resolve/main/{urllib.parse.quote(name)}"


# ---------------------------------------------------------------- 进度记录
def _progress_path(part: Path) -> Path:
    return part.with_name(part.name + ".json")


def _load_progress(part: Path, identity: dict) -> set:
    """进度属于同一个来源和版本才可复用。"""
    try:
        data = json.loads(_progress_path(part).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict) or data.get("identity") != identity or not isinstance(data.get("done"), list):
        return set()
    total = (identity["size"] + CHUNK - 1) // CHUNK
    return {i for i in data["done"] if type(i) is int and 0 <= i < total}


def _save_progress(part: Path, identity: dict, done: set) -> None:
    from .transcript import write_atomic
    write_atomic(_progress_path(part), json.dumps({"identity": identity, "done": sorted(done)}))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(8 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------- 下载
def _download_range(url: str, path: Path, start: int, end: int, size: int, errors: list):
    """下载 [start, end] 这一段，写进 path 的对应位置。失败（重试 RANGE_TRIES 次后）记进 errors，不炸掉别的段"""
    last = None
    for _ in range(RANGE_TRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                if r.status == 206:
                    if r.headers.get("Content-Range") != f"bytes {start}-{end}/{size}":
                        raise IOError("服务器返回的 Content-Range 与请求不符")
                elif r.status != 200 or start != 0 or end != size - 1:
                    raise IOError(f"服务器不支持分段下载（HTTP {r.status}）")
                if r.headers.get("Content-Length") not in (None, str(end - start + 1)):
                    raise IOError("服务器返回的文件长度与请求不符")
                with open(path, "r+b") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        block = r.read(min(1 << 20, left))
                        if not block:
                            raise IOError("连接提前断开")
                        f.write(block)
                        left -= len(block)
                    f.flush()
            return
        except (OSError, ValueError) as e:
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            last = e
    errors.append(f"{start}-{end}: {type(last).__name__}: {last}")


def download_file(url: str, dest: Path, size: int, workers: int = WORKERS, progress=print, sha256: str = "") -> Path:
    """把 url 下到 dest。可断点续传；下完校验大小（和 sha256，如果给了）。"""
    say = progress or (lambda *a, **k: None)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if dest.is_file() and size and dest.stat().st_size == size:
        if not sha256 or _sha256(dest) == sha256:
            say(f"  已有：{dest.name}")
            return dest
        say(f"  已有的 {dest.name} 校验失败，重新下载")
    if not size:                    # 不知道大小（小文件）：整个读下来，不分段
        with _get(url) as r, open(part, "wb") as f:
            while True:
                block = r.read(1 << 20)
                if not block:
                    break
                f.write(block)
        part.replace(dest)
        say(f"  ✔ {dest.name}")
        return dest

    identity = {"size": size, "chunk": CHUNK, "source": sha256 or hashlib.sha256(url.encode()).hexdigest()}
    done = _load_progress(part, identity)
    if not part.exists() or part.stat().st_size != size:
        done = set()                # 进度文件在、但 .part 不对：进度作废
        with open(part, "wb") as f:  # 先撑到完整大小，后面按段随机写
            f.truncate(size)
    if not done:
        _save_progress(part, identity, done)

    spans = [(i, i * CHUNK, min((i + 1) * CHUNK - 1, size - 1)) for i in range((size + CHUNK - 1) // CHUNK)]
    todo = [s for s in spans if s[0] not in done]
    if done and todo:
        say(f"  接着下：{dest.name}（已有 {len(done)}/{len(spans)} 段）")
    errors = []
    lock = threading.Lock()

    def worker():
        while True:
            with lock:
                if not todo or errors:
                    return
                idx, s, e = todo.pop(0)
            _download_range(url, part, s, e, size, errors)
            with lock:
                if not errors:
                    try:
                        _save_progress(part, identity, done | {idx})
                    except OSError as exc:
                        errors.append(f"无法保存下载进度：{exc}")
                    else:
                        done.add(idx)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, min(workers, len(todo) or 1)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise IOError(f"{dest.name} 有段没下成功（再运行一次会接着下，已完成的段不会重下）：{errors[0]}")
    if len(done) != len(spans):
        raise IOError(f"{dest.name} 还有 {len(spans) - len(done)} 段没下完")
    if part.stat().st_size != size:
        raise IOError(f"{dest.name} 大小不对：{part.stat().st_size} != {size}")
    if sha256:
        say(f"  校验 {dest.name} …")
        got = _sha256(part)
        if got != sha256:
            part.unlink(missing_ok=True)            # 内容不对：丢掉，下次从头来，不留一个坏文件
            _progress_path(part).unlink(missing_ok=True)
            raise IOError(f"{dest.name} 校验失败（SHA-256 {got[:12]}… ≠ {sha256[:12]}…），已删除，请重新下载")
    part.replace(dest)
    _progress_path(part).unlink(missing_ok=True)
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
    total = sum(size for _, size, _ in files)
    progress(f"共 {len(files)} 个文件，{total / 1048576:.0f} MB")
    for name, size, sha in files:
        download_file(file_url(repo, name, endpoint), target / name, size, workers=workers, progress=progress,
                      sha256=sha)
    return target


def add_arguments(ap):
    ap.add_argument("model", nargs="?", default=None, help="large-v3-turbo（默认）/ medium / small / owner/repo")
    ap.add_argument("--dir", help="存到哪个目录（默认 ~/.voicenote/models/<仓库名>）")
    ap.add_argument("--workers", type=int, default=WORKERS, help=f"同时几个连接（默认 {WORKERS}）")
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="镜像地址，例如 https://hf-mirror.com")
    ap.add_argument("--set", action="store_true", help="下完把配置里的 whisper_model 改成这个本地目录")


def run(cfg, a):
    from .config import save_config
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


def main(args=None):
    import argparse
    from .config import load_config
    from .console import setup_stdio

    setup_stdio()
    ap = argparse.ArgumentParser(prog="voicenote download-model", description="下载本地转写模型（多连接、断点续传）")
    add_arguments(ap)
    return run(load_config(), ap.parse_args(args))


if __name__ == "__main__":
    raise SystemExit(main())
