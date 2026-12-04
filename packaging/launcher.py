"""打包成 exe 时的启动入口。

- 不带参数：打开**原生程序窗口**（网页内嵌在 WebView2 里，不弹浏览器、不显示地址栏）
- 带参数：原样交给命令行（doctor / migrate / download-model / gui --server …）
- `--voicenote-internal=job_runner|hardware_probe`：转写与硬件探测的子进程入口（见 voicenote/frozen.py）

命令行子命令需要看输出，所以用 `VoiceNote.exe doctor` 时从终端运行；
双击 exe 走窗口模式，不需要控制台。
"""
import multiprocessing
import sys


def _ensure_streams():
    """windowed 版 exe（没有控制台）里 sys.stdout/stderr 可能是 None。
    程序里到处有 print / traceback.print_exc，给它们一个空设备兜底，不让界面进程因为写日志崩掉。"""
    import io

    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True))


def main() -> int:
    from voicenote import frozen

    argv = list(sys.argv[1:])
    if frozen.dispatch_internal(argv):
        return 0                      # dispatch_internal 内部会 SystemExit
    from voicenote.cli import main as cli_main

    return cli_main(argv or ["gui"])


if __name__ == "__main__":
    _ensure_streams()
    multiprocessing.freeze_support()   # torch / pyannote 可能用 multiprocessing，冻结后需要它
    sys.exit(main() or 0)
