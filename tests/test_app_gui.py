"""网页接口：本机防护、按句子编号的修改接口与 409、设置、错误码映射"""
import http.client
import json
import threading
import unittest
from unittest.mock import patch

import helpers as h
from voicenote import gui


class GuiTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False   # 关闭时等处理请求的线程做完（它们可能还在写日志）
        self.port = self.srv.server_address[1]
        self.server_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.server_thread.start()
        self.make("t", ["第零句", "第一句", "第二句"])

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hd = {"Host": host or f"127.0.0.1:{self.port}"}
        if method != "GET":
            hd["X-Requested-With"] = "voicenote"
            hd["Content-Type"] = "application/json"
        hd.update(headers or {})
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=hd)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw

    # ---- 本机防护
    def test_rejects_foreign_host(self):
        self.assertEqual(self.call("GET", "/api/state", host="evil.example:80")[0], 403)

    def test_write_needs_custom_header_and_local_origin(self):
        # 权限拒绝会在读取请求体前关闭连接。空请求体避免 Windows 用 RST 丢掉 403。
        self.assertEqual(self.call("POST", "/api/transcripts/t/undo", headers={"X-Requested-With": "x"})[0], 403)
        self.assertEqual(self.call("POST", "/api/transcripts/t/undo", headers={"Origin": "http://evil.example"})[0], 403)

    def test_path_traversal(self):
        self.assertEqual(self.call("GET", "/api/transcripts/..%2F..%2Fetc")[0], 404)

    def test_static_files(self):
        for p in ("/", "/static/app.js", "/static/style.css"):
            self.assertEqual(self.call("GET", p)[0], 200)
        self.assertEqual(self.call("GET", "/static/../gui.py")[0], 404)

    def test_removed_live_routes_preserve_previous_recordings(self):
        live_dir = self.tmp / "live" / "20261202-120000-0000"
        live_dir.mkdir(parents=True)
        pcm = live_dir / "mic.pcm"
        pcm.write_bytes(b"\x01\x00")
        self.write_config(live_dir=str(live_dir.parent))
        saved = self.tmp / "up" / "会议录音.m4a"
        saved.parent.mkdir(exist_ok=True)
        saved.write_bytes(b"saved audio")

        self.assertEqual(self.call("GET", "/api/live")[0], 404)
        self.assertEqual(self.call("POST", f"/api/live/{live_dir.name}/discard", {"confirm": True})[0], 404)
        self.assertEqual(self.call("GET", "/static/live.js")[0], 404)
        self.assertNotIn(b'id="btn-live"', self.call("GET", "/")[1])
        self.assertNotIn("live_system_audio", self.call("GET", "/api/settings")[1])

        status, recordings = self.call("GET", "/api/recordings")
        self.assertEqual(status, 200)
        self.assertIn(str(saved), [r["path"] for r in recordings["items"]])
        self.assertEqual(saved.read_bytes(), b"saved audio")
        self.assertEqual(pcm.read_bytes(), b"\x01\x00")
        self.assertEqual(self.call("GET", "/api/transcripts/t")[0], 200)

    def test_clear_finished_jobs_uses_a_protected_delete_endpoint(self):
        path = "/api/jobs/completed"
        self.assertEqual(self.call("DELETE", path, headers={"X-Requested-With": ""})[0], 403)
        self.assertEqual(self.call("DELETE", path, headers={"Origin": "http://evil.example"})[0], 403)
        with patch.object(gui, "JOBS") as jobs:
            jobs.clear_finished.return_value = 3
            self.assertEqual(self.call("DELETE", path), (200, {"cleared": 3}))
            jobs.clear_finished.assert_called_once_with()

    def test_quit_requires_a_confirmed_local_post(self):
        path = "/api/quit"
        self.assertEqual(self.call("GET", path)[0], 404)
        self.assertEqual(self.call("POST", path, headers={"X-Requested-With": ""})[0], 403)
        self.assertEqual(self.call("POST", path, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call("POST", path, {"confirm": "true"})[0], 400)
        self.assertEqual(self.call("GET", "/api/state")[0], 200)
        with patch.object(gui, "JOBS", self.job_manager()):
            self.assertEqual(self.call("POST", path, {"confirm": True}), (200, {"ok": True}))
            self.server_thread.join(2)
            self.assertFalse(self.server_thread.is_alive())

    def test_quit_preserves_running_and_queued_transcriptions(self):
        started, finish = threading.Event(), threading.Event()

        def transcribe(*args, **kwargs):
            started.set()
            finish.wait(5)
            return str(self.tmp / "out" / "t")

        jobs = self.job_manager(run=transcribe)
        with patch.object(gui, "JOBS", jobs):
            jobs.submit([{"id": str(i), "title": str(i), "path": "unused", "duration": 1} for i in range(2)])
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(self.call("POST", "/api/quit", {"confirm": True})[0], 409)
                self.assertEqual([job["status"] for job in jobs.snapshot()], ["running", "queued"])
                self.assertEqual(self.call("GET", "/api/state")[0], 200)
            finally:
                finish.set()
                jobs.close()

    def test_quit_waits_for_an_inflight_write_to_finish(self):
        started, finish = threading.Event(), threading.Event()

        def scan(*args, **kwargs):
            started.set()
            finish.wait(5)
            return {"items": []}

        results = []
        with patch.object(gui.library, "scan", scan), patch.object(gui, "JOBS", self.job_manager()):
            syncing = threading.Thread(target=lambda: results.append(self.call("POST", "/api/sync", {})))
            syncing.start()
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(self.call("POST", "/api/quit", {"confirm": True})[0], 409)
            finally:
                finish.set()
                syncing.join(5)
            self.assertEqual(results, [(200, {"items": []})])

    def test_quit_allows_an_opening_transcript_to_finish_its_migration(self):
        started, finish = threading.Event(), threading.Event()
        original_get = gui.store.get

        def get(*args):
            started.set()
            finish.wait(5)
            return original_get(*args)

        with patch.object(gui.store, "get", get), patch.object(gui, "JOBS", self.job_manager()):
            opening = threading.Thread(target=self.call, args=("GET", "/api/transcripts/t"))
            opening.start()
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(self.call("POST", "/api/quit", {"confirm": True})[0], 409)
            finally:
                finish.set()
                opening.join(5)

    # ---- 按编号修改
    def test_get_returns_ids(self):
        st, body = self.call("GET", "/api/transcripts/t")
        self.assertEqual(st, 200)
        self.assertEqual([u["id"] for u in body["data"]["utterances"]], [0, 1, 2])

    def test_edit_by_id_and_stale_409(self):
        self.call("GET", "/api/transcripts/t")
        st, r = self.call("PATCH", "/api/transcripts/t/utterance/1", {"text": "新的", "expect": "第一句"})
        self.assertEqual(st, 200)
        self.assertEqual(r["data"]["utterances"][1]["text"], "新的")
        st, r = self.call("PATCH", "/api/transcripts/t/utterance/1", {"text": "覆盖", "expect": "第一句"})
        self.assertEqual((st, r.get("stale")), (409, True))
        self.assertEqual(self.texts("t")[1], "新的")

    def test_structure_ops(self):
        self.call("GET", "/api/transcripts/t")
        st, r = self.call("POST", "/api/transcripts/t/utterance/2/merge", {"prev": 0})
        self.assertEqual((st, r.get("stale")), (409, True))
        st, r = self.call("POST", "/api/transcripts/t/utterance/2/merge", {"prev": 1})
        self.assertEqual(st, 200)
        st, r = self.call("POST", "/api/transcripts/t/utterance/1/split", {"left": "第一", "right": "句第二句", "expect": "第一句第二句"})
        self.assertEqual(st, 200)
        self.assertEqual(self.texts("t"), ["第零句", "第一", "句第二句"])
        st, r = self.call("POST", "/api/transcripts/t/utterance/0/proofread", {})
        self.assertEqual((st, r), (200, {"ok": True}))
        st, r = self.call("POST", "/api/transcripts/t/utterance/0/delete", {})
        self.assertEqual(st, 200)
        self.assertEqual(self.call("POST", "/api/transcripts/t/utterance/77/delete", {})[0], 404)
        self.assertEqual(self.call("POST", "/api/transcripts/t/undo", {})[0], 200)

    def test_bad_requests(self):
        self.call("GET", "/api/transcripts/t")
        self.assertEqual(self.call("PATCH", "/api/transcripts/t/utterance/1", {})[0], 400)
        self.assertEqual(self.call("PATCH", "/api/transcripts/t/utterance/1", {"text": " "})[0], 400)
        self.assertEqual(self.call("PATCH", "/api/transcripts/t/utterance/abc", {"text": "x"})[0], 404)
        self.assertEqual(self.call("POST", "/api/learning/rules", {"action": "nope"})[0], 400)   # L1：不再是 404/500

    def test_rename_conflict_409(self):
        self.make("c", ["a", "b"], speaker_of=lambda i: f"S{i + 1}",
                  speakers={"S1": {"name": "周瑜", "confirmed": True}, "S2": {"name": "小乔", "confirmed": True}})
        st, r = self.call("PATCH", "/api/transcripts/c/speaker", {"speaker": "S2", "name": "周瑜"})
        self.assertEqual(st, 409)
        self.assertIn("conflict", r)
        self.assertNotIn("stale", r)

    def test_llm_not_configured_is_400(self):
        self.assertEqual(self.call("POST", "/api/transcripts/t/llm-review", {})[0], 400)

    def test_llm_failure_is_502(self):
        self.use_llm(lambda s, u: ("status", 400, {"error": "x"}))
        self.assertEqual(self.call("POST", "/api/transcripts/t/llm-review", {})[0], 502)

    def test_llm_review_over_http(self):
        self.use_llm(h.tidy_handler({"第零句": ["第零句。"]}))
        st, r = self.call("POST", "/api/transcripts/t/llm-review", {})
        self.assertEqual(st, 200)
        self.assertEqual(self.texts("t")[0], "第零句。")

    # ---- 设置
    def test_settings_roundtrip_and_secrets_hidden(self):
        st, r = self.call("PUT", "/api/settings", {"llm_api_key": "sk-secret", "llm_tidy": True})
        self.assertEqual(st, 200)
        self.assertEqual(r["llm_api_key"], {"set": True})
        self.assertNotIn("sk-secret", json.dumps(self.call("GET", "/api/settings")[1]))
        self.assertEqual(self.call("PUT", "/api/settings", {"llm_tidy": "yes"})[0], 400)
        self.assertEqual(self.call("PUT", "/api/settings", {"output_dir": "/tmp"})[0], 400)   # 不能改的项
        self.assertEqual(self.call("PUT", "/api/settings", {"llm_api_key": None})[1]["llm_api_key"], {"set": False})


if __name__ == "__main__":
    unittest.main()
