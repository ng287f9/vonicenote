"""AI 核对的标点：模型顺手改了字时只取它的标点和断句；上次没加上标点的句子这次再试；核对这一步不能把标点弄丢"""
import re
import unittest

import helpers as h
from voicenote import proofread, store, tidy


class PunctuateOnlyTest(unittest.TestCase):
    def p(self, old, new):
        return tidy.punctuate_only(old, new)

    def test_model_changed_digits(self):
        self.assertEqual(self.p("这个季度我们要招三十个人 预算是两百万", ["这个季度我们要招30个人，预算是200万。"]),
                         ["这个季度我们要招三十个人，预算是两百万。"])

    def test_model_deleted_a_non_filler(self):
        self.assertEqual(self.p("就是说我们这个方案可以 对吧", ["我们这个方案可以，对吧？"]), ["就是说我们这个方案可以，对吧？"])

    def test_model_fixed_a_typo(self):
        self.assertEqual(self.p("那我们明天在过一遍", ["那我们明天再过一遍。"]), ["那我们明天在过一遍。"])

    def test_split_only_at_sentence_ends(self):
        self.assertEqual(self.p("我们今天讨论预算 然后看人员 下周再定", ["我们今天讨论预算，然后看人员。", "下周再定。"]),
                         ["我们今天讨论预算，然后看人员。", "下周再定。"])
        self.assertEqual(self.p("招三十个人 预算两百万", ["招30个人，", "预算200万。"]), ["招三十个人，预算两百万。"])

    def test_english_capitals_and_spaces(self):
        self.assertEqual(self.p("that is fine we can ship it next week", ["That is fine.", "We can ship it next week."]),
                         ["That is fine.", "We can ship it next week."])
        self.assertEqual(self.p("我们用DSG电源 对吧", ["我们用 DSG 电源，对吧？"]), ["我们用DSG电源，对吧？"])

    def test_existing_punctuation_is_kept_not_doubled(self):
        self.assertEqual(self.p("已经有标点了。 第二句", ["已经有标点了。", "第二句。"]), ["已经有标点了。", "第二句。"])
        self.assertEqual(self.p("好的，那我们开始 第一个议题", ["好的，那我们开始。", "第一个议题。"]), ["好的，那我们开始。", "第一个议题。"])

    def test_rewrite_is_rejected(self):
        self.assertIsNone(self.p("完全不同的一句话", ["今天天气很好。"]))
        self.assertIsNone(self.p("一句话", []))

    def test_never_changes_a_character(self):
        old = "嗯 我们我们这个季度呃要招三十个人 那个 预算是两百万左右"
        for out in (["我们这个季度要招30个人。", "预算是200万左右。"], ["我们这个季度要招三十个人，预算两百万。"]):
            r = self.p(old, out)
            self.assertIsNotNone(r)
            self.assertEqual(tidy.norm("".join(r)), tidy.norm(old))


def lines(user):
    return re.findall(r"\[#(\d+)\] (.*)", user)


class ReviewPunctTest(h.AppTestCase):
    def test_review_punctuates_even_when_model_changes_words(self):
        """用户反馈：AI 核对没有加标点、没有断句。模型顺手把“三十”写成“30”时，以前整句不采用，连标点也没了"""
        def handler(system, user):
            if user.startswith("Lines:"):
                return {"items": [{"id": int(i), "sentences": [t.replace("三十", "30").replace(" ", "，") + "。"]}
                                  for i, t in lines(user)]}
            return {"fixes": []}
        self.use_llm(handler)
        self.make("t", ["我们要招三十个人 预算是两百万", "下周 开会"])
        store.get(self.cfg, "t")
        r = store.llm_review(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["我们要招三十个人，预算是两百万。", "下周，开会。"])
        self.assertEqual(r["stats"]["punct_only"], 1)

    def test_sentence_left_without_punctuation_is_retried(self):
        def same(system, user):   # 第一次：模型原样返回（没加标点）
            if user.startswith("Lines:"):
                return {"items": [{"id": int(i), "sentences": [t]} for i, t in lines(user)]}
            return {"fixes": []}
        self.use_llm(same)
        self.make("t", ["没有标点的一句"])
        store.get(self.cfg, "t")
        store.llm_review(self.cfg, "t")
        self.assertNotIn("tidy_ok", self.load("t")["utterances"][0])
        self.llm_server.close()
        self.use_llm(lambda s, u: {"items": [{"id": int(i), "sentences": [t + "。"]} for i, t in lines(u)]} if u.startswith("Lines:") else {"fixes": []})
        r = store.llm_review(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["没有标点的一句。"])
        self.assertEqual(r["already"], 0)

    def test_proofread_does_not_drop_punctuation(self):
        from voicenote import learning
        learning.rule_action(self.cfg, "term", "迪斯G", "DSG")

        def handler(system, user):
            if user.startswith("Lines:"):
                return {"items": [{"id": int(i), "sentences": [t] if "，" in t else [t.replace(" ", "，") + "？"]} for i, t in lines(user)]}
            return {"fixes": [{"id": int(i), "text": re.sub(r"[，？。]", "", t.split(": ", 1)[1]).replace("迪斯G", "DSG"), "reason": "术语"}
                              for i, t in lines(user)]}
        self.use_llm(handler)
        self.make("t", ["我们用迪斯G电源 对吧"])
        store.get(self.cfg, "t")
        store.llm_review(self.cfg, "t")
        self.assertEqual(self.texts("t"), ["我们用DSG电源，对吧？"])

    def test_human_punctuation_survives_merge(self):
        """合并时标点不能丢（服务器这边）。界面上的问题见 app.js 的 saveFocusedEdit"""
        self.make("t", ["我们今天讨论预算 然后看人员", "下一个议题是招聘"])
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 0, "我们今天讨论预算，然后看人员。")
        store.merge_with_previous(self.cfg, "t", 1)
        self.assertEqual(self.texts("t"), ["我们今天讨论预算，然后看人员。下一个议题是招聘"])


class KeepPunctTest(unittest.TestCase):
    def test_restores_dropped_punctuation(self):
        self.assertEqual(proofread.keep_punct("我们用迪斯G电源，对吧？下周交付。", "我们用DSG电源对吧下周交付"), "我们用DSG电源，对吧？下周交付。")

    def test_leaves_good_fix_alone(self):
        self.assertEqual(proofread.keep_punct("用迪斯G，好吗？", "用DSG，好吗？"), "用DSG，好吗？")


if __name__ == "__main__":
    unittest.main()
