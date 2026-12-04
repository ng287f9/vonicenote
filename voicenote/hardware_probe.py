"""`python -m voicenote.hardware_probe`：探测本机硬件、写进缓存，最后一行打印 JSON。

为什么单独一个进程：探测要用 torch，而 import torch 会建 CUDA 上下文（几百 MB 显存 + 内存）。
网页界面是常驻进程，不该为了显示显卡名字一直占着这些资源；子进程跑完就全还回去了。
"""
import json
import sys


def main(argv=None):
    from .console import setup_stdio
    setup_stdio()
    from . import config as C
    from . import hardware
    cfg = C.load_config()
    info = hardware.save_cache(cfg)
    print(json.dumps(info, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
