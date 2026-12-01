"""修改转写稿：按句子编号定位、页面过期时拒绝（审查记录 H1）、撤销重做、编号不复用（M1）、列表缓存（M6）"""
import json
import unittest

import helpers as h
from voicenote import store
from voicenote import transcript as T


class AddressByIdTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.make("t", ["第零句", "第一句", "第二句", "第三句"])

    def ids(self):
        return [u["id"] for u in self.load("t")["utterances"]]

    def test_ids_are_assigned_on_first_open(self):
        got = store.get(self.cfg, "t")
        self.assertEqual([u["id"] for u in got["utterances"]], [0, 1, 2, 3])   # 老转写稿：第一次用当时的位置
        store.mark_proofread(self.cfg, "t", 0)
        self.assertEqual(self.ids(), [0, 1, 2, 3])

    def test_edit_by_id_survives_a_shift(self):
        """H1 复现：别处把第 0 句删掉后，页面上“第 2 句”的编号 2 仍然指向原来那句话"""
        store.get(self.cfg, "t")
        store.delete_utterance(self.cfg, "t", 0)
        store.edit_utterance(self.cfg, "t", 2, "改过的第二句", expect="第二句")
        self.assertEqual(self.texts("t"), ["第一句", "改过的第二句", "第三句"])

    def test_edit_with_stale_expect_is_rejected(self):
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 1, "别处改的")
        with self.assertRaises(store.Stale):
            store.edit_utterance(self.cfg, "t", 1, "我以为是旧文字", expect="第一句")
        self.assertEqual(self.texts("t")[1], "别处改的")

    def test_edit_expect_ignores_whitespace(self):
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 1, "新", expect="  第一句 ")
        self.assertEqual(self.texts("t")[1], "新")

    def test_unknown_and_bad_ids(self):
        store.get(self.cfg, "t")
        with self.assertRaises(store.NotFound):
            store.edit_utterance(self.cfg, "t", 99, "x")
        for bad in ("1", None, True, 1.5):
            with self.assertRaises(ValueError):
                store.edit_utterance(self.cfg, "t", bad, "x")

    def test_merged_away_id_is_stale_not_notfound(self):
        store.get(self.cfg, "t")
        store.merge_with_previous(self.cfg, "t", 2)
        with self.assertRaises(store.Stale):
            store.edit_utterance(self.cfg, "t", 2, "x")

    def test_merge_prev_check(self):
        store.get(self.cfg, "t")
        with self.assertRaises(store.Stale):
            store.merge_with_previous(self.cfg, "t", 2, prev=0)   # 页面上以为上一句是 0，其实是 1
        r = store.merge_with_previous(self.cfg, "t", 2, prev=1)
        self.assertEqual(self.texts("t")[1], "第一句第二句")
        self.assertEqual(r["index"], 1)
        with self.assertRaises(ValueError):
            store.merge_with_previous(self.cfg, "t", 0)

    def test_split_new_id_never_reuses(self):
        store.get(self.cfg, "t")
        store.delete_utterance(self.cfg, "t", 3)        # 编号 3 用过了
        store.split_utterance(self.cfg, "t", 2, "第二", "句")
        self.assertEqual(self.ids(), [0, 1, 2, 4])      # 新句子是 4，不是 3

    def test_split_requires_matching_text(self):
        store.get(self.cfg, "t")
        with self.assertRaises(store.Stale):
            store.split_utterance(self.cfg, "t", 1, "别的", "文字")
        with self.assertRaises(ValueError):
            store.split_utterance(self.cfg, "t", 1, "第一句", "")
        # 带 expect：允许拆分的同时改字
        store.split_utterance(self.cfg, "t", 1, "第一", "改了", expect="第一句")
        self.assertEqual(self.texts("t")[1:3], ["第一", "改了"])
        self.assertTrue(self.load("t")["utterances"][1]["edited"])

    def test_split_with_stale_expect(self):
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 1, "已经变了")
        with self.assertRaises(store.Stale):
            store.split_utterance(self.cfg, "t", 1, "第一", "句", expect="第一句")

    def test_reassign_and_empty_speaker_dropped(self):
        store.get(self.cfg, "t")
        store.reassign_utterance(self.cfg, "t", 1, "王五")
        d = self.load("t")
        self.assertEqual(d["utterances"][1]["speaker"], "S2")
        self.assertTrue(d["utterances"][1]["spk_locked"])
        store.delete_utterance(self.cfg, "t", 1)
        self.assertNotIn("S2", self.load("t")["speakers"])

    def test_reassign_to_same_speaker_marks_locked(self):
        store.get(self.cfg, "t")
        store.reassign_utterance(self.cfg, "t", 1, "周瑜")
        self.assertTrue(self.load("t")["utterances"][1]["spk_locked"])

    def test_mark_proofread_survives_undo_of_other_edit(self):
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 1, "改了")
        store.mark_proofread(self.cfg, "t", 2)
        store.undo(self.cfg, "t")
        d = self.load("t")
        self.assertEqual(d["utterances"][1]["text"], "第一句")
        self.assertTrue(d["utterances"][2].get("proofread"))


class UndoRedoTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.make("t", ["甲", "乙", "丙"])
        store.get(self.cfg, "t")

    def test_delete_undo_redo(self):
        store.delete_utterance(self.cfg, "t", 1)
        self.assertEqual(self.texts("t"), ["甲", "丙"])
        store.undo(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["甲", "乙", "丙"])
        store.redo(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["甲", "丙"])

    def test_rev_never_goes_down(self):
        revs = [self.load("t")["rev"]]
        store.edit_utterance(self.cfg, "t", 0, "A")
        revs.append(self.load("t")["rev"])
        store.undo(self.cfg, "t")
        revs.append(self.load("t")["rev"])
        self.assertEqual(revs, sorted(set(revs)))
        self.assertEqual(len(set(revs)), 3)

    def test_title_undo_does_not_bump_rev(self):   # L7
        store.rename_title(self.cfg, "t", "新名字")
        rev = self.load("t")["rev"]
        store.undo(self.cfg, "t")
        d = self.load("t")
        self.assertEqual(d["title"], "t")
        self.assertEqual(d["rev"], rev)

    def test_content_undo_bumps_rev(self):
        store.edit_utterance(self.cfg, "t", 0, "A")
        rev = self.load("t")["rev"]
        store.undo(self.cfg, "t")
        self.assertGreater(self.load("t")["rev"], rev)

    def test_nothing_to_undo(self):
        with self.assertRaises(ValueError):
            store.undo(self.cfg, "t")

    def test_ids_not_reused_after_undo_redo(self):
        store.edit_utterance(self.cfg, "t", 0, "甲甲")
        store.split_utterance(self.cfg, "t", 0, "甲", "甲")
        new_id = self.load("t")["utterances"][1]["id"]
        store.undo(self.cfg, "t")
        store.split_utterance(self.cfg, "t", 0, "甲", "甲")
        self.assertNotEqual(self.load("t")["utterances"][1]["id"], new_id)


class SpeakerTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.make("t", ["a", "b", "c"], speaker_of=lambda i: "S1" if i != 1 else "S2",
                  speakers={"S1": {"name": "周瑜", "confirmed": True}, "S2": {"name": "Speaker 2", "confirmed": False}})
        store.get(self.cfg, "t")

    def test_rename_to_existing_needs_confirmation(self):
        with self.assertRaises(store.MergeConflict):
            store.rename_speaker(self.cfg, "t", "S2", "周瑜")
        self.assertIn("S2", self.load("t")["speakers"])
        r = store.rename_speaker(self.cfg, "t", "S2", "周瑜", merge=True)
        self.assertEqual(r["merged_into"], "S1")
        self.assertEqual({u["speaker"] for u in self.load("t")["utterances"]}, {"S1"})

    def test_rename_empty_rejected(self):
        with self.assertRaises(ValueError):
            store.rename_speaker(self.cfg, "t", "S2", "   ")

    def test_rename_title_validation(self):
        with self.assertRaises(ValueError):
            store.rename_title(self.cfg, "t", " ")
        with self.assertRaises(ValueError):
            store.rename_title(self.cfg, "t", "x" * 121)


class HistoryFilesTest(h.AppTestCase):
    """L2：撤销时声纹文件也要放回去（这里只测文件的备份与恢复，不依赖 numpy）"""

    def test_embeddings_file_is_restored_by_undo_and_redo(self):
        from voicenote import history as H
        d = self.make("t", ["a", "b"])
        store.get(self.cfg, "t")
        (d / "embeddings.npz").write_bytes(b"OLD")
        data = self.load("t")
        T.ensure_ids(data)
        snap = H.snapshot(data)
        H.push(d, "改声纹", snap, files=H.capture_files(d))
        (d / "embeddings.npz").write_bytes(b"NEW")
        data["utterances"][0]["text"] = "changed"
        T.save(d, data)
        store.undo(self.cfg, "t")
        self.assertEqual((d / "embeddings.npz").read_bytes(), b"OLD")
        store.redo(self.cfg, "t")
        self.assertEqual((d / "embeddings.npz").read_bytes(), b"NEW")


