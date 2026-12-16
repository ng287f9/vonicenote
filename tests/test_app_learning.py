"""学习记录：把 AI 的改动改回去不能学成错写法（审查记录 H3）、否决记录、日志滚动与尾部读取（M6）、并发写（L5）"""
import json
import os
import threading
import unittest
from pathlib import Path

import helpers as h
from voicenote import learning, proofread, store


def glossary(cfg):
    return learning._load(cfg)


class AIRevertTest(h.AppTestCase):
    """H3 复现：转写“嗯 我们用DC电源”，AI 核对把 DC 改成 DSG，你发现不对又改回 DC"""

    def setUp(self):
        super().setUp()
        self.make("t", ["嗯 我们用DC电源", "别的句子"])
        store.get(self.cfg, "t")
        u = self.load("t")["utterances"][0]
        u["text"] = "嗯 我们用DSG电源"
        u["asr"] = "嗯 我们用DC电源"
        u["llm_fixed"] = {"reason": "术语", "before": "嗯 我们用DC电源", "after": "嗯 我们用DSG电源"}
        from voicenote import transcript as T
        d = self.load("t")
        d["utterances"][0] = u
        T.save(self.tmp / "out" / "t", d)

    def test_reverting_ai_change_is_rejected_not_learned(self):
        r = store.edit_utterance(self.cfg, "t", 0, "嗯 我们用DC电源", expect="嗯 我们用DSG电源")
        self.assertTrue(r["rejected_fix"])
        g = glossary(self.cfg)
        self.assertEqual([x for x in g["rules"] if x["wrong"] == "DSG"], [])   # 不能学成“DSG 是错写法”
        self.assertFalse(any("DSG" in v for v in g["variants"].values()))
        self.assertEqual(g["rejected"][0]["original"], "嗯 我们用DC电源")
        self.assertEqual(g["rejected"][0]["corrected"], "嗯 我们用DSG电源")
        self.assertNotIn("llm_fixed", self.load("t")["utterances"][0])

    def test_rejected_example_is_given_to_the_next_review(self):
        store.edit_utterance(self.cfg, "t", 0, "嗯 我们用DC电源")
        ctx = learning.proofread_context(self.cfg)
        self.assertTrue(ctx and ctx.get("rejected"))

    def test_other_change_in_same_edit_is_still_learned(self):
        """改回 DC 的同时，把别的词也改了：别的词条照常学"""
        store.edit_utterance(self.cfg, "t", 0, "嗯 我们用DC电源和蓄电池")
        g = glossary(self.cfg)
        self.assertEqual([x for x in g["rules"] if x["wrong"] == "DSG"], [])

    def test_unrelated_edit_keeps_llm_fixed_and_learns(self):
        r = store.edit_utterance(self.cfg, "t", 0, "嗯 我们用DSG电源。")
        self.assertFalse(r["rejected_fix"])

    def test_undone_ai_pairs(self):
        fix = {"before": "用DC电源", "after": "用DSG电源"}
        self.assertTrue(learning.undone_ai_pairs(fix, "用DSG电源", "用DC电源"))
        self.assertFalse(learning.undone_ai_pairs(fix, "用DSG电源", "用DSW电源"))
        self.assertTrue(learning.undone_ai_pairs(fix, "用DSG电源了", "用DC电源"))   # 整句改回原样

    def test_proofread_apply_records_before_after(self):
        utts = [{"id": 0, "text": "用DC电源", "speaker": "S1"}]
        n = proofread.apply(utts, [{"id": 0, "before": "用DC电源", "after": "用DSG电源", "reason": "r"}])
        self.assertEqual(n, 1)
        self.assertEqual(utts[0]["llm_fixed"], {"reason": "r", "before": "用DC电源", "after": "用DSG电源"})


class RealCorrectionTest(h.AppTestCase):
    def test_user_correction_is_learned(self):
        self.make("t", ["我们用迪斯G电源", "x"])
        store.get(self.cfg, "t")
        r = store.edit_utterance(self.cfg, "t", 0, "我们用DSG电源")
        self.assertTrue(any("DSG" in n for n in r["learned"]))
        self.assertIn("DSG", glossary(self.cfg)["terms"])

    def test_undo_takes_the_learning_back(self):
        self.make("t", ["我们用迪斯G电源", "x"])
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 0, "我们用DSG电源")
        store.undo(self.cfg, "t")
        self.assertEqual(glossary(self.cfg)["terms"].get("DSG", 0), 0)


class RuleActionTest(h.AppTestCase):
    def test_unknown_action_raises_value_error(self):    # L1：以前是 KeyError，被当成 404
        with self.assertRaises(ValueError):
            learning.rule_action(self.cfg, "frobnicate", "a", "b")
        with self.assertRaises(ValueError):
            learning.rule_action(self.cfg, "toggle", "nope", "nada")

    def test_add_and_delete(self):
        learning.rule_action(self.cfg, "add", "迪斯G", "DSG")
        self.assertEqual(len(glossary(self.cfg)["rules"]), 1)
        learning.rule_action(self.cfg, "delete", "迪斯G", "DSG")
        self.assertEqual(glossary(self.cfg)["rules"], [])


