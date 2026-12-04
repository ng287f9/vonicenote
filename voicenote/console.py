"""控制台/子进程的文字编码：一律 UTF-8。

Windows 的控制台默认是 GBK（cp936），程序和子进程遇到「✔」「⚠️」「✅」这些符号就抛
UnicodeEncodeError；转写又是在子进程里跑的（见 jobs.py），父进程按系统编码去解码子进程的
输出，中文进度会变成乱码。所以三处一起钉死：
  1. 自己启动时把标准流换成 UTF-8（errors="replace"：实在写不出的字符不至于弄崩整个转写）；
  2. 启动子进程时设 PYTHONUTF8=1 / PYTHONIOENCODING=utf-8；
  3. 读子进程输出时显式用 UTF-8 解码。
"""
import os
import sys

CHILD_ENV = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def setup_stdio() -> None:
    """把 stdout / stderr 换成 UTF-8。已经是对的就不动；不支持 reconfigure 的老环境忽略。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "").replace("_", "")
            if encoding == "utf8":
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    # 子进程继承：命令行与网页界面都会用到
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    # Windows 上没法给 HF 缓存建符号链接：huggingface_hub 每次都警告一遍，纯噪声
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def child_env(base=None) -> dict:
    """给 subprocess 用的环境变量：在继承的基础上强制 UTF-8"""
    env = dict(base if base is not None else os.environ)
    env.update(CHILD_ENV)
    return env
