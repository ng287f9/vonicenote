"""日志：关键操作和所有报错都记下来，最新的在最上面；密钥不进日志；别的网页不能往里写"""
import contextlib
import http.client
import io
import json
import threading
import time
import unittest

import helpers as h
from voicenote import activity, gui, library
from voicenote.jobs import JobManager


class LogHttpTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False   # 关闭时等处理请求的线程做完（它们可能还在写日志）
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.make("t", ["嗯 第一句", "第二句"], title="周会")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hd = {"Host": host or f"127.0.0.1:{self.port}"}
        if method != "GET":
            hd.update({"X-Requested-With": "voicenote", "Content-Type": "application/json"})
        hd.update(headers or {})
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=hd)
        try:
            r = c.getresponse()
        except (ConnectionAbortedError, http.client.RemoteDisconnected, ConnectionResetError):
            # 非法 Host / Origin 时服务端直接 close_connection：Windows 上客户端偶发拿到连接中止
            # 而不是 403，这和拒绝写入是等价的（本用例只关心「写不进去」）。
            c.close()
            return 403, {}
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data

    def log(self, errors=False):
        return self.call("GET", "/api/activity" + ("?errors=1" if errors else ""))[1]["items"]

    def test_ai_review_is_logged_with_result_and_target(self):
        self.use_llm(h.tidy_handler({"嗯 第一句": ["第一句。"]}))
        self.assertEqual(self.call("POST", "/api/transcripts/t/llm-review", {})[0], 200)
        e = self.log()[0]
        self.assertEqual((e["op"], e["level"], e["target"]), ("AI 核对", "info", "周会"))
        self.assertIn("整理 1 句", e["msg"])
        self.assertIn("secs", e)

    def test_failures_are_logged_as_errors(self):
        self.call("POST", "/api/transcripts/t/llm-review", {})                       # 没配置大模型 → 400
        self.use_llm(lambda s, u: ("status", 400, {"error": "bad key"}))
        self.call("POST", "/api/transcripts/t/llm-review", {})                       # 大模型出错 → 502
        self.call("GET", "/api/transcripts/t")
        self.call("PATCH", "/api/transcripts/t/utterance/1", {"text": "x", "expect": "旧的"})   # 页面过期 → 409
        errs = self.log(errors=True)
        self.assertEqual([e["op"] for e in errs], ["修改句子", "AI 核对", "AI 核对"])   # 最新的在最上面
        self.assertIn("还没有配置大模型", errs[2]["msg"])
        self.assertIn("HTTP 400", errs[1]["msg"])
        self.assertEqual(errs[0]["target"], "周会")

    def test_ordinary_edits_are_not_logged(self):
        self.call("GET", "/api/transcripts/t")
        self.call("PATCH", "/api/transcripts/t/utterance/1", {"text": "改了"})
        self.call("POST", "/api/transcripts/t/undo", {})
        self.assertEqual(self.log(), [])

    def test_merge_confirmation_is_not_an_error(self):
        self.make("c", ["a", "b"], speaker_of=lambda i: f"S{i + 1}",
                  speakers={"S1": {"name": "甲", "confirmed": True}, "S2": {"name": "乙", "confirmed": True}})
        self.assertEqual(self.call("PATCH", "/api/transcripts/c/speaker", {"speaker": "S2", "name": "甲"})[0], 409)
        self.assertEqual(self.log(), [])

    def test_sync_logged_and_warnings_become_errors(self):
        orig = library.scan
        library.scan = lambda cfg, **kw: {"items": [{"id": "a"}, {"id": "b"}], "warnings": ["找不到语音备忘录文件夹"], "new_count": 1}
        try:
            self.call("POST", "/api/sync")
        finally:
            library.scan = orig
        items = self.log()
        self.assertEqual([(e["op"], e["level"]) for e in items], [("同步 iCloud 录音", "info"), ("同步 iCloud 录音", "error")])
        self.assertIn("共 2 条录音，1 条新的", items[0]["msg"])

    def test_settings_logged_without_secret_values(self):
        self.call("PUT", "/api/settings", {"llm_api_key": "sk-very-secret", "llm_tidy": True, "self_name": "小乔"})
        raw = json.dumps(self.log(), ensure_ascii=False)
        self.assertNotIn("sk-very-secret", raw)
        self.assertIn("llm_api_key（已更新）", raw)
        self.assertIn("self_name = 小乔", raw)

    def test_client_errors_can_be_reported(self):
        self.assertEqual(self.call("POST", "/api/activity", {"message": "无法播放：NotSupportedError"})[0], 200)
        e = self.log()[0]
        self.assertEqual((e["op"], e["level"]), ("界面", "error"))
        self.assertEqual(self.call("POST", "/api/activity", {"message": " "})[0], 400)

    def test_foreign_pages_cannot_write_the_log(self):
        self.call("POST", "/api/activity", {"message": "spam"}, headers={"Origin": "http://evil.example"})
        self.call("POST", "/api/activity", {"message": "spam"}, host="evil.example")
        self.assertEqual(self.log(), [])

    def test_internal_error_logged_with_detail(self):
        orig = gui.store.list_transcripts
        gui.store.list_transcripts = lambda cfg: 1 / 0
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                st, body = self.call("GET", "/api/transcripts")
        finally:
            gui.store.list_transcripts = orig
        self.assertEqual(st, 500)
        e = self.log(errors=True)[0]
        self.assertEqual(e["op"], "读取转写稿列表")
        self.assertIn("ZeroDivisionError", e["msg"])

    def test_startup_warnings_are_sent_to_the_page(self):
        gui.STARTUP_WARNINGS[:] = ["数据在程序目录里"]
        try:
            self.assertEqual(self.call("GET", "/api/state")[1]["warnings"], ["数据在程序目录里"])
        finally:
            gui.STARTUP_WARNINGS[:] = []


class JobLogTest(h.AppTestCase):
    def wait(self, jm, status):
        for _ in range(100):
            if all(j["status"] == status for j in jm.snapshot()):
                return
            time.sleep(0.05)

    def test_done_failed_and_warnings_are_logged(self):
        out = self.make("x", ["a", "b"])

        def ok(path, cfg, progress, **kw):
            progress("⚠ 大模型整理口语失败（不影响转写）：timeout")
            return str(out)

        jm = JobManager(run=ok)
        jm.submit([{"id": "r1", "title": "周会录音", "path": "/x.m4a"}])
        self.wait(jm, "done")

        def bad(path, cfg, progress, **kw):
            raise RuntimeError("ffmpeg 不见了")

        jm2 = JobManager(run=bad)
        with contextlib.redirect_stderr(io.StringIO()):
            jm2.submit([{"id": "r2", "title": "访谈", "path": "/y.m4a"}])
            self.wait(jm2, "failed")
        items = activity.recent(self.cfg)
        self.assertEqual([(e["op"], e["level"], e["target"]) for e in items],
                         [("转录失败", "error", "访谈"), ("转录完成", "info", "周会录音"), ("转录", "error", "周会录音")])
        self.assertIn("2 句", items[1]["msg"])
        self.assertIn("ffmpeg 不见了", items[0]["msg"])


if __name__ == "__main__":
    unittest.main()
