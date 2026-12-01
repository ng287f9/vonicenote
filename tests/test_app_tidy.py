"""口语整理的“只能删语气词和重复”检查（审查记录 H2）、分块与截断处理（M3）"""
import unittest

import helpers as h  # noqa: F401  (先于 voicenote 导入，清掉环境里的大模型密钥)
from voicenote import llm, tidy
from voicenote import transcript as T


class CheckTest(unittest.TestCase):
    def ok(self, old, new, hints=()):
        self.assertIsNotNone(tidy.check(old, new, hints), f"应该接受：{old!r} -> {new!r}")

    def bad(self, old, new, hints=()):
        self.assertIsNone(tidy.check(old, new, hints), f"应该拒绝：{old!r} -> {new!r}")

    def test_negation_deleted_is_rejected(self):   # H2 的原始复现
        self.bad("我们不不同意这个方案", ["我们不同意这个方案。"])
        self.bad("我们不不不同意", ["我们不同意。"])

    def test_dropping_a_negation_is_rejected(self):
        self.bad("我们不同意这个方案", ["我们同意这个方案。"])
        self.bad("这个功能没有上线", ["这个功能有上线。"])
        self.bad("we did not ship it", ["we did ship it."])

    def test_fillers_and_exact_repeats_are_accepted(self):
        self.ok("嗯 我们我们觉得可以", ["我们觉得可以。"])
        self.ok("呃 that that is fine", ["That is fine."])
        self.ok("嗯那个我们开始吧", ["我们开始吧。"])        # 嗯 + 那个
        self.ok("um I mean it works", ["It works."])

    def test_content_words_are_not_deleted(self):
        self.bad("今天开会讨论预算", ["今天讨论预算。"])
        self.bad("今天开会讨论预算", ["今天开会讨论预算和人员。"])   # 不许多写
        self.bad("今天开会讨论预算", ["预算讨论今天开会。"])         # 不许换序

    def test_like_is_no_longer_a_filler(self):
        self.bad("I like apples", ["I apples."])

    def test_whole_sentence_delete_only_for_pure_fillers(self):
        self.assertEqual(tidy.check("嗯", []), [])
        self.assertEqual(tidy.check("呃 那个", []), [])
        self.assertIsNone(tidy.check("我同意", []))

    def test_learned_hints_count_as_fillers(self):
        self.bad("我们其实觉得可以", ["我们觉得可以。"])
        self.ok("我们其实觉得可以", ["我们觉得可以。"], hints=["其实"])

    def test_split_into_sentences_keeps_words(self):
        self.assertEqual(tidy.check("好的我们开始第一个议题", ["好的。", "我们开始第一个议题。"]),
                         ["好的。", "我们开始第一个议题。"])

    def test_too_many_pieces_rejected(self):
        self.assertIsNone(tidy.check("a b c", ["a"] * 13))


class ApplyTest(unittest.TestCase):
    def utts(self):
        return [{"id": 0, "speaker": "S1", "start": 0, "end": 10, "text": "嗯 我们开始吧 然后看预算"},
                {"id": 1, "speaker": "S1", "start": 10, "end": 12, "text": "嗯"}]

    def test_split_new_ids_come_from_allocator(self):
        u = self.utts()
        out, st = tidy.apply(u, [{"index": 0, "id": 0, "before": u[0]["text"],
                                  "sentences": ["我们开始吧。", "然后看预算。"]}], new_id=iter([7]).__next__)
        self.assertEqual([x["id"] for x in out], [0, 7, 1])
        self.assertEqual(st["split"], 1)
        self.assertEqual(out[0]["end"], out[1]["start"])

    def test_changed_text_is_not_overwritten(self):
        u = self.utts()
        u[0]["text"] = "你刚改过的话"
        out, st = tidy.apply(u, [{"index": 0, "id": 0, "before": "嗯 我们开始吧 然后看预算", "sentences": ["x"]}])
        self.assertEqual(out[0]["text"], "你刚改过的话")
        self.assertEqual(st["changed"], 0)

    def test_filler_only_sentence_removed(self):
        u = self.utts()
        out, st = tidy.apply(u, [{"index": 1, "id": 1, "before": "嗯", "sentences": []}])
        self.assertEqual(len(out), 1)
        self.assertEqual(st["removed"], 1)


