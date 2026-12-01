"""转录文字导出为 Markdown：复制 / 下载的内容"""
import http.client
import threading
import unittest
from urllib.parse import unquote

import helpers as h
from voicenote import store
from voicenote import transcript as T


class ExportMdTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.make("t", ["我们开始吧。", "好的，先看预算。"], title="周会",
                  speaker_of=lambda i: "S1" if i == 0 else "S2",
                  speakers={"S1": {"name": "周瑜", "confirmed": True}, "S2": {"name": "小乔", "confirmed": True}},
                  recorded="2026-11-30T07:05:00", duration=125)

    def md(self, **kw):
        return T.export_md(self.load("t"), **kw)

    def test_format(self):
        self.assertEqual(self.md(), "\n".join([
            "# 周会", "", "> 2026-11-30 07:05 · 参与者：周瑜、小乔 · 时长：00:02:05", "",
            "**[00:00:00] 周瑜：** 我们开始吧。", "", "**[00:00:10] 小乔：** 好的，先看预算。", ""]))

    def test_without_timestamps(self):
        self.assertIn("**周瑜：** 我们开始吧。", self.md(timestamps=False))
        self.assertNotIn("[00:", self.md(timestamps=False))

    def test_has_no_internal_details(self):
        md = self.md()
        self.assertNotIn(str(self.tmp), md)       # 本机路径
        self.assertNotIn("引擎", md)

    def test_uses_edited_names_and_text(self):
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 1, "好的，先看人员。")
        store.rename_speaker(self.cfg, "t", "S2", "大乔")
        md = self.md()
        self.assertIn("大乔：** 好的，先看人员。", md)
        self.assertNotIn("小乔", md)

    def test_empty_speakers_and_no_title(self):
        md = T.export_md({"utterances": [], "speakers": {}, "source": "/x/录音1.m4a"})
        self.assertEqual(md, "# 录音1\n\n> 时长：00:00:00\n")      # 不会因为缺字段而报错


class ExportHttpTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        from voicenote import gui
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.make("t", ["第一句", "第二句"], title="周会 / 草稿")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def get(self, path, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": host or f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        body = r.read().decode("utf-8")
        hd = dict(r.getheaders())
        c.close()
        return r.status, body, hd

    def test_text_and_download(self):
        st, body, hd = self.get("/api/transcripts/t/export")
        self.assertEqual(st, 200)
        self.assertIn("text/markdown", hd["Content-Type"])
        self.assertNotIn("Content-Disposition", hd)
        self.assertIn("**[00:00:00] 周瑜：** 第一句", body)
        st, body2, hd = self.get("/api/transcripts/t/export?download=1")
        self.assertEqual(body2, body)
        self.assertTrue(hd["Content-Disposition"].startswith("attachment; filename*=UTF-8''"))
        name = unquote(hd["Content-Disposition"].split("''", 1)[1])
        self.assertTrue(name.endswith(".transcript.md"))
        self.assertNotIn("/", name)               # 标题里的斜杠不能进文件名

    def test_timestamps_off(self):
        self.assertNotIn("[00:", self.get("/api/transcripts/t/export?timestamps=0")[1])

    def test_unknown_and_foreign_host(self):
        self.assertEqual(self.get("/api/transcripts/nope/export")[0], 404)
        self.assertEqual(self.get("/api/transcripts/t/export", host="evil.example")[0], 403)


if __name__ == "__main__":
    unittest.main()
