"""大模型网关出错（502、超时、中途断开）时：报错说清楚是哪一种；AI 核对不因为一块失败就整份白做"""
import json
import re
import unittest

import helpers as h
from voicenote import activity, llm, store, tidy


def lines_of(user):
    return re.findall(r"\[#(\d+)\] (.*)", user)


class PostTest(h.AppTestCase):
    def test_user_agent_is_not_python_urllib(self):
        srv = self.use_llm(lambda s, u: ("raw", "OK"))
        llm.complete(self.cfg, "s", "u")
        self.assertTrue(srv.headers[0]["user-agent"].startswith("VoiceNote/"))

    def test_502_is_retried_and_explained(self):
        srv = self.use_llm(lambda s, u: ("status", 502, {"error": "upstream bad gateway"}))
        with self.assertRaises(llm.LLMError) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertEqual(len(srv.calls), 3)
        msg = str(cm.exception)
        self.assertIn("HTTP 502", msg)
        self.assertIn("upstream bad gateway", msg)
        self.assertIn("试了 3 次", msg)
        self.assertRegex(msg, r"请求 \d+ KB")
        self.assertTrue(llm.transient(cm.exception))

    def test_gateway_message_is_readable(self):
        self.use_llm(lambda s, u: ("status", 502, {"error": "娇娇姐 (deepseek-v4.1-flash) 返回 502"}))
        with self.assertRaises(llm.LLMError) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertIn("娇娇姐 (deepseek-v4.1-flash) 返回 502", str(cm.exception))
        self.assertNotIn("\\u", str(cm.exception))
        self.use_llm(lambda s, u: ("status", 400, {"error": {"type": "invalid_request_error", "message": "max_tokens too large"}}))
        with self.assertRaises(llm.LLMError) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertIn("max_tokens too large（invalid_request_error）", str(cm.exception))

    def test_502_then_ok(self):
        n = {"i": 0}

        def handler(s, u):
            n["i"] += 1
            return ("status", 502, {"error": "x"}) if n["i"] == 1 else ("raw", "OK")
        self.use_llm(handler)
        self.assertEqual(llm.complete(self.cfg, "s", "u"), "OK")

    def test_slow_5xx_is_not_retried(self):
        old = llm.SLOW_FAIL
        llm.SLOW_FAIL = 0.2
        try:
            srv = self.use_llm(lambda s, u: ("sleep", 0.4, ("status", 504, {"error": "gateway timeout"})))
            with self.assertRaises(llm.LLMError):
                llm.complete(self.cfg, "s", "u")
        finally:
            llm.SLOW_FAIL = old
        self.assertEqual(len(srv.calls), 1)

    def test_timeout_is_not_retried(self):
        srv = self.use_llm(lambda s, u: ("sleep", 1.5, ("raw", "late")))
        with self.assertRaises(llm.LLMError) as cm:
            llm.complete(self.cfg, "s", "u", timeout=0.3)
        self.assertEqual(cm.exception.kind, "timeout")
        self.assertIn("超时", str(cm.exception))
        self.assertEqual(len(srv.calls), 1)

    def test_dropped_connection_is_transient(self):
        srv = self.use_llm(lambda s, u: ("drop",))
        with self.assertRaises(llm.LLMError) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertEqual(cm.exception.kind, "connect")
        self.assertTrue(llm.transient(cm.exception))
        self.assertEqual(len(srv.calls), 3)

    def test_auth_error_is_not_transient(self):
        self.use_llm(lambda s, u: ("status", 401, {"error": "bad key"}))
        with self.assertRaises(llm.LLMError) as cm:
            llm.complete(self.cfg, "s", "u")
        self.assertFalse(llm.transient(cm.exception))


