"""校核工具：清单隐藏、句子多选删除、查找替换、重新转录预览与合并时间轴"""
import http.client
import json
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import helpers as h
from voicenote import editing, gui, store
from voicenote import transcript as T


def make_wav(path, seconds=30.0, rate=1000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))


class ReviewToolsTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        self.server_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.server_thread.start()
        self.make("t", ["今天开会", "明天开会", "后天休息"])

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hd = {"Host": f"127.0.0.1:{self.port}"}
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

    # ---- 合并句子：时间轴必须一起合并
    def test_merge_updates_timeline_and_drops_stale_words(self):
        self.make("m", [
            {"text": "甲", "start": 10, "end": 12, "words": [{"w": "甲", "s": 10, "e": 12}]},
            {"text": "乙", "start": 12, "end": 20, "words": [{"w": "乙", "s": 12, "e": 20}]},
        ])
        store.get(self.cfg, "m")
        r = store.merge_with_previous(self.cfg, "m", 1, prev=0)
        u = r["data"]["utterances"][0]
        self.assertEqual(u["text"], "甲乙")
        self.assertEqual((u["start"], u["end"]), (10, 20))
        self.assertNotIn("words", u)

    # ---- 待转录清单：只隐藏，不删除源音频
    def test_hide_pending_keeps_source_and_can_restore(self):
        up = self.tmp / "up"
        up.mkdir(parents=True, exist_ok=True)
        audio = up / "新录音.m4a"
        audio.write_bytes(b"audio")
        status, listing = self.call("GET", "/api/recordings")
        self.assertEqual(status, 200)
        item = next(i for i in listing["items"] if i["path"] == str(audio))
        self.assertFalse(item["transcript_id"])

        self.assertEqual(self.call("POST", "/api/recordings/hide", {"ids": [item["id"]]})[0], 400)
        self.assertEqual(self.call("POST", "/api/recordings/hide", {"ids": [item["id"]], "confirm": True}), (200, {"changed": 1}))
        self.assertTrue(audio.is_file())
        status, listing = self.call("GET", "/api/recordings")
        self.assertNotIn(item["id"], [i["id"] for i in listing["items"]])
        self.assertEqual(listing["ignored_count"], 1)

        self.assertEqual(self.call("POST", "/api/recordings/hide", {"restore": True, "confirm": True}), (200, {"changed": 1}))
        status, listing = self.call("GET", "/api/recordings")
        self.assertIn(item["id"], [i["id"] for i in listing["items"]])

    # ---- 全文查找替换：先预览，确认后写入，可撤销
    def test_replace_preview_apply_and_undo(self):
        store.get(self.cfg, "t")
        status, plan = self.call("POST", "/api/transcripts/t/replace-preview",
                                 {"find": "开会", "replacement": "讨论", "match_case": False})
        self.assertEqual(status, 200)
        self.assertEqual(len(plan["changes"]), 2)
        self.assertEqual(self.texts("t"), ["今天开会", "明天开会", "后天休息"])

        status, res = self.call("POST", "/api/transcripts/t/apply-preview", {"token": plan["token"], "confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual([u["text"] for u in res["data"]["utterances"]], ["今天讨论", "明天讨论", "后天休息"])
        self.assertEqual(self.call("POST", "/api/transcripts/t/undo")[0], 200)
        self.assertEqual(self.texts("t"), ["今天开会", "明天开会", "后天休息"])

    def test_replace_preview_is_rejected_if_transcript_changed_before_apply(self):
        store.get(self.cfg, "t")
        status, plan = self.call("POST", "/api/transcripts/t/replace-preview",
                                 {"find": "开会", "replacement": "讨论"})
        self.assertEqual(status, 200)
        store.edit_utterance(self.cfg, "t", 2, "别处改过")
        status, err = self.call("POST", "/api/transcripts/t/apply-preview", {"token": plan["token"], "confirm": True})
        self.assertEqual(status, 409)
        self.assertIn("重新预览", err["error"])
        self.assertEqual(self.texts("t")[0], "今天开会")

    # ---- 批量删除所选句子：需要确认，可一次撤销
    def test_delete_selected_requires_confirm_and_undo(self):
        ids = [u["id"] for u in store.get(self.cfg, "t")["utterances"]]
        self.assertEqual(self.call("POST", "/api/transcripts/t/delete-selected", {"ids": [ids[0]], "rev": 0})[0], 400)
        status, res = self.call("POST", "/api/transcripts/t/delete-selected",
                                {"ids": [ids[0], ids[2]], "rev": 0, "confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual(res["deleted"], 2)
        self.assertEqual([u["text"] for u in res["data"]["utterances"]], ["明天开会"])
        self.assertEqual(self.call("POST", "/api/transcripts/t/undo")[0], 200)
        self.assertEqual(self.texts("t"), ["今天开会", "明天开会", "后天休息"])

    # ---- 单句重新转录：先预览，保留其他句子，确认后写入
    def test_retranscribe_selected_sentence_preview_and_apply(self):
        src = self.tmp / "rec.m4a"
        src.write_bytes(b"audio")
        d = self.tmp / "out" / "t"
        data = T.load(d)
        data["source"] = str(src)
        T.save(d, data)
        store.get(self.cfg, "t")
        uid = store.get(self.cfg, "t")["utterances"][1]["id"]

        def fake_recognize(path, cfg):
            return [{"text": "重新识别的句子", "start": 0.0, "end": 1.0}]

        with patch.object(editing, "_to_wav", side_effect=lambda s, dst: make_wav(dst)), \
                patch.object(editing, "_recognize", side_effect=fake_recognize):
            status, plan = self.call("POST", "/api/transcripts/t/retranscribe-preview", {"ids": [uid]})
            self.assertEqual(status, 200)
            self.assertEqual(len(plan["changes"]), 1)
            self.assertEqual(self.texts("t")[1], "明天开会")
            status, res = self.call("POST", "/api/transcripts/t/apply-preview", {"token": plan["token"], "confirm": True})
            self.assertEqual(status, 200)
            self.assertEqual([u["text"] for u in res["data"]["utterances"]], ["今天开会", "重新识别的句子", "后天休息"])
            self.assertEqual(self.call("POST", "/api/transcripts/t/undo")[0], 200)
            self.assertEqual(self.texts("t")[1], "明天开会")

    # ---- 整条重新转录：按时间重叠沿用原说话人，不覆盖说话人名字
    def test_retranscribe_whole_maps_existing_speakers(self):
        self.make("w", ["第一段", "第二段"], speakers={"S1": {"name": "周瑜", "confirmed": True},
                                                     "S2": {"name": "鲁肃", "confirmed": True}},
                  speaker_of=lambda i: "S1" if i == 0 else "S2")
        src = self.tmp / "rec.m4a"
        src.write_bytes(b"audio")
        d = self.tmp / "out" / "w"
        data = T.load(d)
        data["source"] = str(src)
        T.save(d, data)
        store.get(self.cfg, "w")

        def fake_recognize(path, cfg):
            return [{"text": "新的第一段", "start": 0.0, "end": 8.0},
                    {"text": "新的第二段", "start": 10.0, "end": 18.0}]

        with patch.object(editing, "_to_wav", side_effect=lambda s, dst: make_wav(dst)), \
                patch.object(editing, "_recognize", side_effect=fake_recognize):
            status, plan = self.call("POST", "/api/transcripts/w/retranscribe-preview", {})
            self.assertEqual(status, 200)
            self.assertEqual(len(plan["changes"]), 2)
            status, res = self.call("POST", "/api/transcripts/w/apply-preview", {"token": plan["token"], "confirm": True})
            self.assertEqual(status, 200)
            utts = res["data"]["utterances"]
            self.assertEqual([u["text"] for u in utts], ["新的第一段", "新的第二段"])
            self.assertEqual([u["speaker"] for u in utts], ["S1", "S2"])
            self.assertEqual(res["data"]["speakers"]["S1"]["name"], "周瑜")
            self.assertEqual(self.call("POST", "/api/transcripts/w/undo")[0], 200)
            self.assertEqual(self.texts("w"), ["第一段", "第二段"])


if __name__ == "__main__":
    unittest.main()
