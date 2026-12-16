"""原生程序窗口（Windows 上用 WebView2，页面内嵌，不弹系统浏览器、不显示地址栏）。

- 服务只绑 127.0.0.1，端口由系统分配（0）：窗口里不出现任何 IP / 端口。
- pywebview 负责创建 Win32 原生窗口并把 WebView2 嵌进去；HTTP 服务在这个进程的后台线程跑。
- 关闭窗口（右上角 ✕ 或界面里的「退出」）时先请网页保存、再让服务收尾，最后销毁窗口。
- 命令行模式 `gui --server` 仍保留原来的「只跑服务」行为，方便测试和排查。
"""
import socket
import sys
import threading
import time
from pathlib import Path

from . import config as C

# 点了 ✕ 之后，等页面弹确认框的时间。超过这个时间还没人消费这个请求，就认为页面/桥接没起来，
# 放行关闭：否则页面脚本出错时窗口会永远关不掉。取得比页面轮询间隔（250ms）宽松得多，
# 用户连点两下 ✕（间隔远小于 2 秒）不会被误判成「页面没响应」而绕过确认框。
CLOSE_ASK_TIMEOUT = 2.0

# 窗口在这段时间内还没收到 pywebview 的 loaded 事件，就认为 WebView2 这条链路卡住了。
# 实测 WebView2 偶尔会在导航完成时卡住 ExecuteScriptAsync（注入 window.pywebview 的那一步）：
# 窗口留下一片空白并且不再响应。正常启动 loaded 在 1~2 秒内就触发，这里给足余量。
WINDOW_LOAD_TIMEOUT = 15.0

# 自动重启只做一次：重启出来的进程带着这个环境变量，再卡住就只记日志，避免无限重启。
WINDOW_RETRY_ENV = "VOICENOTE_WINDOW_RETRY"


class WindowServer:
    """在后台线程跑 VoiceNoteServer，并且让窗口关闭时能干净地停掉它"""

    def __init__(self, cfg):
        from .gui import make_server

        self.server = make_server(0)                     # 0 = 让系统挑一个空闲端口，不固定、不显示
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self.thread = threading.Thread(target=self.server.serve_forever, name="voicenote-http", daemon=True)
        self._closed = False

    def start(self):
        self.thread.start()
        return self.url

    def stop(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.server.shutdown()
        except Exception:
            pass
        try:
            self.server.server_close()
        except Exception:
            pass


def _wait_ready(url: str, seconds=10) -> None:
    """等本地服务起来再让 WebView 导航，避免首次加载撞上 Connection refused"""
    import time
    import urllib.request

    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.05)
    raise RuntimeError("界面服务没能启动")


def _icon_path():
    """窗口图标（打包后放在 _MEIPASS/packaging）。pywebview 6 的图标是 start(icon=...) 参数，
    不是 create_window 的——传错会直接 TypeError 让窗口进程崩掉。"""
    from . import frozen

    if frozen.is_frozen():
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    else:
        base = Path(__file__).resolve().parents[1]
    p = base / "packaging" / "voicenote.ico"
    return str(p) if p.is_file() else None


def _log_window_error(exc):
    """windowed 程序没有控制台：把窗口启动异常写进数据目录，免得只看到一行「Unhandled exception」。"""
    import datetime
    import traceback

    try:
        from . import config as cfg_mod

        p = Path(cfg_mod.CONFIG_PATH).parent / "window-error.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.datetime.now().isoformat()} =====\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:
        pass


def _log_window_hang(url: str, timeout: float, note: str = "") -> None:
    """窗口加载不出来时留证据：windowed 程序没有控制台，只看到一个空白窗口没法排查。"""
    import datetime

    try:
        p = Path(C.CONFIG_PATH).parent / "window-hang.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.datetime.now().isoformat()} =====\n")
            f.write(f"窗口在 {timeout:.0f}s 内没有完成页面加载（pywebview 的 loaded 事件未触发）。\n")
            f.write(f"本地界面地址：{url}\n")
            if note:
                f.write(f"{note}\n")
    except Exception:
        pass


def _spawn_detached(args: list, retry: bool = False) -> bool:
    """用独立进程拉起一个新入口（成功返回 True）。调用方随后用 os._exit 结束当前进程。

    卡住的是 WebView2 的 UI 线程，当前进程已经不可信，所以不在本进程里重试。"""
    import os
    import subprocess

    from . import frozen

    if frozen.is_frozen():
        cmd = [sys.executable] + args
    else:
        cmd = [sys.executable, "-m", "voicenote"] + args

    env = dict(os.environ)
    if retry:
        env[WINDOW_RETRY_ENV] = "1"
    else:
        env.pop(WINDOW_RETRY_ENV, None)
    try:
        subprocess.Popen(
            cmd,
            env=env,
            close_fds=True,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        )
        return True
    except Exception as e:
        _log_window_error(e)
        return False


def _relaunch_window() -> bool:
    """重新拉起一个窗口进程（自动重启只做一次）"""
    args = list(sys.argv[1:]) or ["gui"]
    return _spawn_detached(args, retry=True)


def _fallback_browser_mode() -> bool:
    """窗口进程连续两次都卡在 WebView2：改用浏览器界面，至少别把空白窗口留给用户。

    用一个新的空闲端口起纯服务进程；原窗口进程退出后它会继续提供完整功能。"""
    return _spawn_detached(["gui", "--server", "--port", str(free_port())])


