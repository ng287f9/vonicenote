"""带“思考”的模型把输出额度用完（WorkBuddy：an empty reply … the whole output spent on reasoning）时自动调大 max_tokens；
摘要 / 教练的输出额度；教练端到端（以前 COACH_SYSTEM 定义丢了，教练直接 500，测试没覆盖到）"""
import unittest

import helpers as h
from voicenote import activity, llm, notes, store

def workbuddy(limit=4096):
    """WorkBuddy 的原话（用户实际收到的），limit 是网关这次用的上限"""
    return ("status", 502, {"error": {"type": "api_error", "message":
            "WorkBuddy AI: an empty reply (the model answered nothing; try again) — cut at its length, the whole output "
            f"spent on reasoning (the request's limit was {limit} tokens: raise max_tokens in the agent, or ask for less reasoning)"}})


WORKBUDDY = workbuddy()


class Holder:
    srv = None


def needs(min_tokens, reply=("raw", '{"ok": 1}'), refuse=None, h_=None):
    """假网关：max_tokens 不到 min_tokens 就按 refuse 回复（默认：WorkBuddy 的原话，带上这次实际的上限）"""
    hold = h_ or Holder()

    def handler(system, user):
        mt = hold.srv.local.body.get("max_tokens") or hold.srv.local.body.get("max_completion_tokens")
        return reply if mt >= min_tokens else (refuse or workbuddy(mt))
    return handler, hold


class EscalateTest(h.AppTestCase):
    def serve(self, min_tokens, **kw):
        handler, hold = needs(min_tokens, **{k: v for k, v in kw.items() if k in ("reply", "refuse")})
        hold.srv = self.use_llm(handler, **{k: v for k, v in kw.items() if k not in ("reply", "refuse")})
        return hold.srv

    def sent(self, srv):
        return [c.get("max_tokens") or c.get("max_completion_tokens") for c in srv.calls]

    def test_workbuddy_message_raises_budget_and_succeeds(self):
        srv = self.serve(10000)
        self.assertEqual(llm.complete_json(self.cfg, "s", "u"), {"ok": 1})
        self.assertEqual(self.sent(srv), [4096, 16384])        # 没有原样重试 502，直接调大
        e = activity.recent(self.cfg)[0]
        self.assertEqual(e["op"], "大模型输出额度")
        self.assertIn("16384", e["msg"])

    def test_budget_is_remembered(self):
        srv = self.serve(10000)
        llm.complete(self.cfg, "s", "u")
        llm.complete(self.cfg, "s", "u2")
        self.assertEqual(self.sent(srv), [4096, 16384, 16384])  # 第二次直接用够用的额度

    def test_cap_reached_gives_clear_advice(self):
        srv = self.serve(10 ** 9)
        with self.assertRaises(llm.LLMOutOfBudget) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertEqual(self.sent(srv), [4096, 16384, 32768])
        self.assertIn("最大输出额度", str(cm.exception))
        self.assertIn("spent on reasoning", str(cm.exception))

    def test_gateway_ignoring_max_tokens_stops_with_advice(self):
        """网关不理会我们发的 max_tokens，始终按 4096 截断（用户截图里的情况）：调大没用，第二次就停，说明去哪里改"""
        srv = self.use_llm(lambda s, u: WORKBUDDY)
        with self.assertRaises(llm.LLMOutOfBudget) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertEqual(self.sent(srv), [4096, 16384])
        msg = str(cm.exception)
        self.assertIn("网关没有按我们发的 max_tokens=16384", msg)
        self.assertIn("AI 核对用的模型", msg)

    def test_cap_from_settings(self):
        self.write_config(llm_max_output_tokens=8000)
        srv = self.serve(10 ** 9)
        self.write_config(llm_api_key="k", llm_base_url=srv.url, llm_max_output_tokens=8000)
        with self.assertRaises(llm.LLMOutOfBudget):
            llm.complete(self.cfg, "s", "u")
        self.assertEqual(self.sent(srv), [4096, 8000])

    def test_api_says_too_large_steps_down(self):
        hold = Holder()

        def handler(system, user):
            mt = hold.srv.local.body["max_tokens"]
            if mt > 8192:
                return ("status", 400, {"error": {"message": "Invalid max_tokens value, the valid range of max_tokens is [1, 8192]"}})
            return ("raw", "OK") if mt >= 8192 else WORKBUDDY
        hold.srv = self.use_llm(handler)
        self.assertEqual(llm.complete(self.cfg, "s", "u"), "OK")
        self.assertEqual(self.sent(hold.srv), [4096, 16384, 8192])

    def test_openai_reasoning_used_everything(self):
        payload = {"choices": [{"message": {"content": "", "reasoning_content": "让我想想……" * 50}, "finish_reason": "length"}],
                   "usage": {"completion_tokens": 4096, "completion_tokens_details": {"reasoning_tokens": 4096}}}
        srv = self.serve(10000, refuse=("status", 200, payload), reply={"x": 1}, llm_provider="openai")
        self.assertEqual(llm.complete_json(self.cfg, "s", "u"), {"x": 1})
        self.assertEqual(self.sent(srv), [4096, 16384])

    def test_anthropic_thinking_used_everything(self):
        payload = {"content": [{"type": "thinking", "thinking": "..."}], "stop_reason": "max_tokens"}
        srv = self.serve(10000, refuse=("status", 200, payload))
        self.assertEqual(llm.complete_json(self.cfg, "s", "u"), {"ok": 1})
        self.assertEqual(self.sent(srv), [4096, 16384])

    def test_plain_truncation_still_left_to_caller(self):
        """普通的“回答太长被截断”默认不调大：整理口语、核对会把输入拆小（更快、更稳）"""
        srv = self.serve(10 ** 9, refuse=("truncated", '{"items": [{"id"'))
        with self.assertRaises(llm.LLMTruncated) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertNotIsInstance(cm.exception, llm.LLMOutOfBudget)
        self.assertEqual(self.sent(srv), [4096])

    def test_plain_truncation_grows_when_asked(self):
        srv = self.serve(9000, refuse=("truncated", '{"a": "'))
        self.assertEqual(llm.complete_json(self.cfg, "s", "u", grow_on_truncate=True), {"ok": 1})
        self.assertEqual(self.sent(srv), [4096, 8192, 16384])

    def test_real_gateway_502_still_retried_as_before(self):
        srv = self.use_llm(lambda s, u: ("status", 502, {"error": "upstream connect error"}))
        with self.assertRaises(llm.LLMError) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertNotIsInstance(cm.exception, llm.LLMOutOfBudget)
        self.assertEqual(self.sent(srv), [4096] * 3)

    def test_ping_does_not_escalate_but_reports_ok(self):
        srv = self.serve(10 ** 9)
        r = llm.ping(self.cfg)
        self.assertTrue(r["ok"])
        self.assertIn("思考", r["message"])
        self.assertEqual(len(srv.calls), 1)