class RunTest(h.AppTestCase):
    def test_truncated_reply_halves_the_chunk(self):
        sizes = []

        def handler(system, user):
            n = user.count("[#")
            sizes.append(n)
            if n > 2:
                return ("truncated", '{"items": [{"id": 0, "sent')
            return h.tidy_handler({"嗯 好": ["好。"]})(system, user)

        self.use_llm(handler)
        utts = [{"id": i, "speaker": "S1", "start": i, "end": i + 1, "text": "嗯 好" if i == 0 else f"第{i}句"} for i in range(4)]
        plans = tidy.run(self.cfg, utts)
        self.assertEqual(sizes[0], 4)       # 先整块问，被截断
        self.assertTrue(all(s <= 2 for s in sizes[1:]))
        self.assertEqual([(p["id"], p["sentences"]) for p in plans], [(0, ["好。"])])

    def test_unfixable_reply_raises(self):
        self.use_llm(lambda s, u: ("raw", "不是 JSON"))
        with self.assertRaises(llm.LLMBadReply):
            tidy.run(self.cfg, [{"id": 0, "speaker": "S1", "start": 0, "end": 1, "text": "好"}])

    def test_chunking_respects_char_limit(self):
        seen = []
        self.use_llm(lambda s, u: (seen.append(len(u)), {"items": []})[1])
        utts = [{"id": i, "speaker": "S1", "start": i, "end": i + 1, "text": "字" * 300} for i in range(10)]
        tidy.run(self.cfg, utts)
        self.assertGreater(len(seen), 1)
        self.assertTrue(all(n < tidy.CHUNK_CHARS + 400 for n in seen))


class IdsTest(unittest.TestCase):
    def test_legacy_doc_gets_position_ids_then_never_reuses(self):
        data = {"utterances": [{"text": c} for c in "abc"]}
        T.ensure_ids(data)
        self.assertEqual([u["id"] for u in data["utterances"]], [0, 1, 2])
        self.assertEqual(data["next_id"], 3)
        data["utterances"].pop()          # 删掉编号 2 的句子
        self.assertEqual(T.take_id(data), 3)   # 不复用 2
        self.assertEqual(T.take_id(data), 4)

    def test_alias_ids_are_never_reused(self):
        data = {"utterances": [{"id": 0, "text": "a", "aliases": [9]}], "next_id": 0}
        self.assertEqual(T.take_id(data), 10)

    def test_ensure_ids_is_idempotent(self):
        data = {"utterances": [{"text": "a"}, {"text": "b"}]}
        T.ensure_ids(data)
        self.assertFalse(T.ensure_ids(data))


class FragmentTest(unittest.TestCase):
    def test_backchannel_island_not_absorbed(self):   # L8
        utts = [{"speaker": "A", "start": 0, "end": 5, "text": "我们这个季度的目标是"},
                {"speaker": "B", "start": 5.2, "end": 5.8, "text": "嗯"},
                {"speaker": "A", "start": 6, "end": 9, "text": "把成本降下来"}]
        out = T.merge_fragments(utts)
        self.assertEqual([u["speaker"] for u in out], ["A", "B", "A"])

    def test_real_fragment_island_still_merged(self):
        utts = [{"speaker": "A", "start": 0, "end": 5, "text": "我们这个季度的目标是"},
                {"speaker": "B", "start": 5.2, "end": 5.8, "text": "成本"},
                {"speaker": "A", "start": 6, "end": 9, "text": "把成本降下来"}]
        self.assertEqual(len(T.merge_fragments(utts)), 1)


if __name__ == "__main__":
    unittest.main()