class PathSafetyTest(h.AppTestCase):
    def test_traversal_rejected(self):
        for bad in ("../x", "..", ".hidden", "a/b", ""):
            with self.assertRaises(store.NotFound):
                store.resolve_dir(self.cfg, bad)


class ListCacheTest(h.AppTestCase):
    def test_cache_hits_and_invalidates(self):
        self.make("a", ["x"])
        self.make("b", ["y"])
        first = store.list_transcripts(self.cfg)
        self.assertEqual({t["id"] for t in first}, {"a", "b"})
        calls = []
        orig = T.load
        T.load = lambda d: (calls.append(d.name), orig(d))[1]
        try:
            store.list_transcripts(self.cfg)
            self.assertEqual(calls, [])          # 没改过：不再解析
            store.rename_title(self.cfg, "a", "新标题")
            calls.clear()
            lst = store.list_transcripts(self.cfg)
            self.assertIn("新标题", [t["title"] for t in lst])
            self.assertIn("a", calls)
            self.assertNotIn("b", calls)
        finally:
            T.load = orig

    def test_deleted_transcript_leaves_list(self):
        d = self.make("a", ["x"])
        self.assertEqual(len(store.list_transcripts(self.cfg)), 1)
        (d / "transcript.json").unlink()
        self.assertEqual(store.list_transcripts(self.cfg), [])


class LLMReviewTest(h.AppTestCase):
    def test_review_splits_and_assigns_fresh_ids(self):
        self.use_llm(h.tidy_handler({"嗯 好的 我们开始吧": ["好的。", "我们开始吧。"]}))
        self.make("t", ["嗯 好的 我们开始吧", "收到"])
        store.get(self.cfg, "t")
        r = store.llm_review(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["好的。", "我们开始吧。", "收到"])
        ids = [u["id"] for u in self.load("t")["utterances"]]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[0], 0)
        self.assertEqual(r["stats"]["split"], 1)
        store.undo(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["嗯 好的 我们开始吧", "收到"])

    def test_review_does_not_overwrite_concurrent_edit(self):
        """AI 核对期间你改了某一句：提交时那一句不被覆盖"""
        holder = {}

        def handler(system, user):
            if user.startswith("Lines:") and "t" in holder:
                store.edit_utterance(self.cfg, "t", 0, "你刚改的")
            return h.tidy_handler({"嗯 好": ["好。"], "嗯 行": ["行。"]})(system, user)

        self.use_llm(handler)
        self.make("t", ["嗯 好", "嗯 行"])
        store.get(self.cfg, "t")
        holder["t"] = 1
        store.llm_review(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["你刚改的", "行。"])

    def test_other_transcript_not_blocked_during_slow_review(self):
        """M2：一份稿在 AI 核对时，别的稿子照常读写"""
        import threading
        started, release = threading.Event(), threading.Event()

        def handler(system, user):
            started.set()
            release.wait(5)
            return h.tidy_handler()(system, user)

        self.use_llm(handler)
        self.make("slow", ["嗯 好"])
        self.make("other", ["x"])
        store.get(self.cfg, "slow")
        th = threading.Thread(target=lambda: store.llm_review(self.cfg, "slow"))
        th.start()
        self.assertTrue(started.wait(5))
        try:
            done = threading.Event()
            res = {}

            def other():
                res["r"] = store.edit_utterance(self.cfg, "other", 0, "y")
                store.edit_utterance(self.cfg, "slow", 0, "慢的那份也能改")   # 甚至同一份也不被整段锁住
                done.set()
            t2 = threading.Thread(target=other)
            t2.start()
            self.assertTrue(done.wait(3), "别的转写稿（以及同一份的普通修改）不应该被慢操作卡住")
        finally:
            release.set()
            th.join(10)
        self.assertEqual(self.texts("other"), ["y"])
        self.assertEqual(self.texts("slow"), ["慢的那份也能改"])   # 核对结果因这一句已被改过而跳过


if __name__ == "__main__":
    unittest.main()
