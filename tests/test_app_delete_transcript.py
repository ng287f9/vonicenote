"""删除转写稿：只删转写稿（永久），不碰「语音备忘录」里的录音"""
import http.client
import json
import threading
import unittest

import helpers as h
from voicenote import gui


class DeleteTranscriptTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.memo = self.tmp / "memos"
        self.memo.mkdir()
        self.rec = self.memo / "20261201 100000.m4a"
        self.rec.write_bytes(b"x" * 100)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def post(self, tid, body):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("POST", f"/api/transcripts/{tid}/delete", body=json.dumps(body),
                  headers={"Host": f"127.0.0.1:{self.port}", "X-Requested-With": "voicenote", "Content-Type": "application/json"})
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def exists(self, tid):
        return (self.tmp / "out" / tid / "transcript.json").exists()

    def test_deletes_the_transcript_and_leaves_the_recording(self):
        self.make("tr1", ["你好"], rec_id="abc")
        self.make("tr2", ["别的"], rec_id="def")
        st, data = self.post("tr1", {"confirm": True})
        self.assertEqual(st, 200, data)
        self.assertFalse(self.exists("tr1"))
        self.assertTrue(self.exists("tr2"))                 # 别的转写稿不动
        self.assertTrue(self.rec.exists())                  # 录音不动
        self.assertEqual(self.rec.read_bytes(), b"x" * 100)

    def test_whole_directory_goes_including_history_and_notes(self):
        d = self.make("tr1", ["你好"])
        (d / "history").mkdir()
        (d / "history" / "000001.json").write_text("{}")
        (d / "transcript.md").write_text("# x")
        self.post("tr1", {"confirm": True})
        self.assertFalse(d.exists())

    def test_needs_confirm(self):
        self.make("tr1", ["你好"])
        st, _ = self.post("tr1", {})
        self.assertEqual(st, 400)
        st, _ = self.post("tr1", {"confirm": "yes"})
        self.assertEqual(st, 400)
        self.assertTrue(self.exists("tr1"))

    def test_unknown_id_is_404(self):
        self.assertEqual(self.post("nope", {"confirm": True})[0], 404)

    def test_path_tricks_are_rejected(self):
        self.make("tr1", ["你好"])
        for tid in ("..%2F..%2Fetc", "..", "tr1%2F..%2F..%2Fhome"):
            self.assertIn(self.post(tid, {"confirm": True})[0], (400, 404))
        self.assertTrue(self.exists("tr1"))
        self.assertTrue(self.rec.exists())

    def test_symlink_pointing_elsewhere_is_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "transcript.json").write_text("{}")
        (self.tmp / "out").mkdir(exist_ok=True)
        try:   # Windows 上普通用户没有建符号链接的权限（WinError 1314），这种环境下这项没法验证
            (self.tmp / "out" / "evil").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"这个系统不允许建符号链接：{e}")
        st, _ = self.post("evil", {"confirm": True})
        self.assertEqual(st, 400)
        self.assertTrue((outside / "transcript.json").exists())

    def test_running_job_blocks_deletion(self):
        self.make("tr1", ["你好"], rec_id="abc")
        gui.JOBS._jobs.append({"id": 99, "rec_id": "abc", "status": "running", "title": "x", "path": "x"})
        try:
            st, _ = self.post("tr1", {"confirm": True})
        finally:
            gui.JOBS._jobs[:] = [j for j in gui.JOBS._jobs if j["id"] != 99]
        self.assertEqual(st, 400)
        self.assertTrue(self.exists("tr1"))

    def test_it_is_logged(self):
        self.make("tr1", ["你好"], title="会议A")
        self.post("tr1", {"confirm": True})
        from voicenote import activity
        items = activity.recent(self.cfg, 10)
        self.assertTrue(any("删除转写稿" in json.dumps(i, ensure_ascii=False) and "会议A" in json.dumps(i, ensure_ascii=False) for i in items), items)

    def test_voiceprints_of_this_transcript_are_removed(self):
        try:
            import numpy as np
            from voicenote.voiceprint import VoiceDB
        except ImportError:
            self.skipTest("没装 numpy")
        d1 = self.make("tr1", ["你好"])
        d2 = self.make("tr2", ["别的"])
        db = VoiceDB(self.cfg["db_path"])
        try:
            db.add("张三", np.ones((1, 4), dtype=np.float32), "m", str(d1.resolve()), "S1")
            db.add("李四", np.ones((1, 4), dtype=np.float32), "m", str(d2.resolve()), "S1")
            db.add("李四", np.ones((1, 4), dtype=np.float32), "m", str(d1.resolve()), "S2")
        finally:
            db.close()      # Windows 上没关的连接会让临时目录删不掉
        self.post("tr1", {"confirm": True})
        db2 = VoiceDB(self.cfg["db_path"])
        try:
            self.assertEqual({n for n, _, _ in db2.people()}, {"李四"})   # 张三只有这份转写稿的声纹，一起没了
            self.assertEqual(len(db2.rows("m")), 1)
        finally:
            db2.close()

    def test_no_voiceprint_db_is_not_created_by_deleting(self):
        self.make("tr1", ["你好"])
        self.post("tr1", {"confirm": True})
        self.assertFalse((self.tmp / "db.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
