"""把含密钥的文件限制成本机当前用户才能读。

配置文件里存着 API key。POSIX 上 `chmod 600` 就够了；Windows 的 `os.chmod` 只能改“只读”那一位，
600 写进去没有意义（结果仍是 666，同机其他账户可读），所以要走 `icacls`：去掉继承，只授权当前用户。
"""
import os
import subprocess
from pathlib import Path

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _icacls(path: Path, directory: bool) -> bool:
    user = os.environ.get("USERNAME") or ""
    if not user:
        return False
    grant = f"{user}:(OI)(CI)F" if directory else f"{user}:F"
    try:
        r = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", grant],
                           capture_output=True, text=True, timeout=20, creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def restrict(path, directory: bool = False) -> bool:
    """尽力把权限收紧。失败只返回 False，不抛异常：权限收不紧不该让程序用不了。"""
    path = Path(path)
    try:
        if os.name != "nt":
            os.chmod(path, 0o700 if directory else 0o600)
            return True
    except OSError:
        return False
    return _icacls(path, directory)


def is_private(path) -> bool:
    """文件是否只有当前用户能读写（测试和 doctor 用）。POSIX 看权限位，Windows 看 ACL 里有没有“所有人”。"""
    path = Path(path)
    if not path.exists():
        return False
    if os.name != "nt":
        return (path.stat().st_mode & 0o077) == 0
    try:
        r = subprocess.run(["icacls", str(path)], capture_output=True, text=True, timeout=20,
                           creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0:
        return False
    low = r.stdout.lower()
    broad = ("everyone", "authenticated users", "builtin\\users", "nt authority\\authenticated users")
    if any(b in low for b in broad):
        return False
    user = (os.environ.get("USERNAME") or "").lower()
    return bool(user) and user in low