class TidyWithReasoningModelTest(h.AppTestCase):
    def test_ai_review_works_with_a_reasoning_model(self):
        """用户遇到的情况：AI 整理时 WorkBuddy 返回 502（思考用完了 4096）。现在自动调大，整份整理完"""
        hold = Holder()

        def handler(system, user):
            if hold.srv.local.body["max_tokens"] < 10000:
                return WORKBUDDY
            return h.tidy_handler({"嗯 第一句": ["第一句。"], "嗯 第二句": ["第二句。"]})(system, user)
        hold.srv = self.use_llm(handler)
        self.make("t", ["嗯 第一句", "嗯 第二句"])
        store.get(self.cfg, "t")
        r = store.llm_review(self.cfg, "t")
        self.assertIsNone(r["skipped"])
        self.assertEqual(self.texts("t"), ["第一句。", "第二句。"])


def coach_reply(system, user):
    return {"overall": {"assessment": "表达清楚，但句子偏长。", "strengths": ["主动确认信息"], "main_issues": ["口头语多"],
                        "suggestions": ["先说结论"]},
            "sentences": [{"index": 1, "original": "你过后就是把这个表也发给我一下", "dimensions": ["fluency", "concision"],
                           "issues": ["“就是”“也”多余"], "better": "你过后把这张表发我一下。", "why": "更直接"}]}


class NotesTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.d = self.make("t", ["我们开始吧", "你过后就是把这个表也发给我一下", "好的"],
                           speaker_of=lambda i: "S1" if i != 2 else "S2",
                           speakers={"S1": {"name": "周瑜", "confirmed": True}, "S2": {"name": "小乔", "confirmed": True}})

    def test_coach_end_to_end(self):
        """以前 notes.py 里 COACH_SYSTEM 的定义丢了，点「教练」直接 500；这个测试会抓到"""
        srv = self.use_llm(coach_reply)
        res = notes.generate(self.cfg, self.d, "coach", me="周瑜")
        md = res["markdown"]
        self.assertIn("表达清楚，但句子偏长。", md)
        self.assertIn("你过后把这张表发我一下。", md)
        self.assertIn("`[00:00:10]`", md)
        system = srv.calls[0]["system"]
        self.assertIn("周瑜", system)
        self.assertIn('"overall": {"assessment"', system)      # 提示词里给了 JSON 格式（已经 format 过，没有残留的 {{ }}）
        self.assertNotIn("{{", system)
        for d in notes.DIMENSIONS:
            self.assertIn(d, system)
        self.assertIn("小乔", srv.calls[0]["messages"][0]["content"])   # 上一句别人说的话作为上下文

    def test_summary_and_coach_start_with_16k_and_grow(self):
        hold = Holder()

        def handler(system, user):
            mt = hold.srv.local.body["max_tokens"]
            if mt < 20000:
                return ("truncated", '{"title": "')
            return coach_reply(system, user) if "communication coach" in system else \
                {"title": "x", "overview": {"text": "y", "refs": [0]}, "summary": [], "decisions": [], "action_items": [], "open_questions": []}
        hold.srv = self.use_llm(handler)
        notes.generate(self.cfg, self.d, "summary", "zh")
        self.assertEqual([c["max_tokens"] for c in hold.srv.calls], [16384, 32768])
        notes.generate(self.cfg, self.d, "coach", me="周瑜")
        self.assertEqual(hold.srv.calls[-1]["max_tokens"], 32768)

    def test_every_system_prompt_formats(self):
        notes.SUMMARY_SYSTEM.format(lang="English", max_refs=notes.MAX_REFS_PER_ITEM, max_details=notes.MAX_DETAILS)
        notes.COACH_SYSTEM.format(name="x", overall_lang="English")


class SettingsTest(h.AppTestCase):
    def test_max_output_tokens_setting(self):
        from voicenote import config as C, gui
        gui.apply_settings({"llm_max_output_tokens": "65536"})
        self.assertEqual(C.load_config()["llm_max_output_tokens"], 65536)
        for bad in ("abc", "10", 10 ** 7):
            with self.assertRaises(ValueError):
                gui.apply_settings({"llm_max_output_tokens": bad})


if __name__ == "__main__":
    unittest.main()