def _start_load_watchdog(window, url: str, timeout: float = WINDOW_LOAD_TIMEOUT) -> threading.Thread:
    """盯着页面加载：loaded 事件超时未触发就重启一次进程；重启后仍卡住就退回浏览器界面。

    页面正常时这个线程在 loaded 触发后立刻退出，不影响默认的原生窗口行为。
    """
    def watch():
        try:
            if window.events.loaded.wait(timeout):
                return                      # 页面起来了，什么都不做
        except Exception:
            return

        import os

        if os.environ.get(WINDOW_RETRY_ENV):
            _log_window_hang(url, timeout, "自动重启后仍未完成加载，改用系统浏览器打开界面。")
            if _fallback_browser_mode():
                os._exit(0)
                return
            return
        _log_window_hang(url, timeout, "准备自动重启一次窗口进程。")
        if _relaunch_window():
            os._exit(0)                     # 当前进程的 WebView2 已经卡死，直接结束
            return
        _log_window_hang(url, timeout, "自动重启失败，改用系统浏览器打开界面。")
        if _fallback_browser_mode():
            os._exit(0)

    t = threading.Thread(target=watch, name="voicenote-load-watchdog", daemon=True)
    t.start()
    return t


def run_window(cfg) -> int:
    """打开原生窗口；返回进程退出码"""
    import webview

    from .console import setup_stdio
    setup_stdio()
    srv = WindowServer(cfg)
    url = srv.start()
    _wait_ready(url)

    api = WindowApi(srv)
    window = webview.create_window(
        "VoiceNote",
        url=url,
        width=1280,
        height=820,
        min_size=(960, 620),
        background_color="#F5F5F7",
        text_select=True,
        confirm_close=False,
        js_api=api,
    )
    api.window = window

    def on_closing():
        """用户点窗口右上角 ✕。

        closing 事件是同步的：handler 返回 False → pywebview 把 args.Cancel 置 True，窗口留着。
        这里**只取消关闭并置一个标志**，不在这里调 evaluate_js（WinForms 的 closing 回调里
        调 WebView2 有 COM 线程限制，实测会抛异常、导致确认框弹不出来）。
        页面通过 js_api 轮询 consume_close_request() 拿到标志后，自己弹应用内确认框。"""
        if api.confirmed:
            return True
        return api.request_close()   # True = 页面没响应，放行；False = 取消这次关闭，等确认框

    window.events.closing += on_closing
    _start_load_watchdog(window, url)
    try:
        webview.start(
            debug=False,
            private_mode=False,
            gui="edgechromium",
            icon=_icon_path(),
            # pywebview 默认使用通用的 %APPDATA%\\pywebview；别的 WebView2 应用正在使用它时，
            # WebView2 可能以 0x8007139F 拒绝初始化。给 VoiceNote 使用独立配置目录。
            storage_path=str(C.CONFIG_PATH.parent / "webview2"),
        )
    except Exception as e:
        _log_window_error(e)
        raise
    finally:
        srv.stop()
    return 0


class WindowApi:
    """页面通过 window.pywebview.api 调用：退出时不用 form submit、也不弹带地址的窗口"""

    def __init__(self, server: WindowServer):
        self.server = server
        self.window = None
        self.confirmed = False       # 用户已在应用内确认「退出」
        self._close_requested = False   # 用户点了窗口 ✕，等页面弹确认框
        self._close_asked_at = 0.0      # 上次请求弹框的时间（用于页面没响应时的兜底）
        self.ui_events = []             # 页面回传的 UI 状态（排查窗口关闭流程用）

    def report_ui_state(self, state):
        """页面把退出确认流程的关键节点回传（js_api 调用，线程安全）。"""
        self.ui_events.append(str(state))
        return True

    def request_close(self) -> bool:
        """用户点了 ✕。返回 True 表示这次直接放行关闭（页面没响应时的兜底）。

        页面正常时：置标志 + 返回 False，让 closing 取消这次关闭，页面轮询到后弹确认框。
        页面/桥接挂了时：请求一直没人消费，用户再点一次 ✕（或 2 秒后再点）就放行，
        避免「确认框弹不出来、窗口永远关不掉」。"""
        now = time.monotonic()
        if self._close_requested and self._close_asked_at and now - self._close_asked_at > CLOSE_ASK_TIMEOUT:
            return True                      # 上次请求没人接：页面多半没起来，直接关
        self._close_requested = True
        self._close_asked_at = now
        return False

    def consume_close_request(self):
        """页面轮询：拿到 True 就弹一次退出确认框（取走即清零）。已经确认退出时不再弹第二次。"""
        if self.confirmed:
            return False
        if self._close_requested:
            self._close_requested = False
            return True
        return False

    def confirm_quit(self):
        """确认框点了「退出」：标记放行，随后 quit() 触发的 closing 不再拦截。"""
        self.confirmed = True
        return True

    def quit(self):
        """确认退出后调用：服务收尾，再销毁窗口。destroy() 会再次触发 closing，
        此时 confirmed 已是 True，on_closing 直接放行。"""
        self.confirmed = True
        self.server.stop()
        try:
            if self.window:
                self.window.destroy()
        except Exception:
            pass
        return True


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
