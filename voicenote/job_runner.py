"""转写一条录音的子进程入口：python -m voicenote.job_runner '<选项 JSON>'

为什么要有它：本地转写会把模型加载进进程，实测转一条 8 分钟的录音后进程占 6.2 GB，而且在同一个进程里
清掉模型也收不回（清空所有缓存后仍占 3.6 GB，内存被原生库留在自己的分配器里）。放在子进程里跑，
进程一退出，占的内存就全部还给系统了。

选项 JSON：{path, config?, backend?, language?, num_speakers?, min_speakers?, max_speakers?, title?, recorded?}
输出（每行一条，机器读）：`@@progress <JSON 字符串>`、最后一行 `@@result {"out": 目录}` 或 `@@result {"error": 原因}`。
"""
import json
import sys
import traceback
from pathlib import Path

PROGRESS = "@@progress "
RESULT = "@@result "


def main(argv=None):
    from .console import setup_stdio
    setup_stdio()          # 子进程的输出由父进程按 UTF-8 读（见 jobs._default_run），这里必须一致
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("用法：python -m voicenote.job_runner '<选项 JSON>'", file=sys.stderr)
        return 2
    try:
        opts = json.loads(argv[0])
        path = opts.pop("path")
        config = opts.pop("config", None)
    except (ValueError, KeyError, TypeError) as e:
        print(f"选项不是合法的 JSON：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    from . import config as C
    if config:
        C.CONFIG_PATH = Path(config)
    cfg = C.load_config()
    try:   # 顺便刷新硬件缓存（这个进程本来就要为转写 import torch，不额外花钱）
        from . import hardware
        hardware.save_cache(cfg)
    except Exception:
        traceback.print_exc(file=sys.stderr)
    try:
        from .pipeline import process
        out = process(path, cfg, progress=lambda msg: print(PROGRESS + json.dumps(str(msg), ensure_ascii=False), flush=True),
                      **opts)
    except Exception as e:
        traceback.print_exc()
        print(RESULT + json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False), flush=True)
        return 1
    print(RESULT + json.dumps({"out": str(out)}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
