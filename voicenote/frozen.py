"""打包成 exe 之后（PyInstaller 冻结），子进程不能再靠 `python -m voicenote.job_runner` 启动：
那时 `sys.executable` 是 exe 自己，没有 `-m` 这回事。这里统一成一条规则——
未冻结时用 `-m 模块`，冻结时用 `exe --voicenote-internal=模块`，由启动器再分发回同一个模块。
"""
import sys

INTERNAL_FLAG = "--voicenote-internal="


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def module_argv(module: str, *args) -> list:
    """启动 `voicenote.<module>` 子进程用的命令行（module 不带 voicenote. 前缀）"""
    if is_frozen():
        return [sys.executable, INTERNAL_FLAG + module, *args]
    return [sys.executable, "-m", f"voicenote.{module}", *args]


def dispatch_internal(argv) -> bool:
    """启动器用：如果命令行是内部模块调用，就跑它并返回 True"""
    if not argv or not str(argv[0]).startswith(INTERNAL_FLAG):
        return False
    import importlib

    module = str(argv[0])[len(INTERNAL_FLAG):]
    if module not in {"job_runner", "hardware_probe"}:
        raise SystemExit(f"未知的内部入口：{module}")
    target = importlib.import_module(f"voicenote.{module}")
    raise SystemExit(target.main(list(argv[1:])))
