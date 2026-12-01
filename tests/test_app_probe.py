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

SCRIPTS = {"MENU_SCRIPT": probe.MENU_SCRIPT, "TREE_SCRIPT": probe.TREE_SCRIPT}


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
                elif w[0] in ("repeat", "try", "on"):
                    stack.append(w[0])
                elif ln.startswith("with timeout"):
                    stack.append("timeout")
            self.assertEqual(stack, [], f"{label} 有没闭合的块")

    def test_read_only(self):
        """探测脚本只读：不点击、不输入、不改属性"""
        for label, script in SCRIPTS.items():
            for word in ("click", "keystroke", "key code", "perform action", "set value", "set selected", "delete", "quit"):
                self.assertNotRegex(script, rf"\b{word}\b", f"{label} 里出现了 {word}")


class ProbeOutputTest(unittest.TestCase):
    def test_version_and_split(self):
        self.assertEqual(probe.PROBE_VERSION, 4)
        self.assertTrue(hasattr(probe, "_run_applescript"))
        self.assertFalse(hasattr(probe, "UI_SCRIPT"))   # 已拆成菜单和窗口两段


if __name__ == "__main__":
    unittest.main()
