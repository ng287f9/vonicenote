"""双击 exe 应该是原生程序窗口，不弹系统浏览器、不显示 IP / 端口、弹窗不带地址。

这些是静态断言（读源码 / HTML / CSS），不需要 WebView2 运行时，CI 的标准库环境也能跑。
真正的窗口行为另外在 Windows + WebView2 上做冒烟验证（见 PR 说明）。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "voicenote" / "static"


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class NativeWindowTest(unittest.TestCase):
    def test_window_module_uses_a_random_loopback_port(self):
        text = read("voicenote/window.py")
        self.assertIn("make_server(0)", text)                 # 端口由系统分配，不写死 8778
        self.assertIn("127.0.0.1", text)                      # 只绑本机
        self.assertIn('gui="edgechromium"', text)            # Windows 上走 WebView2
        self.assertNotIn("webbrowser", text)                  # 窗口模块绝不调系统浏览器

    def test_icon_goes_to_start_not_create_window(self):
        """pywebview 6 的 create_window 没有 icon 参数，传进去会 TypeError 让窗口进程崩掉；
        图标要给 webview.start(icon=...)。这是真机踩过的坑。"""
        text = read("voicenote/window.py")
        self.assertIn("webview.start(debug=False, private_mode=False, gui=\"edgechromium\", icon=_icon_path())", text)
        # create_window(...) 调用块里不能出现 icon=
        start = text.index("webview.create_window(")
        end = text.index("api.window = window")
        self.assertNotIn("icon=", text[start:end])
        self.assertIn("_log_window_error", text)              # windowed 无控制台，异常要落盘

    def test_exe_defaults_to_the_native_window(self):
        launcher = read("packaging/launcher.py")
        self.assertIn('argv or ["gui"]', launcher)           # 不带参数 = 窗口模式
        cli = read("voicenote/cli.py")
        self.assertIn("from .window import run_window", cli)
        self.assertIn("--server", cli)                       # 纯服务模式要显式写 --server
        # 默认（无 --server）不应主动开浏览器
        self.assertRegex(cli, r"if not getattr\(a, \"server\", False\):")

    def test_pyinstaller_builds_a_windowed_app(self):
        spec = read("packaging/voicenote.spec")
        self.assertRegex(spec, r"console=False")
        self.assertIn('collect_data_files("webview")', spec)
        self.assertIn('collect_submodules("webview")', spec)
        self.assertIn('"voicenote.window"', spec)
        self.assertIn('voicenote.ico', spec)          # 程序图标
        self.assertTrue((ROOT / "packaging" / "voicenote.ico").is_file())

    def test_ffmpeg_bundle_excludes_unnecessary_files(self):
        """程序只用 ffmpeg / ffprobe；zip 缓存、ffplay、文档不该进包（曾多打 ~220 MB）"""
        spec = read("packaging/voicenote.spec")
        self.assertIn('FFMPEG_KEEP = {"ffmpeg.exe", "ffprobe.exe"}', spec)
        self.assertIn("f.name.lower() in FFMPEG_KEEP", spec)      # 白名单，不是整目录无差别收
        # 白名单里不能有 ffplay / zip / html；注释里提到它们无妨
        keep = spec.split("FFMPEG_KEEP =", 1)[1].split("}", 1)[0]
        for bad in ("ffplay", ".zip", ".html"):
            self.assertNotIn(bad, keep)

    def test_windowed_launcher_guards_absent_stdout(self):
        text = read("packaging/launcher.py")
        self.assertIn("_ensure_streams", text)
        self.assertIn('getattr(sys, name) is None', text)

    def test_cli_serve_still_accepts_server_mode(self):
        """--server 是给测试/排查的纯服务模式；窗口模式不经过它"""
        cli = read("voicenote/cli.py")
        self.assertIn("from .gui import serve", cli)
        self.assertIn("serve(port=a.port", cli)


class NoBrowserArtifactsTest(unittest.TestCase):
    def test_no_native_confirm_alert_or_prompt(self):
        js = read("voicenote/static/app.js")
        # 只允许注释里出现 confirm() 这个字眼；不能有真正调用 window.confirm/alert/prompt
        code = "\n".join(ln for ln in js.splitlines() if not ln.lstrip().startswith("//"))
        for pat in (r"(?<![\w.])confirm\(", r"(?<![\w.])alert\(", r"(?<![\w.])prompt\("):
            # confirmBox( 不是原生 confirm(
            for m in re.finditer(pat, code):
                self.assertIn("confirmBox(", code[m.start():m.start() + 20],
                              f"仍有原生对话框调用：{code[m.start()-20:m.start()+30]}")
        self.assertIn("function confirmBox(", js)
        self.assertIn("dlg-confirm", read("voicenote/static/index.html"))

    def test_no_ip_or_port_in_ui_copy(self):
        html = read("voicenote/static/index.html")
        js = read("voicenote/static/app.js")
        # 界面里不能出现让用户看见的地址/端口（favicon 的 SVG 命名空间是 data URI，不算）
        for text in (html, js):
            for bad in ("127.0.0.1", "localhost", ":8778", "http://127"):
                self.assertNotIn(bad, text, f"界面文案里出现了地址：{bad}")
        self.assertNotIn("标签页", html)
        self.assertNotIn("浏览器不允许", js)

    def test_window_close_asks_in_app_then_quits(self):
        py = read("voicenote/window.py")
        js = read("voicenote/static/app.js")
        # ✕ 触发 closing：未确认时取消关闭 + 置标志；页面轮询到标志后弹应用内确认框；确认后放行
        self.assertIn("def on_closing", py)
        self.assertIn("api.request_close()", py)           # closing 只置标志，不在回调里 evaluate_js
        self.assertIn("return False", py)                  # 未确认 → 取消关闭
        self.assertIn("if api.confirmed", py)              # 已确认 → 放行
        self.assertIn("def consume_close_request", py)
        self.assertIn("def confirm_quit", py)
        self.assertIn("consume_close_request()", js)      # 页面轮询
        self.assertIn("function pollCloseRequest", js)
        self.assertIn("pywebview.api.confirm_quit()", js)
        self.assertIn("confirmBox(\"确定退出 VoiceNote 吗？\"", js)
        self.assertIn("if (!yes)", js)                     # 点「取消」不退出
        self.assertIn("confirm_cancel", js)               # 取消会回传状态
        self.assertNotIn("__voicenoteAskClose", js)        # 不再从 closing 直接 evaluate_js
        self.assertNotIn("__voicenoteClose", js)

    def test_quit_button_hidden_in_native_window(self):
        js = read("voicenote/static/app.js")
        self.assertIn("function applyWindowUI", js)
        self.assertIn("btn.hidden = embedded", js)
        self.assertIn("pywebviewready", js)                # api 注入时机不定，ready 后再确认一次

    def test_confirm_dialog_is_a_real_dialog_with_buttons(self):
        html = read("voicenote/static/index.html")
        self.assertIn('<dialog id="dlg-confirm">', html)
        self.assertIn('id="confirm-text"', html)
        self.assertIn('id="confirm-ok"', html)
        self.assertIn('id="confirm-cancel"', html)


if __name__ == "__main__":
    unittest.main()