class LogTest(h.AppTestCase):
    def test_tail_lines(self):
        p = self.tmp / "f.jsonl"
        p.write_text("".join(f"{i}\n" for i in range(5000)), encoding="utf-8")
        self.assertEqual(learning._tail_lines(p, 3), ["4997", "4998", "4999"])
        self.assertEqual(len(learning._tail_lines(p, 10000)), 5000)
        self.assertEqual(learning._tail_lines(self.tmp / "none", 3), [])

    def test_rotation_archives_never_overwrite(self):
        """滚动出去的旧记录带时间存档，多次滚动也不会互相覆盖（数据不能丢）"""
        learning.log_event(self.cfg, "a", x=1)
        path = learning._dir(self.cfg) / "corrections.jsonl"
        old = learning.ROTATE_BYTES
        learning.ROTATE_BYTES = 10
        try:
            learning.log_event(self.cfg, "b", x=2)
            learning.log_event(self.cfg, "c", x=3)
        finally:
            learning.ROTATE_BYTES = old
        archives = sorted(p for p in path.parent.glob("corrections.*.jsonl"))
        self.assertEqual(len(archives), 2)
        kinds = sorted(json.loads(p.read_text(encoding="utf-8"))["type"] for p in archives)
        self.assertEqual(kinds, ["a", "b"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["type"], "c")

    def test_damaged_glossary_is_kept_aside(self):
        """glossary.json 坏了：另存一份再从空词表开始，不能被下一次保存直接覆盖掉"""
        learning.rule_action(self.cfg, "term", "", "DSG")
        p = learning._dir(self.cfg) / "glossary.json"
        p.write_text("{broken", encoding="utf-8")
        learning.rule_action(self.cfg, "term", "", "TC")
        kept = list(p.parent.glob("glossary.damaged-*.json"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(encoding="utf-8"), "{broken")
        self.assertIn("TC", glossary(self.cfg)["terms"])

    def test_invalid_utf8_glossary_is_archived_and_rebuilt(self):
        """内容坏成非法 UTF-8（解码就失败）也要走「另存 + 从空词表重建」，
        不能因为解码报错就整条保存链直接抛出去。"""
        p = learning._dir(self.cfg) / "glossary.json"
        p.write_bytes(b'{"terms": {"bad": "\xff\xfe"}}')
        learning.rule_action(self.cfg, "term", "", "TC")     # 不该抛异常
        kept = list(p.parent.glob("glossary.damaged-*.json"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_bytes(), b'{"terms": {"bad": "\xff\xfe"}}')
        self.assertIn("TC", glossary(self.cfg)["terms"])

    def test_transient_read_error_does_not_discard_the_glossary(self):
        """读取时的瞬时 OSError（Windows 文件被短暂占用）不能被当成「文件损坏」：
        否则正常的 glossary.json 会被移走、返回空词表，学到的词条整个丢掉（曾导致并发保存偶发丢一条）。"""
        from unittest import mock

        learning.rule_action(self.cfg, "term", "", "DSG")
        p = learning._dir(self.cfg) / "glossary.json"
        original = p.read_text(encoding="utf-8")
        real_read = Path.read_bytes
        calls = {"n": 0}

        def flaky(self, *a, **kw):
            calls["n"] += 1
            if self == p and calls["n"] == 1:
                raise OSError("文件被短暂占用")
            return real_read(self, *a, **kw)

        with mock.patch.object(Path, "read_bytes", flaky):
            g = learning._load(self.cfg)
        self.assertIn("DSG", g["terms"])
        self.assertEqual(p.read_text(encoding="utf-8"), original)   # 原件没被当成损坏移走
        self.assertFalse(list(p.parent.glob("glossary.damaged-*.json")))

    @unittest.skipUnless(os.name == "nt", "Windows 扩展路径")
    def test_windows_extended_path_reuses_the_same_lock(self):
        from unittest.mock import patch

        path = Path(self.cfg["learning_dir"]) / ".lock"
        regular = Path("C:/isolated-test") / self.tmp.name / ".lock"
        extended = Path("\\\\?\\" + str(regular))
        with patch.object(Path, "resolve", side_effect=[regular, extended]):
            self.assertIs(learning.file_lock(path), learning.file_lock(path))

    def test_concurrent_writers_do_not_lose_updates(self):   # L5
        errors = []
        def work(k):
            for i in range(15):
                try:
                    learning.rule_action(self.cfg, "term", "", f"T{k}x{i}")
                except Exception as e:
                    import traceback
                    errors.append(f"T{k}x{i}: {e!r}\n{traceback.format_exc()}")
        ts = [threading.Thread(target=work, args=(k,)) for k in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertFalse(errors, "并发写入抛异常：\n" + "\n".join(errors))
        self.assertEqual(len(glossary(self.cfg)["terms"]), 60)


if __name__ == "__main__":
    unittest.main()
