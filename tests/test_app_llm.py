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


class PingTest(h.AppTestCase):
    """设置里的“测试连接”"""

    def test_ok(self):
        self.use_llm(lambda s, u: ("raw", "OK"))
        r = llm.ping(self.cfg)
        self.assertTrue(r["ok"])
        self.assertEqual(r["reply"], "OK")
        self.assertEqual(r["url"], self.llm_server.url + "/v1/messages")

    def test_only_one_short_request(self):
        srv = self.use_llm(lambda s, u: ("raw", "OK"))
        llm.ping(self.cfg)
        self.assertEqual(len(srv.calls), 1)
        self.assertLessEqual(srv.calls[0]["max_tokens"], 32)

    def test_truncated_reply_still_means_connected(self):
        self.use_llm(lambda s, u: ("truncated", "O"))
        self.assertTrue(llm.ping(self.cfg)["ok"])

    def test_bad_key(self):
        self.use_llm(lambda s, u: ("status", 401, {"error": {"message": "invalid x-api-key"}}))
        r = llm.ping(self.cfg)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 401)
        self.assertIn("API key", r["hint"])

    def test_unknown_model(self):
        self.use_llm(lambda s, u: ("status", 404, {"error": {"type": "not_found_error", "message": "model: claude-x"}}))
        self.assertIn("大模型名称", llm.ping(self.cfg)["hint"])

    def test_wrong_path(self):
        self.use_llm(lambda s, u: ("status", 404, {"error": "Not Found"}))
        self.assertIn("接口地址", llm.ping(self.cfg)["hint"])

    def test_rate_limited_is_not_retried(self):
        srv = self.use_llm(lambda s, u: ("status", 429, {"error": "slow down"}))
        r = llm.ping(self.cfg)
        self.assertIn("额度", r["hint"])
        self.assertEqual(len(srv.calls), 1)

    def test_nothing_listening(self):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        self.write_config(llm_api_key="k", llm_base_url=f"http://127.0.0.1:{port}")
        r = llm.ping(self.cfg)
        self.assertFalse(r["ok"])
        self.assertIsNone(r["status"])
        self.assertIn("连不上", r["hint"])

    def test_not_an_llm_endpoint(self):
        self.use_llm(lambda s, u: ("status", 200, {"hello": "world"}))
        r = llm.ping(self.cfg)
        self.assertFalse(r["ok"])
        self.assertIn("不是大模型接口的格式", r["hint"])

    def test_not_configured(self):
        r = llm.ping(self.cfg)
        self.assertFalse(r["ok"])
        self.assertIn("llm_api_key", r["message"])

    def test_echoed_key_is_redacted(self):
        self.use_llm(lambda s, u: ("status", 401, {"error": "bad key sk-THIS-IS-SECRET"}))
        self.write_config(llm_api_key="sk-THIS-IS-SECRET", llm_base_url=self.llm_server.url)
        r = llm.ping(self.cfg)
        self.assertNotIn("sk-THIS-IS-SECRET", r["message"])
        self.assertIn("***", r["message"])

    def test_openai_ok(self):
        srv = self.use_llm(lambda s, u: {"x": 1}, llm_provider="openai")
        r = llm.ping(self.cfg)
        self.assertTrue(r["ok"])
        self.assertTrue(r["url"].endswith("/chat/completions"))
        self.assertEqual(srv.headers[0]["authorization"], "Bearer k")
        self.assertEqual(len(srv.calls), 1)


class PingHttpTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        from voicenote import gui
        import threading
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def post(self, body):
        import http.client
        import json
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        c.request("POST", "/api/llm/test", body=json.dumps(body), headers={
            "Host": f"127.0.0.1:{self.port}", "X-Requested-With": "voicenote", "Content-Type": "application/json"})
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def test_uses_form_values_without_saving(self):
        srv = self.use_llm(lambda s, u: ("raw", "OK"))
        self.write_config(llm_api_key="saved-key", llm_base_url="https://saved.example")   # 保存的地址是错的
        st, r = self.post({"llm_provider": "anthropic", "llm_model": "m2", "llm_base_url": srv.url, "llm_api_key": "typed-key-123"})
        self.assertEqual((st, r["ok"], r["model"], r["key_source"]), (200, True, "m2", "填写的"))
        self.assertEqual(srv.calls[0]["model"], "m2")
        self.assertEqual(srv.headers[0]["x-api-key"], "typed-key-123")
        from voicenote import config as C
        saved = C.load_config()
        self.assertEqual((saved["llm_api_key"], saved["llm_base_url"], saved["llm_model"]), ("saved-key", "https://saved.example", "m"))
        self.assertNotIn("typed-key-123", str(r))

    def test_blank_key_uses_saved_key(self):
        srv = self.use_llm(lambda s, u: ("raw", "OK"))      # 保存的 key 是 "k"
        st, r = self.post({"llm_base_url": srv.url, "llm_api_key": ""})
        self.assertTrue(r["ok"])
        self.assertEqual(r["key_source"], "已保存的")
        self.assertEqual(srv.headers[0]["x-api-key"], "k")
        st, r = self.post({"llm_base_url": srv.url, "llm_api_key": " typed "})
        self.assertEqual(srv.headers[1]["x-api-key"], "typed")

    def test_bad_values_rejected(self):
        self.assertEqual(self.post({"llm_base_url": "ftp://x"})[0], 400)
        self.assertEqual(self.post({"llm_provider": "nope"})[0], 400)
        self.assertEqual(self.post({"llm_model": 3})[0], 400)

    def test_result_is_logged(self):
        self.use_llm(lambda s, u: ("status", 401, {"error": "bad"}))
        st, r = self.post({})
        self.assertEqual((st, r["ok"]), (200, False))
        from voicenote import activity
        e = activity.recent(self.cfg)[0]
        self.assertEqual((e["op"], e["level"]), ("测试大模型连接", "error"))
        self.assertIn("API key", e["msg"])


if __name__ == "__main__":
    unittest.main()
