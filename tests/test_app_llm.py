"""大模型调用：max_tokens、被截断的识别（审查记录 M3）、JSON 重试"""
import unittest

import helpers as h
from voicenote import llm


class OpenAITest(h.AppTestCase):
    def test_sends_max_tokens(self):
        srv = self.use_llm(lambda s, u: {"ok": 1}, llm_provider="openai")
        self.assertEqual(llm.complete_json(self.cfg, "s", "u", max_tokens=1234), {"ok": 1})
        self.assertEqual(srv.calls[0]["max_tokens"], 1234)

    def test_retries_with_max_completion_tokens(self):
        state = {"n": 0}

        def handler(system, user):
            state["n"] += 1
            if state["n"] == 1:
                return ("status", 400, {"error": {"message": "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens'"}})
            return {"ok": 2}

        srv = self.use_llm(handler, llm_provider="openai")
        self.assertEqual(llm.complete_json(self.cfg, "s", "u", max_tokens=99), {"ok": 2})
        self.assertIn("max_tokens", srv.calls[0])
        self.assertEqual(srv.calls[1].get("max_completion_tokens"), 99)
        self.assertNotIn("max_tokens", srv.calls[1])

    def test_other_400_is_not_retried(self):
        srv = self.use_llm(lambda s, u: ("status", 400, {"error": "bad"}), llm_provider="openai")
        with self.assertRaises(llm.LLMError):
            llm.complete(self.cfg, "s", "u")
        self.assertEqual(len(srv.calls), 1)


class AnthropicTest(h.AppTestCase):
    def test_truncated_raises_without_retry(self):
        srv = self.use_llm(lambda s, u: ("truncated", '{"a": "b'))
        with self.assertRaises(llm.LLMTruncated):
            llm.complete_json(self.cfg, "s", "u")
        self.assertEqual(len(srv.calls), 1)
        self.assertTrue(issubclass(llm.LLMTruncated, llm.LLMBadReply))

    def test_bad_json_asks_once_more(self):
        replies = iter([("raw", "没有 JSON"), {"ok": 1}])
        srv = self.use_llm(lambda s, u: next(replies))
        self.assertEqual(llm.complete_json(self.cfg, "s", "u"), {"ok": 1})
        self.assertEqual(len(srv.calls), 2)

    def test_not_configured(self):
        with self.assertRaises(llm.LLMNotConfigured):
            llm.complete(self.cfg, "s", "u")

    def test_extract_json_fences(self):
        self.assertEqual(llm.extract_json('好的:\n```json\n{"a": 1}\n```'), {"a": 1})
        with self.assertRaises(llm.LLMBadReply):
            llm.extract_json("nothing")


if __name__ == "__main__":
    unittest.main()
