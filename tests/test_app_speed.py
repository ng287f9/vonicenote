"""AI 核对的速度：几块同时问、进度、跳过已经整理过的句子、单独的核对模型、附加请求参数（关掉思考）"""
import json
import re
import threading
import time
import unittest

import helpers as h
from voicenote import gui, llm, store, tidy
from test_app_budget import WORKBUDDY


def tidy_reply(user, delay=0.0):
    time.sleep(delay)
    return {"items": [{"id": int(i), "sentences": [t.replace("嗯 ", "") + "。"]} for i, t in re.findall(r"\[#(\d+)\] (.*)", user)]}


class ConcurrencyTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.old = tidy.CHUNK_CHARS
        tidy.CHUNK_CHARS = 60           # 每块两三句，24 句 ≈ 10 块
        self.make("t", [f"嗯 这是第{i}句话" for i in range(24)])
        store.get(self.cfg, "t")

    def tearDown(self):
        tidy.CHUNK_CHARS = self.old
        super().tearDown()

    def run_review(self, n):
        live, peak = [0], [0]
        lock = threading.Lock()

        def handler(system, user):
            if not user.startswith("Lines:"):
                return {"fixes": []}
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            try:
                return tidy_reply(user, 0.15)
            finally:
                with lock:
                    live[0] -= 1
        self.use_llm(handler, llm_concurrency=n)
        t0 = time.time()
        r = store.llm_review(self.cfg, "t")
        return time.time() - t0, peak[0], r

    def test_parallel_is_faster_and_bounded(self):
        slow, peak1, _ = self.run_review(1)
        store.undo(self.cfg, "t")
        for u in self.load("t")["utterances"]:
            assert u["text"].startswith("嗯")
        self.setUp_again()
        fast, peak4, r = self.run_review(4)
        self.assertEqual(peak1, 1)
        self.assertLessEqual(peak4, 4)
        self.assertGreaterEqual(peak4, 3)
        self.assertLess(fast, slow / 2)
        self.assertTrue(all(t.endswith("。") for t in self.texts("t")))
        self.assertIsNone(r["skipped"])

    def setUp_again(self):   # 撤销后 tidy_ok 还在，清掉，让第二次也整份做
        d = self.load("t")
        for u in d["utterances"]:
            u.pop("tidy_ok", None)
        from voicenote import transcript as T
        T.save(self.tmp / "out" / "t", d)
        self.llm_server.close()

    def test_first_chunk_alone_then_parallel(self):
        """第一块先单独问：带思考的模型要调大额度时，只浪费一次，不是几块同时浪费"""
        hold = {}
        calls = []

        def handler(system, user):
            mt = hold["srv"].local.body["max_tokens"]
            calls.append(mt)
            if not user.startswith("Lines:"):
                return {"fixes": []}
            return WORKBUDDY if mt < 10000 else tidy_reply(user)
        from test_app_budget import workbuddy  # noqa: F401
        hold["srv"] = self.use_llm(handler, llm_concurrency=4)
        store.llm_review(self.cfg, "t")
        self.assertEqual(calls.count(4096), 1)


class OutOfBudgetStopsFastTest(h.AppTestCase):
    def test_gateway_ignoring_max_tokens_fails_fast(self):
        """用户这次的情况：每次都 “limit was 4096”。以前拆小重问、累计白等了 345 秒；现在问两次就停，并说清楚怎么改"""
        srv = self.use_llm(lambda s, u: WORKBUDDY)
        self.make("t", [f"嗯 第{i}句" for i in range(40)])
        store.get(self.cfg, "t")
        with self.assertRaises(llm.LLMOutOfBudget) as cm:
            store.llm_review(self.cfg, "t")
        self.assertEqual(len(srv.calls), 2)        # 4096 一次、16384 一次，不再拆小、不再并发地一块块白等
        self.assertIn("网关没有按我们发的 max_tokens", str(cm.exception))
        self.assertEqual(self.load("t")["rev"], 0)


class ProgressTest(h.AppTestCase):
    def test_progress_endpoint(self):
        old = tidy.CHUNK_CHARS
        tidy.CHUNK_CHARS = 40
        gate, seen = threading.Event(), []

        def handler(system, user):
            if user.startswith("Lines:"):
                seen.append(1)
                if len(seen) == 3:
                    gate.wait(5)
                return tidy_reply(user)
            return {"fixes": []}
        self.use_llm(handler, llm_concurrency=1, llm_review_model="fast-model")
        self.make("t", [f"嗯 这是第{i}句话" for i in range(12)])
        store.get(self.cfg, "t")
        srv = gui.make_server(0)
        srv.daemon_threads = False
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        th = threading.Thread(target=lambda: store.llm_review(self.cfg, "t"))
        try:
            th.start()
            import http.client
            for _ in range(100):
                if len(seen) >= 3:
                    break
                time.sleep(0.02)
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/api/transcripts/t/llm-review/progress", headers={"Host": f"127.0.0.1:{port}"})
            p = json.loads(c.getresponse().read())
            c.close()
            self.assertTrue(p["running"])
            self.assertEqual(p["step"], "整理口语")
            self.assertEqual(p["model"], "fast-model")
            self.assertGreaterEqual(p["done"], 2)
            self.assertGreater(p["total"], p["done"])
            with self.assertRaises(ValueError):          # 同一份稿子不能同时跑两次
                store.llm_review(self.cfg, "t")
        finally:
            gate.set()
            th.join(10)
            tidy.CHUNK_CHARS = old
            srv.shutdown()
            srv.server_close()
        self.assertEqual(store.review_progress("t"), {"running": False})


