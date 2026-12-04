"""保护配置和包含配置的备份。Windows 使用账户 SID，POSIX 使用文件权限。"""
import base64
import csv
import io
import os
import subprocess
from functools import lru_cache
from pathlib import Path

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
WINDOWS_SERVICE_SIDS = ("S-1-5-18", "S-1-5-32-544")  # SYSTEM 和 Administrators


@lru_cache(maxsize=1)
def _windows_user_sid():
    result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                            capture_output=True, check=True, timeout=20,
                            creationflags=_CREATE_NO_WINDOW)
    # SID 使用 ASCII。账户名与工具的本地化输出无关。
    return next(csv.reader(io.StringIO(result.stdout.decode("ascii", "replace"))))[1]


def _run_acl_script(path: Path, script: str, **values) -> bytes:
    command = base64.b64encode(("$ErrorActionPreference = 'Stop'\n" + script).encode("utf-16-le")).decode("ascii")
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
                          env={**os.environ, "VOICENOTE_ACL_PATH": str(path), **values}, capture_output=True,
                          check=True, timeout=20, creationflags=_CREATE_NO_WINDOW).stdout


def _restrict_windows(path: Path, directory: bool) -> None:
    import ctypes as ct
    from ctypes import wintypes as w

    advapi = ct.WinDLL("advapi32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (w.LPCWSTR, w.DWORD, ct.POINTER(w.LPVOID), w.LPVOID)
    read_dacl = advapi.GetSecurityDescriptorDacl
    read_dacl.argtypes = (w.LPVOID, ct.POINTER(w.BOOL), ct.POINTER(w.LPVOID), ct.POINTER(w.BOOL))
    set_acl = advapi.SetNamedSecurityInfoW
    set_acl.argtypes = (w.LPWSTR, w.DWORD, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID)
    set_acl.restype = w.DWORD
    local_free = ct.WinDLL("kernel32").LocalFree
    local_free.argtypes = (w.LPVOID,)
    local_free.restype = w.LPVOID

    inherit = "OICI" if directory else ""
    sddl = "D:P" + "".join(f"(A;{inherit};FA;;;{sid})" for sid in (_windows_user_sid(), *WINDOWS_SERVICE_SIDS))
    descriptor, dacl = w.LPVOID(), w.LPVOID()
    if not convert(sddl, 1, ct.byref(descriptor), None):
        raise ct.WinError(ct.get_last_error())
    try:
        present, defaulted = w.BOOL(), w.BOOL()
        if not read_dacl(descriptor, ct.byref(present), ct.byref(dacl), ct.byref(defaulted)):
            raise ct.WinError(ct.get_last_error())
        # 修改文件 DACL 和继承标志，不写所有者或审计规则。
        SE_FILE_OBJECT, PROTECTED_DACL = 1, 0x80000004
        error = set_acl(str(path.resolve()), SE_FILE_OBJECT, PROTECTED_DACL, None, None, dacl, None)
        if error:
            raise ct.WinError(error)
    finally:
        local_free(descriptor)


def restrict(path, directory: bool = False) -> bool:
    """移除 Windows 继承的访问规则，并保留当前用户、SYSTEM 和管理员。"""
    path = Path(path)
    try:
        if os.name == "nt":
            _restrict_windows(path, directory)
        else:
            os.chmod(path, 0o700 if directory else 0o600)
        return True
    except (OSError, subprocess.SubprocessError, StopIteration, IndexError):
        return False


def _windows_allowed_sids(path: Path) -> set[str]:
    result = _run_acl_script(path, r"""
$acl = Get-Acl -LiteralPath $env:VOICENOTE_ACL_PATH
if (-not $acl.AreAccessRulesCanonical) { exit 1 }
foreach ($rule in $acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])) {
    if ($rule.AccessControlType -eq 'Allow') { $rule.IdentityReference.Value }
}
""")
    return set(result.decode("ascii").split())


def is_private(path) -> bool:
    path = Path(path)
    if not path.exists():
        return False
    if os.name != "nt":
        return (path.stat().st_mode & 0o077) == 0
    try:
        sid = _windows_user_sid()
        allowed = _windows_allowed_sids(path)
        return sid in allowed and allowed <= {sid, *WINDOWS_SERVICE_SIDS}
    except (OSError, subprocess.SubprocessError, StopIteration, IndexError, UnicodeDecodeError):
        return False
