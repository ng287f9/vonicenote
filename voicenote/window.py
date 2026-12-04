"""原生程序窗口（Windows 上用 WebView2，页面内嵌，不弹系统浏览器、不显示地址栏）。

- 服务只绑 127.0.0.1，端口由系统分配（0）：窗口里不出现任何 IP / 端口。
- pywebview 负责创建 Win32 原生窗口并把 WebView2 嵌进去；HTTP 服务在这个进程的后台线程跑。
- 关闭窗口（右上角 ✕ 或界面里的「退出」）时先请网页保存、再让服务收尾，最后销毁窗口。
- 命令行模式 `gui --server` 仍保留原来的「只跑服务」行为，方便测试和排查。
"""
import socket
import sys
import threading
from pathlib import Path

from . import config as C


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
        # 用户点窗口右上角 ✕：先让页面保存 / 走 /api/quit，再关服务和 WebView
        try:
            window.evaluate_js("window.__voicenoteClose && window.__voicenoteClose()")
        except Exception:
            pass
        return True

    window.events.closing += on_closing
    try:
        webview.start(debug=False, private_mode=False, gui="edgechromium", icon=_icon_path())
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

    def quit(self):
        """界面里的「退出 VoiceNote」调用：服务收尾后关掉原生窗口"""
        try:
            self.server.server.shutdown()
        except Exception:
            pass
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
