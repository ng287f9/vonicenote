"""打包成 exe 时的启动入口。

- 不带参数：打开网页界面（等价于 `voicenote gui`）
- 带参数：原样交给命令行（doctor / migrate / download-model / gui --port …）
- `--voicenote-internal=job_runner|hardware_probe`：转写与硬件探测的子进程入口（见 voicenote/frozen.py）
"""
import multiprocessing
import sys


def main() -> int:
    from voicenote import frozen

    argv = list(sys.argv[1:])
    if frozen.dispatch_internal(argv):
        return 0                      # dispatch_internal 内部会 SystemExit
    from voicenote.cli import main as cli_main

    return cli_main(argv or ["gui"])


if __name__ == "__main__":
    multiprocessing.freeze_support()   # torch / pyannote 可能用 multiprocessing，冻结后需要它
    sys.exit(main() or 0)
