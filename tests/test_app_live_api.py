"""实时转录的网页接口（gui.py）：本机防护、状态码、请求校验、整个流程走一遍。管理器用假的启动器 / 编码器。"""
import http.client
import json
import threading
import unittest

import helpers as h
from test_app_live import LiveCase, pcm
from voicenote import gui, live


class LiveApiTest(LiveCase):
    def setUp(self):
        super().setUp()
        self._old = gui.LIVE
        gui.LIVE = self.m
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        gui.LIVE = self._old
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

    START = {"mic": "default", "system": None, "language": "zh"}

    # ---- 本机防护
    def test_foreign_host_and_missing_header_are_refused_and_nothing_starts(self):
        self.assertEqual(self.call("GET", "/api/live", host="evil.example:80")[0], 403)
        self.assertEqual(self.call("POST", "/api/live/start", self.START, headers={"X-Requested-With": "x"})[0], 403)
        self.assertEqual(self.call("POST", "/api/live/start", self.START, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.launcher.argvs, [])
        self.assertEqual(self.m._active, {})

    # ---- 流程
    def test_full_flow(self):
        st, devs = self.call("GET", "/api/live/devices")
        self.assertEqual(st, 200)
        self.assertEqual(devs["mics"], ["MacBook Air麦克风", "BlackHole 2ch"])
        self.assertEqual(self.call("GET", "/api/live")[1], {"session": None})

        st, r = self.call("POST", "/api/live/start", {**self.START, "title": "周会"})
        self.assertEqual(st, 200, r)
        sid = r["session"]["sid"]
        self.assertEqual(r["session"]["state"], "recording")

        st, r = self.call("GET", "/api/live")
        self.assertEqual((st, r["session"]["sid"], r["session"]["state"]), (200, sid, "recording"))
        st, r = self.call("GET", f"/api/live/{sid}?since=0")
        self.assertEqual((st, r["session"]["sources"]["mic"]["alive"]), (200, True))

        with open(self.sess_dir(sid) / "mic.pcm", "ab") as f:
            f.write(pcm(3))
        st, r = self.call("POST", f"/api/live/{sid}/stop", {})
        self.assertEqual(st, 200, r)
        self.assertTrue(r["path"].endswith("周会.m4a"))
        self.assertEqual(r["job_id"], 7)
        self.assertEqual(self.call("GET", "/api/live")[1]["session"]["state"], "done")

    def test_second_start_is_409(self):
        self.call("POST", "/api/live/start", self.START)
        st, r = self.call("POST", "/api/live/start", self.START)
        self.assertEqual(st, 409)
        self.assertIn("已经有一段", r["error"])

    def test_bad_requests_are_400_and_start_nothing(self):
        for body in ({"mic": "evil"}, {"mic": None, "system": None}, {"language": "zh; ls"}, {"num_speakers": 99}, {"mic": "default", "system": "device:nope"}):
            st, r = self.call("POST", "/api/live/start", body)
            self.assertEqual(st, 400, (body, r))
            self.assertIn("error", r)
        self.assertEqual(self.launcher.argvs, [])
        self.assertEqual(self.holds, [])

    def test_discard_needs_confirm(self):
        sid = self.call("POST", "/api/live/start", self.START)[1]["session"]["sid"]
        self.assertEqual(self.call("POST", f"/api/live/{sid}/discard", {})[0], 400)
        self.assertEqual(self.call("POST", f"/api/live/{sid}/discard", {"confirm": "true"})[0], 400)
        self.assertTrue((self.sess_dir(sid) / "mic.pcm").exists())
        self.assertEqual(self.call("POST", f"/api/live/{sid}/discard", {"confirm": True})[0], 200)
        self.assertFalse((self.sess_dir(sid) / "mic.pcm").exists())

    def test_bad_sids_are_rejected(self):
        for sid in ("..%2F..%2Fetc", "nope", "20261202-103000-ab12", "20261202-103000-AB12"):
            for method, path in (("GET", f"/api/live/{sid}"), ("POST", f"/api/live/{sid}/stop"), ("POST", f"/api/live/{sid}/discard")):
                st, r = self.call(method, path, {"confirm": True} if method == "POST" else None)
                self.assertIn(st, (200, 400, 404), (path, st))
                if method == "GET" and st == 200:
                    self.assertEqual(r, {"session": None})       # 格式对但不存在
        self.assertEqual(self.launcher.argvs, [])

    def test_failed_save_is_400_with_the_reason_and_the_pcm_survives(self):
        sid = self.call("POST", "/api/live/start", self.START)[1]["session"]["sid"]
        self.encode_error = "ffmpeg 坏了"
        st, r = self.call("POST", f"/api/live/{sid}/stop", {})
        self.assertEqual(st, 400)
        self.assertIn("ffmpeg 坏了", r["error"])
        self.assertTrue((self.sess_dir(sid) / "mic.pcm").exists())

    def test_state_says_whether_live_is_supported(self):
        self.assertIn("live_supported", self.call("GET", "/api/state")[1])

    def test_since_must_be_a_number(self):
        self.assertEqual(self.call("GET", "/api/live?since=abc")[0], 400)

    def test_no_since_means_no_text_in_the_response(self):
        sid = self.call("POST", "/api/live/start", self.START)[1]["session"]["sid"]
        with open(self.sess_dir(sid) / "text.jsonl", "w", encoding="utf-8") as f:
            f.write('{"i": 0, "start": 1, "end": 2, "text": "很长"}\n')
        r = self.call("GET", f"/api/live/{sid}")[1]["session"]
        self.assertEqual((r["segments"], r["next"]), ([], 1))
        r = self.call("GET", f"/api/live/{sid}?since=0")[1]["session"]
        self.assertEqual([x["text"] for x in r["segments"]], ["很长"])


if __name__ == "__main__":
    unittest.main()