class BatchTest(unittest.TestCase):
    def err(self, status=502):
        return llm.LLMError(f"HTTP {status}", status=status, kind="http")

    def test_big_chunk_fails_small_ones_succeed(self):
        def fn(chunk):
            if len(chunk) > 2:
                raise self.err()
            return chunk
        b = llm.Batch()
        out = b.run(fn, list(range(8)))
        self.assertEqual(sorted(x for part, _ in out for x in part), list(range(8)))
        self.assertEqual(b.finish(), [])

    def test_one_bad_line_is_skipped_rest_done(self):
        def fn(chunk):
            if 3 in chunk:
                raise self.err()
            return chunk
        seen = []
        b = llm.Batch(max_depth=5, on_error=lambda c, e: seen.append(list(c)))
        done = [x for part, _ in b.run(fn, list(range(8))) for x in part]
        self.assertEqual(sorted(done + b.finish()), list(range(8)))
        self.assertEqual(b.finish(), [3])
        self.assertEqual(seen, [[3]])

    def test_bad_line_at_the_start_does_not_stop_everything(self):
        def fn(chunk):
            if 0 in chunk:
                raise self.err()
            return chunk
        b = llm.Batch()
        b.run(fn, list(range(16)))
        b.run(fn, list(range(16, 32)))
        self.assertFalse(b.stopped)
        self.assertLessEqual(len(b.finish()), 2)

    def test_gateway_down_costs_few_requests(self):
        calls = []

        def fn(chunk):
            calls.append(len(chunk))
            raise self.err()
        b = llm.Batch()
        for k in range(10):                      # 10 块，每块 20 句
            b.run(fn, list(range(k * 20, k * 20 + 20)))
        self.assertTrue(b.stopped)
        self.assertLessEqual(len(calls), 10)
        with self.assertRaises(llm.LLMError) as cm:
            b.finish()
        self.assertIn("看起来不可用", str(cm.exception))

    def test_slow_failures_hit_the_time_budget(self):
        import time as _t
        calls = []

        def fn(chunk):
            calls.append(chunk)
            _t.sleep(0.05)
            raise self.err()
        b = llm.Batch(max_fail_secs=0.12, max_streak=99)
        for k in range(10):
            b.run(fn, [k, k + 100])
        self.assertTrue(b.stopped)
        self.assertLessEqual(len(calls), 4)

    def test_streak_stops_asking(self):
        calls = []

        def fn(chunk):
            calls.append(chunk)
            raise self.err()
        b = llm.Batch(max_depth=0, max_streak=3)
        b.run(lambda c: ["ok"], ["a"])
        for c in ("b", "c", "d", "e", "f"):
            b.run(fn, [c])
        self.assertEqual(len(calls), 3)               # 第 3 次失败后不再去问
        self.assertEqual(b.finish(), ["b", "c", "d", "e", "f"])   # 但前面成功的不丢，后面的记为没做

    def test_all_failed_raises(self):
        b = llm.Batch(max_depth=0)
        b.run(lambda c: (_ for _ in ()).throw(self.err()), ["a"])
        with self.assertRaises(llm.LLMError):
            b.finish()

    def test_non_transient_raises_immediately(self):
        b = llm.Batch()
        with self.assertRaises(llm.LLMError):
            b.run(lambda c: (_ for _ in ()).throw(self.err(401)), [1, 2, 3])


class ReviewTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.make("t", [f"嗯 第{i}句" for i in range(12)], title="长会议")
        store.get(self.cfg, "t")

    def test_one_bad_sentence_does_not_spoil_the_rest(self):
        """网关只要请求里有某一句就 502（比如那一句触发了上游的问题）：其余的照常整理、保存"""
        def handler(system, user):
            if user.startswith("Lines:"):
                if any(t == "嗯 第5句" for _, t in lines_of(user)):
                    return ("status", 502, {"error": "upstream 502"})
                return {"items": [{"id": int(i), "sentences": [t.replace("嗯 ", "") + "。"]} for i, t in lines_of(user)]}
            return {"fixes": []}
        self.use_llm(handler)
        r = store.llm_review(self.cfg, "t")
        texts = self.texts("t")
        self.assertEqual(texts[5], "嗯 第5句")
        done = sum(t.endswith("。") for t in texts)
        self.assertGreaterEqual(done, 10)                 # 只隔离掉出问题的那一两句
        self.assertEqual(r["skipped"]["tidy"], 12 - done)
        self.assertIn("HTTP 502", r["skipped"]["reason"])
        errs = activity.recent(self.cfg, errors_only=True)
        self.assertTrue(errs and errs[0]["op"] == "AI 核对 · 整理口语" and errs[0]["target"] == "长会议")
        store.undo(self.cfg, "t")      # 部分完成的结果也能整批撤销
        self.assertEqual(self.texts("t")[0], "嗯 第0句")

    def test_big_request_502_small_ok(self):
        """网关对大请求 502（比如上游超时），拆小就能过：全部做完，不报“没完成”"""
        def handler(system, user):
            if user.startswith("Lines:"):
                ls = lines_of(user)
                if len(ls) > 3:
                    return ("status", 502, {"error": "upstream timeout"})
                return {"items": [{"id": int(i), "sentences": [t.replace("嗯 ", "") + "。"]} for i, t in ls]}
            return {"fixes": []}
        old = tidy.CHUNK_CHARS
        tidy.CHUNK_CHARS = 10_000          # 12 句一块
        try:
            self.use_llm(handler)
            r = store.llm_review(self.cfg, "t")
        finally:
            tidy.CHUNK_CHARS = old
        self.assertIsNone(r["skipped"])
        self.assertTrue(all(t.endswith("。") for t in self.texts("t")))

    def test_gateway_down_reports_error_and_changes_nothing(self):
        self.use_llm(lambda s, u: ("status", 502, {"error": "bad gateway"}))
        before = self.texts("t")
        with self.assertRaises(llm.LLMError) as cm:
            store.llm_review(self.cfg, "t")
        self.assertIn("HTTP 502", str(cm.exception))
        self.assertEqual(self.texts("t"), before)
        self.assertEqual(self.load("t").get("rev"), 0)

    def test_proofread_step_failing_keeps_tidy_results(self):
        from voicenote import learning
        learning.rule_action(self.cfg, "term", "", "DSG")    # 有学习记录，才会做核对这一步

        def handler(system, user):
            if user.startswith("Lines:"):
                return {"items": [{"id": int(i), "sentences": [t.replace("嗯 ", "") + "。"]} for i, t in lines_of(user)]}
            return ("status", 502, {"error": "bad gateway"})
        self.use_llm(handler)
        r = store.llm_review(self.cfg, "t")
        self.assertTrue(all(t.endswith("。") for t in self.texts("t")))
        self.assertEqual(r["skipped"]["tidy"], 0)
        self.assertEqual(r["skipped"]["proofread"], 12)


class ReviewHttpTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        import threading
        from voicenote import gui
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.make("t", ["嗯 好", "嗯 行"], title="周会")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def post(self, path):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("POST", path, body="{}", headers={"Host": f"127.0.0.1:{self.port}", "X-Requested-With": "voicenote",
                                                    "Content-Type": "application/json"})
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def test_partial_result_is_returned_and_logged(self):
        def handler(system, user):
            if user.startswith("Lines:"):
                if "嗯 行" in user:
                    return ("status", 502, {"error": "bad gateway"})
                return {"items": [{"id": int(i), "sentences": ["好。"]} for i, _ in lines_of(user)]}
            return {"fixes": []}
        self.use_llm(handler)
        st, r = self.post("/api/transcripts/t/llm-review")
        self.assertEqual(st, 200)
        self.assertEqual(r["skipped"]["tidy"], 1)
        info = [e for e in activity.recent(self.cfg) if e["op"] == "AI 核对"][0]
        self.assertIn("没有全部完成", info["msg"])

    def test_total_failure_is_502_with_detail(self):
        self.use_llm(lambda s, u: ("status", 502, {"error": "magpie upstream 502"}))
        st, r = self.post("/api/transcripts/t/llm-review")
        self.assertEqual(st, 502)
        self.assertIn("magpie upstream 502", r["error"])
        self.assertIn("试了 3 次", r["error"])


if __name__ == "__main__":
    unittest.main()
