"""探测脚本里的 AppleScript：我们没法在 Linux 上运行它，只能静态检查。
最容易踩的坑：变量名撞上 AppleScript 的保留字（plain、text、window、name、description……），
编译时整段报错、一条都不会运行（第 3 版就是这样白跑了一次）。所以约定：所有变量和处理函数都用 x 开头。"""
import re
import sys
import unittest
from pathlib import Path

import helpers as h  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import probe_voice_memos as probe  # noqa: E402

READ_ONLY = {"MENU_SCRIPT": probe.MENU_SCRIPT, "TREE_SCRIPT": probe.TREE_SCRIPT, "MENU_STATE_SCRIPT": probe.MENU_STATE_SCRIPT,
             "FOCUS_SCRIPT": probe.FOCUS_SCRIPT, "LIST_SCRIPT": probe.LIST_SCRIPT}
ACTING = {"KEY_DOWN": probe.key_script(125), "KEY_UP": probe.key_script(126), "KEY_ESC": probe.key_script(53),
          "RENAME_OPEN_SCRIPT": probe.RENAME_OPEN_SCRIPT}
SCRIPTS = {**READ_ONLY, **ACTING}
SCRIPTS["HELPERS"] = probe.HELPERS


def code_of(script):
    """去掉注释行：注释里写“key code 125=下”之类的说明不能算作真的按键"""
    return "\n".join(ln for ln in script.splitlines() if ln.strip() and not ln.strip().startswith("--"))


def identifiers(script):
    names = set()
    for raw in script.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("--"):
            continue
        for m in re.finditer(r"\bset\s+(\w+)\s+to\b", ln):
            names.add(m.group(1))
        for m in re.finditer(r"\brepeat with\s+(\w+)\s+in\b", ln):
            names.add(m.group(1))
        m = re.match(r"on\s+(\w+)\((.*)\)", ln)
        if m:
            names.add(m.group(1))
            names.update(x.strip() for x in m.group(2).split(",") if x.strip())
    return names


class AppleScriptStaticTest(unittest.TestCase):
    def test_every_identifier_starts_with_x(self):
        for label, script in SCRIPTS.items():
            bad = sorted(n for n in identifiers(script) if not n.startswith("x"))
            self.assertEqual(bad, [], f"{label} 里这些名字可能撞上 AppleScript 保留字：{bad}")

    def test_known_reserved_words_are_not_used_as_names(self):
        reserved = {"plain", "text", "name", "window", "role", "value", "description", "item", "items", "result", "it", "me",
                    "info", "walk", "depth", "kids", "flag", "sel", "ident", "en", "out", "end"}
        for label, script in SCRIPTS.items():
            self.assertEqual(sorted(identifiers(script) & reserved), [], label)

    def test_blocks_are_balanced(self):
        for label, script in SCRIPTS.items():
            stack = []
            for n, raw in enumerate(script.splitlines(), 1):
                ln = raw.strip()
                if not ln or ln.startswith("--"):
                    continue
                w = ln.split()
                if w[0] == "end":
                    kind = w[1] if len(w) > 1 else "?"
                    top = stack.pop() if stack else None
                    ok = top == kind or (top == "on" and kind not in ("tell", "if", "repeat", "try", "timeout"))
                    self.assertTrue(ok, f"{label} 第 {n} 行 `{ln}` 和 `{top}` 对不上")
                    continue
                if w[0] == "tell" and " to " not in ln:
                    stack.append("tell")
                elif w[0] == "if" and ln.endswith("then"):
                    stack.append("if")
                elif w[0] == "on" and len(w) > 1 and w[1] == "error":
                    pass                                   # try … on error … end try 里的 on error 不是新的处理函数
                elif w[0] in ("repeat", "try", "on"):
                    stack.append(w[0])
                elif ln.startswith("with timeout"):
                    stack.append("timeout")
            self.assertEqual(stack, [], f"{label} 有没闭合的块")

    def test_read_only(self):
        """只读的那几段：不点击、不输入、不改属性"""
        for label, script in READ_ONLY.items():
            for word in ("click", "keystroke", "key code", "perform action", "set value", "set selected", "delete", "quit"):
                self.assertNotRegex(code_of(script), rf"\b{word}\b", f"{label} 里出现了 {word}")


class InteractiveSafetyTest(unittest.TestCase):
    """--interactive 会按键和点一次菜单：它能做的事必须被限制死——不删除、不改名、不输入文字"""

    def test_only_three_keys_are_ever_sent(self):
        for code in (125, 126, 53):
            probe.key_script(code)
        for bad in (36, 51, 117, 0, 124):          # 回车、退格、向前删除、字母 A、右方向键
            with self.assertRaises(AssertionError):
                probe.key_script(bad)
        for label, script in SCRIPTS.items():
            codes = set(re.findall(r"key code (\d+)", code_of(script)))
            self.assertLessEqual(codes, {"125", "126", "53"}, label)
            self.assertNotRegex(code_of(script), r"\bkeystroke\b", label)

    def test_only_click_is_rename_menu_item_and_nothing_mentions_delete(self):
        for label, script in ACTING.items():
            for m in re.finditer(r"\bclick\b[^\n]*", code_of(script)):
                self.assertEqual(m.group(0).strip(), "click xItem", label)
            self.assertNotRegex(script, r"删除|delete|trash|erase|remove", f"{label} 里不能出现删除相关的词")
        click = [l for l, s in ACTING.items() if re.search(r"\bclick\b", code_of(s))]
        self.assertEqual(click, ["RENAME_OPEN_SCRIPT"])
        self.assertIn('menu item "重新命名…" of menu 1 of menu bar item "文件"', probe.RENAME_OPEN_SCRIPT)   # 点的就是它，不是别的菜单项

    def test_every_acting_script_checks_frontmost_first(self):
        for label, script in ACTING.items():
            code = code_of(script)
            self.assertIn("frontmost of xProc is false then return", code, label)
            first_action = min(code.find(w) for w in ("key code", "click") if w in code)
            self.assertLess(code.index("frontmost of xProc is false"), first_action, label)

    def test_helpers_are_x_prefixed_too(self):
        bad = sorted(n for n in identifiers(probe.HELPERS) if not n.startswith("x"))
        self.assertEqual(bad, [])

    def test_interactive_needs_explicit_flag_and_confirmation(self):
        src = (Path(probe.__file__)).read_text(encoding="utf-8")
        self.assertIn('"--interactive" in sys.argv', src)
        self.assertIn("输入 yes 继续", src)


class ProbeOutputTest(unittest.TestCase):
    def test_version_and_split(self):
        self.assertEqual(probe.PROBE_VERSION, 5)
        self.assertTrue(hasattr(probe, "_run_applescript"))
        self.assertFalse(hasattr(probe, "UI_SCRIPT"))   # 已拆成菜单和窗口两段


if __name__ == "__main__":
    unittest.main()