class SkipAlreadyTidiedTest(h.AppTestCase):
    def test_second_run_only_does_the_rest(self):
        def handler(system, user):
            if user.startswith("Lines:"):
                if "嗯 第3句" in user:
                    return ("status", 502, {"error": "upstream"})
                return tidy_reply(user)
            return {"fixes": []}
        self.use_llm(handler)
        self.make("t", [f"嗯 第{i}句" for i in range(8)] + ["已经很好了。"])
        store.get(self.cfg, "t")
        r1 = store.llm_review(self.cfg, "t")
        self.assertEqual(r1["skipped"]["tidy"], 1)
        self.llm_server.close()
        sent = []

        def handler2(system, user):
            if user.startswith("Lines:"):
                sent.extend(t for _, t in re.findall(r"\[#(\d+)\] (.*)", user))
                return tidy_reply(user)
            return {"fixes": []}
        self.use_llm(handler2)
        store.edit_utterance(self.cfg, "t", 0, "嗯 我又改了第0句")
        r2 = store.llm_review(self.cfg, "t")
        self.assertEqual(sorted(sent), ["嗯 我又改了第0句", "嗯 第3句"])   # 只补没做成的、和你改过的
        self.assertEqual(r2["already"], 7)
        self.assertIsNone(r2["skipped"])

    def test_marking_does_not_bump_rev_when_nothing_changed(self):
        same = lambda u: {"items": [{"id": int(i), "sentences": [t]} for i, t in re.findall(r"\[#(\d+)\] (.*)", u)]}
        self.use_llm(lambda s, u: same(u) if u.startswith("Lines:") else {"fixes": []})
        self.make("t", ["已经很好了。"])
        store.get(self.cfg, "t")
        store.llm_review(self.cfg, "t")
        d = self.load("t")
        self.assertEqual(d["rev"], 0)
        self.assertEqual(d["utterances"][0]["tidy_ok"], "已经很好了。")


class ModelAndExtraTest(h.AppTestCase):
    def test_review_model_used_for_review_only(self):
        srv = self.use_llm(lambda s, u: tidy_reply(u) if u.startswith("Lines:") else {"fixes": []}, llm_review_model="fast")
        self.make("t", ["嗯 好"])
        store.get(self.cfg, "t")
        store.llm_review(self.cfg, "t")
        self.assertEqual({c["model"] for c in srv.calls}, {"fast"})
        llm.complete(self.cfg, "s", "u")          # 摘要等仍用主模型
        self.assertEqual(srv.calls[-1]["model"], "m")

    def test_extra_body_is_sent_but_cannot_override_core_fields(self):
        srv = self.use_llm(lambda s, u: ("raw", "OK"),
                           llm_extra_body=json.dumps({"thinking": {"type": "disabled"}, "model": "evil", "max_tokens": 1}))
        llm.complete(self.cfg, "s", "u")
        c = srv.calls[0]
        self.assertEqual(c["thinking"], {"type": "disabled"})
        self.assertEqual((c["model"], c["max_tokens"]), ("m", 4096))

    def test_extra_body_openai(self):
        srv = self.use_llm(lambda s, u: {"a": 1}, llm_provider="openai", llm_extra_body='{"enable_thinking": false}')
        llm.complete(self.cfg, "s", "u")
        self.assertIs(srv.calls[0]["enable_thinking"], False)

    def test_settings_validation(self):
        gui.apply_settings({"llm_extra_body": ' {"reasoning_effort": "low"} ', "llm_concurrency": "8", "llm_review_model": "deepseek-chat"})
        from voicenote import config as C
        c = C.load_config()
        self.assertEqual((json.loads(c["llm_extra_body"]), c["llm_concurrency"], c["llm_review_model"]),
                         ({"reasoning_effort": "low"}, 8, "deepseek-chat"))
        gui.apply_settings({"llm_extra_body": ""})
        for bad in ({"llm_extra_body": "{oops"}, {"llm_extra_body": "[1]"}, {"llm_concurrency": "0"}, {"llm_concurrency": "99"}):
            with self.assertRaises(ValueError):
                gui.apply_settings(bad)


if __name__ == "__main__":
    unittest.main()
