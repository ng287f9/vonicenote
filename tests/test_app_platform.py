"""Windows / 换机器相关的行为：控制台编码、硬件选择、ffmpeg 查找、数据迁移。

这些测试只用标准库：不装 torch、没有显卡、没有 ffmpeg 也要能跑（GPU 相关的分支就按“没有 GPU”验证）。
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import helpers as h

from voicenote import console, hardware, migrate
from voicenote.library import rec_id_for
from voicenote import transcript as T


class ConsoleEncodingTest(unittest.TestCase):
    """Windows 控制台是 GBK：带 ✔ / ⚠️ 的提示会让程序直接抛 UnicodeEncodeError"""

    def test_setup_stdio_makes_symbols_printable(self):
        buf = io.BytesIO()
        gbk = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
        old = sys.stdout
        sys.stdout = gbk
        try:
            console.setup_stdio()          # 换掉的就是这个 GBK 流
            print("✔ 完成 ⚠️ 注意 ✅")
            sys.stdout.flush()
        finally:
            sys.stdout = old
        self.assertEqual(gbk.encoding.lower().replace("-", ""), "utf8")
        self.assertIn("✔ 完成".encode("utf-8"), buf.getvalue())

    def test_child_env_forces_utf8(self):
        env = console.child_env({"PATH": "x", "PYTHONUTF8": "0"})
        self.assertEqual(env["PYTHONUTF8"], "1")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
        self.assertIn("PATH", env)          # 别的变量要原样传下去


class ProofreadLabelTest(unittest.TestCase):
    """模型把行首的说话人标签抄回来时，不能把它写进句子"""

    def test_strips_speaker_and_line_number(self):
        from voicenote import proofread
        self.assertEqual(proofread._strip_label("S1: 就是TC这边", "S1"), "就是TC这边")
        self.assertEqual(proofread._strip_label("周瑜：就是TC这边", "周瑜"), "就是TC这边")
        self.assertEqual(proofread._strip_label("[#12] S1: 就是TC这边", "S1"), "就是TC这边")
        self.assertEqual(proofread._strip_label("就是TC这边", "S1"), "就是TC这边")     # 没有标签就不动
        self.assertEqual(proofread._strip_label("S10: 不是标签", "S1"), "S10: 不是标签")  # 不能误伤 S10

    def test_a_spoken_name_is_not_a_label(self):
        """原来的缺陷：把空格也当分隔符，说话人叫 Alice、句子是 “Alice sent …” 时，真正说出口的名字被删掉"""
        from voicenote import proofread
        self.assertEqual(proofread._strip_label("Alice sent the draft on Tuesday.", "Alice"),
                         "Alice sent the draft on Tuesday.")
        self.assertEqual(proofread._strip_label("周瑜 说了这件事", "周瑜"), "周瑜 说了这件事")
        self.assertEqual(proofread._strip_label("Alice - the manager said so", "Alice"),
                         "Alice - the manager said so")

    def test_label_that_the_sentence_itself_starts_with_is_kept(self):
        from voicenote import proofread
        self.assertEqual(proofread._strip_label("Alice: ok then.", "Alice", original="Alice: ok thn."), "Alice: ok then.")
        # 原句没有这个前缀、模型加上去的，才去掉
        self.assertEqual(proofread._strip_label("Alice: ok then.", "Alice", original="ok thn."), "ok then.")

    def test_end_to_end_through_run(self):
        from unittest import mock
        from voicenote import proofread
        utts = [{"id": 12, "speaker": "S1", "start": 0, "end": 5, "text": "Alice sent teh spreadsheet to Finance."},
                {"id": 13, "speaker": "S1", "start": 5, "end": 9, "text": "就是踢西这边需要完成"}]
        reply = {"fixes": [{"id": 12, "text": "Alice sent the spreadsheet to Finance.", "reason": "typo"},
                           {"id": 13, "text": "S1: 就是TC这边需要完成", "reason": "term"}]}
        with mock.patch.object(proofread.learning, "proofread_context", return_value={"terms": ["TC"]}), \
                mock.patch.object(proofread.llm, "check_configured"), \
                mock.patch.object(proofread.llm, "complete_json", return_value=reply):
            fixes = proofread.run({}, utts, name_of=lambda u: "Alice" if u["id"] == 12 else "S1")
        after = {f["id"]: f["after"] for f in fixes}
        self.assertEqual(after[12], "Alice sent the spreadsheet to Finance.")   # 名字还在
        self.assertEqual(after[13], "就是TC这边需要完成")                          # 抄回来的标签去掉了


class HardwareChoiceTest(unittest.TestCase):
    def test_explicit_devices(self):
        self.assertEqual(hardware.resolve_device({"device": "cpu"}), "cpu")
        self.assertEqual(hardware.resolve_device({"device": "mps"}), "mps")
        self.assertIn(hardware.resolve_device({"device": "auto"}), ("cuda", "mps", "cpu"))
        # 配了 cuda 但这台机器没有卡：安静地退回 cpu，不报错
        expected = "cuda" if hardware.gpu_info()[0] else "cpu"
        self.assertEqual(hardware.resolve_device({"device": "cuda"}), expected)

    def test_compute_type_follows_device(self):
        self.assertEqual(hardware.whisper_compute_type({}, "cuda"), "float16")
        self.assertEqual(hardware.whisper_compute_type({}, "cpu"), "int8")
        self.assertEqual(hardware.whisper_compute_type({"whisper_compute_type": "int8_float16"}, "cuda"),
                         "int8_float16")   # 写死就用写死的

    def test_whisper_never_gets_mps(self):
        """CTranslate2 只认 cpu / cuda。macOS 上 device=auto 解析成 mps 是给 PyTorch 的，传给 Whisper 会直接报错"""
        from unittest import mock
        with mock.patch.object(hardware, "resolve_device", return_value="mps"):
            self.assertEqual(hardware.whisper_device({}), "cpu")
            self.assertEqual(hardware.whisper_compute_type({}), "int8")
            self.assertEqual(hardware.whisper_compute_type({"whisper_compute_type": "float16"}), "int8")
            d = hardware.describe({})
            self.assertEqual((d["device"], d["whisper_device"], d["compute_type"]), ("mps", "cpu", "int8"))
            self.assertIn("转写用 CPU", hardware.summary({}))
            self.assertIn("Apple GPU", hardware.summary({}))
        with mock.patch.object(hardware, "resolve_device", return_value="cuda"):
            self.assertEqual(hardware.whisper_device({}), "cuda")
            self.assertEqual(hardware.whisper_compute_type({}), "float16")
        with mock.patch.object(hardware, "resolve_device", return_value="cpu"):
            self.assertEqual(hardware.whisper_device({}), "cpu")

    def test_batch_size(self):
        self.assertEqual(hardware.whisper_batch_size({}, "cpu"), 0)    # 默认不用批处理
        self.assertEqual(hardware.whisper_batch_size({}, "cuda"), 0)   # GPU 上也默认不开：批处理会漏句
        self.assertEqual(hardware.whisper_batch_size({"whisper_batch_size": 4}, "cuda"), 4)
        self.assertEqual(hardware.whisper_batch_size({"whisper_batch_size": -3}, "cuda"), 0)

    def test_cpu_threads_capped(self):
        n = hardware.cpu_threads({})
        self.assertGreaterEqual(n, 1)
        self.assertLessEqual(n, 16)

    def test_diarization_switch(self):
        self.assertTrue(hardware.diarization_enabled({}))
        self.assertTrue(hardware.diarization_enabled({"diarization": "auto"}))
        self.assertTrue(hardware.diarization_enabled({"diarization": "on"}))
        self.assertFalse(hardware.diarization_enabled({"diarization": "off"}))

    def test_cached_description_without_probe(self):
        from voicenote import config as C
        old = C.CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:      # 别读到这台机器上真实探测过的 hardware.json
            C.CONFIG_PATH = Path(td) / "config.json"
            try:
                info = hardware.cached({"device": "cpu"})
            finally:
                C.CONFIG_PATH = old
        self.assertEqual(info["device"], "cpu")
        self.assertFalse(info["probed"])
        self.assertIn("cpu_threads", info)


class FfmpegLookupTest(unittest.TestCase):
    def test_finds_bundled_ffmpeg(self):
        from unittest import mock
        from voicenote import audio
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            exe.write_bytes(b"")
            old_env = os.environ.get("VOICENOTE_FFMPEG")
            old_tools = dict(audio._TOOLS)
            os.environ["VOICENOTE_FFMPEG"] = td
            audio._TOOLS.clear()
            try:
                # PATH 里可能真的有 ffmpeg（CI 上就有）：这里假装没有，专门验证随程序下载的那份
                with mock.patch.object(audio.shutil, "which", return_value=None):
                    self.assertEqual(audio.tool("ffmpeg"), str(exe))
            finally:
                audio._TOOLS.clear()
                audio._TOOLS.update(old_tools)
                if old_env is None:
                    os.environ.pop("VOICENOTE_FFMPEG", None)
                else:
                    os.environ["VOICENOTE_FFMPEG"] = old_env

    def test_missing_ffmpeg_says_what_to_do(self):
        from voicenote import audio
        old_tools = dict(audio._TOOLS)
        old_env = os.environ.get("VOICENOTE_FFMPEG")
        audio._TOOLS["ffmpeg"] = None      # 假装哪里都找不到
        os.environ["VOICENOTE_FFMPEG"] = ".\\__nope__"
        try:
            with self.assertRaises(RuntimeError) as ctx:
                audio.ffmpeg()
            self.assertIn("ffmpeg", str(ctx.exception))
        finally:
            audio._TOOLS.clear()
            audio._TOOLS.update(old_tools)
            if old_env is None:
                os.environ.pop("VOICENOTE_FFMPEG", None)
            else:
                os.environ["VOICENOTE_FFMPEG"] = old_env


class RecordingStateTest(h.AppTestCase):
    """刚上传的音频必须立刻可以转录；只有 iCloud 同步下来的文件才可能“写到一半”"""

    def test_upload_is_ready_at_once(self):
        from voicenote import library
        up = Path(self.cfg["upload_dir"])
        up.mkdir(parents=True, exist_ok=True)
        (up / "刚上传.m4a").write_bytes(b"x")
        items = {i["name"]: i for i in library.scan(self.cfg)["items"]}
        self.assertEqual(items["刚上传.m4a"]["state"], "ready")
        self.assertEqual(items["刚上传.m4a"]["origin"], "upload")

    def test_fresh_icloud_file_waits_for_sync_to_settle(self):
        from voicenote import library
        memos = Path(self.cfg["watch_dir"])
        memos.mkdir(parents=True, exist_ok=True)
        (memos / "同步中.m4a").write_bytes(b"x")
        items = {i["name"]: i for i in library.scan(self.cfg)["items"]}
        self.assertEqual(items["同步中.m4a"]["state"], "syncing")


class MigrateTest(h.AppTestCase):
    """把 macOS 上的 ~/VoiceNotes 搬过来：编号要对上，声纹库、学习记录、播放副本都要跟过去"""

    MAC_ROOT = "/Users/glenn/VoiceNotes"
    OLD_RID = "abcdef12"

    def mac_tree(self, with_audio=True):
        mac = self.tmp / "mac"
        old_name = f"2026-11-30_1200_会议_{self.OLD_RID}"
        d = mac / "transcripts" / old_name
        d.mkdir(parents=True)
        source = f"{self.MAC_ROOT}/uploads/会议.m4a"
        data = {"title": "会议", "source": source, "rec_id": self.OLD_RID, "language": "zh",
                "embedding_model": "m", "duration": 20, "rev": 3,
                "utterances": [{"id": "s1", "speaker": "S1", "start": 0, "end": 8, "text": "你好"}],
                "speakers": {"S1": {"name": "周瑜", "confirmed": True}}}
        (d / "transcript.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        (d / "audio.m4a").write_bytes(b"AUDIO")          # 播放副本
        (mac / "learning").mkdir()
        (mac / "learning" / "corrections.jsonl").write_text(
            json.dumps({"ts": "2026", "type": "text_edit", "transcript": old_name, "index": 0},
                       ensure_ascii=False) + "\n", encoding="utf-8")
        (mac / "learning" / "glossary.json").write_text(
            json.dumps({"terms": {"DSG": {}}, "rules": []}, ensure_ascii=False), encoding="utf-8")
        con = sqlite3.connect(str(mac / "voiceprints.sqlite"))
        con.executescript(
            "CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created TEXT);"
            "CREATE TABLE embeddings(id INTEGER PRIMARY KEY, person_id INTEGER, model TEXT, source TEXT,"
            " speaker TEXT, dim INTEGER, vec BLOB, created TEXT);"
            "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);")
        con.execute("INSERT INTO people(id, name, created) VALUES(1, '周瑜', '2026')")
        con.execute("INSERT INTO embeddings(person_id, model, source, speaker, dim, vec, created) "
                    "VALUES(1, 'm', ?, 'S1', 2, ?, '2026')",
                    (f"{self.MAC_ROOT}/transcripts/{old_name}", b"\x00\x00\x00\x00"))
        con.commit()
        con.close()
        (mac / "library.json").write_text(json.dumps({"seen": {self.OLD_RID: "2026-11-30T07:00:00"}}),
                                          encoding="utf-8")
        (mac / "logs").mkdir()
        (mac / "logs" / "activity.jsonl").write_text('{"op": "转录完成"}\n', encoding="utf-8")
        if with_audio:
            (self.tmp / "up").mkdir(parents=True, exist_ok=True)
            (self.tmp / "up" / "会议.m4a").write_bytes(b"ORIGINAL")
        return mac

    def test_renames_directory_and_rewrites_everything(self):
        mac = self.mac_tree()
        new_audio = (self.tmp / "up" / "会议.m4a").resolve()
        new_rid = rec_id_for(new_audio)
        self.assertNotEqual(new_rid, self.OLD_RID)
        rep = migrate.migrate(self.cfg, mac, audio_maps=[(f"{self.MAC_ROOT}/uploads", str(self.tmp / "up"))],
                              progress=None)
        new_dir = self.tmp / "out" / f"2026-11-30_1200_会议_{new_rid}"
        self.assertTrue(new_dir.is_dir(), rep)
        self.assertFalse((self.tmp / "out" / f"2026-11-30_1200_会议_{self.OLD_RID}").exists())
        self.assertEqual(rep["transcripts"], 1)
        self.assertEqual(rep["renamed"], 1)
        self.assertEqual(rep["audio_linked"], 1)

        data = T.load(new_dir)
        self.assertEqual(data["rec_id"], new_rid)
        self.assertEqual(Path(data["source"]).resolve(), new_audio)
        self.assertEqual((new_dir / "audio.m4a").read_bytes(), b"AUDIO")     # 播放副本跟过来了

        con = sqlite3.connect(str(self.cfg["db_path"]))
        try:
            sources = [r[0] for r in con.execute("SELECT source FROM embeddings")]
        finally:
            con.close()
        self.assertEqual(sources, [str(new_dir.resolve())])                  # 声纹库指向新路径

        line = (Path(self.cfg["learning_dir"]) / "corrections.jsonl").read_text(encoding="utf-8")
        self.assertIn(new_dir.name, line)                                    # 学习记录的目录名跟着改
        self.assertTrue((Path(self.cfg["learning_dir"]) / "glossary.json").exists())

        # 原始数据一个字节都不改
        self.assertTrue((mac / "transcripts" / f"2026-11-30_1200_会议_{self.OLD_RID}" / "transcript.json").exists())

    def test_remembers_which_recordings_were_seen(self):
        from voicenote import config as C
        mac = self.mac_tree()
        new_rid = rec_id_for((self.tmp / "up" / "会议.m4a").resolve())
        migrate.migrate(self.cfg, mac, audio_maps=[(f"{self.MAC_ROOT}/uploads", str(self.tmp / "up"))],
                        progress=None)
        seen = json.loads((C.CONFIG_PATH.parent / "library.json").read_text(encoding="utf-8"))["seen"]
        self.assertIn(new_rid, seen)
        self.assertNotIn(self.OLD_RID, seen)

    def test_dry_run_writes_nothing(self):
        mac = self.mac_tree()
        rep = migrate.migrate(self.cfg, mac, dry_run=True, progress=None)
        self.assertEqual(rep["transcripts"], 1)
        self.assertFalse(Path(self.cfg["output_dir"]).exists())
        self.assertFalse(Path(self.cfg["db_path"]).exists())

    def test_without_original_audio_keeps_id_and_warns(self):
        mac = self.mac_tree(with_audio=False)
        rep = migrate.migrate(self.cfg, mac, progress=None)
        new_dir = self.tmp / "out" / f"2026-11-30_1200_会议_{self.OLD_RID}"
        self.assertTrue(new_dir.is_dir())                 # 编号没变（靠播放副本回听）
        self.assertEqual(rep["audio_linked"], 0)
        self.assertTrue(any("用播放副本回听" in w for w in rep["warnings"]))
        self.assertEqual(T.load(new_dir)["source"], f"{self.MAC_ROOT}/uploads/会议.m4a")

    def test_without_any_audio_says_playback_will_not_work(self):
        mac = self.mac_tree(with_audio=False)
        (mac / "transcripts" / f"2026-11-30_1200_会议_{self.OLD_RID}" / "audio.m4a").unlink()
        rep = migrate.migrate(self.cfg, mac, progress=None)
        self.assertTrue(any("重新识别声纹" in w and "用不了" in w for w in rep["warnings"]), rep["warnings"])
        self.assertIn(f"2026-11-30_1200_会议_{self.OLD_RID}", rep.get("no_audio") or [])

    def test_learning_lock_file_is_not_copied(self):
        mac = self.mac_tree()
        (mac / "learning" / ".lock").write_bytes(b"")
        migrate.migrate(self.cfg, mac, audio_maps=[(f"{self.MAC_ROOT}/uploads", str(self.tmp / "up"))],
                        progress=None)
        self.assertFalse((Path(self.cfg["learning_dir"]) / ".lock").exists())
        self.assertTrue((Path(self.cfg["learning_dir"]) / "corrections.jsonl").exists())

    def test_existing_transcript_is_not_overwritten(self):
        mac = self.mac_tree()
        new_rid = rec_id_for((self.tmp / "up" / "会议.m4a").resolve())
        # 本机已经为这条录音转过一份（目录名带本机的编号）
        self.make(f"2026-11-30_1200_会议_{new_rid}", ["本机已有的"])
        rep = migrate.migrate(self.cfg, mac, audio_maps=[(f"{self.MAC_ROOT}/uploads", str(self.tmp / "up"))],
                              progress=None)
        d = self.tmp / "out" / f"2026-11-30_1200_会议_{new_rid}"
        self.assertEqual(T.load(d)["utterances"][0]["text"], "本机已有的")
        self.assertTrue(any("保留本机那份" in w for w in rep["warnings"]), rep["warnings"])


if __name__ == "__main__":
    unittest.main()
