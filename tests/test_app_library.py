"""读语音备忘录的数据库：录音名称取哪个字段（语音备忘录 4.0 里名称在 ZENCRYPTEDTITLE，ZCUSTOMLABEL 只是日期）"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import helpers as h  # noqa: F401
from voicenote import library

V4_COLUMNS = ("Z_PK INTEGER PRIMARY KEY, ZFLAGS INTEGER, ZFOLDER INTEGER, ZDATE TIMESTAMP, ZDURATION FLOAT, ZEVICTIONDATE TIMESTAMP, "
              "ZCUSTOMLABEL VARCHAR, ZCUSTOMLABELFORSORTING VARCHAR, ZENCRYPTEDTITLE VARCHAR, ZPATH VARCHAR, ZUNIQUEID VARCHAR")


class MemoTitleTest(unittest.TestCase):
    def db(self, columns, rows):
        self._td = tempfile.TemporaryDirectory()
        d = Path(self._td.name)
        con = sqlite3.connect(str(d / "CloudRecordings.db"))
        con.execute(f"CREATE TABLE ZCLOUDRECORDING ({columns})")
        for r in rows:
            con.execute(f"INSERT INTO ZCLOUDRECORDING ({', '.join(r)}) VALUES ({', '.join('?' * len(r))})", list(r.values()))
        con.commit()
        con.close()
        return d

    def tearDown(self):
        self._td.cleanup()

    def test_voice_memos_4_uses_encrypted_title(self):
        """用户 Mac 上探测到的结构（macOS 27.2.1，语音备忘录 4.0）"""
        d = self.db(V4_COLUMNS, [
            {"ZPATH": "20261201 093647-7E1A2B3C.m4a", "ZCUSTOMLABEL": "2026-12-01 09:36:47 ", "ZCUSTOMLABELFORSORTING": "和客户的周会",
             "ZENCRYPTEDTITLE": "和客户的周会", "ZDATE": 817839407.43, "ZDURATION": 639.8},
            {"ZPATH": "20261130 220026.m4a", "ZCUSTOMLABEL": "2026-11-30 22:00:26 ", "ZCUSTOMLABELFORSORTING": "录音",
             "ZENCRYPTEDTITLE": "录音", "ZDATE": 817808426.5, "ZDURATION": 3579.8},
        ])
        m = library.memo_metadata(d)
        self.assertEqual(m["20261201 093647-7E1A2B3C.m4a"]["title"], "和客户的周会")
        self.assertEqual(m["20261130 220026.m4a"]["title"], "录音")
        self.assertAlmostEqual(m["20261130 220026.m4a"]["duration"], 3579.8)
        self.assertTrue(m["20261130 220026.m4a"]["recorded"].startswith("2026-12-01"))   # 817808426 秒 = 2026-12-01（UTC）

    def test_falls_back_to_sorting_label_then_custom_label(self):
        d = self.db(V4_COLUMNS, [
            {"ZPATH": "a.m4a", "ZCUSTOMLABEL": "2026-12-01", "ZCUSTOMLABELFORSORTING": "排序名", "ZENCRYPTEDTITLE": ""},
            {"ZPATH": "b.m4a", "ZCUSTOMLABEL": "只有这个", "ZCUSTOMLABELFORSORTING": None, "ZENCRYPTEDTITLE": None},
        ])
        m = library.memo_metadata(d)
        self.assertEqual((m["a.m4a"]["title"], m["b.m4a"]["title"]), ("排序名", "只有这个"))

    def test_old_versions_with_only_custom_label(self):
        d = self.db("Z_PK INTEGER PRIMARY KEY, ZPATH TEXT, ZCUSTOMLABEL TEXT, ZDATE REAL, ZDURATION REAL",
                    [{"ZPATH": "/x/Recordings/c.m4a", "ZCUSTOMLABEL": "老版本的名称", "ZDATE": 700000000.0, "ZDURATION": 5.0}])
        self.assertEqual(library.memo_metadata(d)["c.m4a"]["title"], "老版本的名称")

    def test_original_database_is_not_modified(self):
        d = self.db(V4_COLUMNS, [{"ZPATH": "a.m4a", "ZENCRYPTEDTITLE": "x"}])
        before = (d / "CloudRecordings.db").read_bytes()
        library.memo_metadata(d)
        self.assertEqual((d / "CloudRecordings.db").read_bytes(), before)


class RelativeLibraryPathTest(h.AppTestCase):
    def test_shared_reference_resolves_on_each_local_root(self):
        roots = [self.tmp / "onedrive-win" / "voicenote_database",
                 self.tmp / "onedrive-mac" / "voicenote_database"]
        audio = roots[0] / "uploads" / "meeting.m4a"
        audio.parent.mkdir(parents=True)
        audio.write_bytes(b"audio")
        relative = library.source_reference(audio, {"library_dir": str(roots[0])})
        self.assertEqual(relative, "uploads/meeting.m4a")
        self.assertEqual(library.resolve_source(relative, {"library_dir": str(roots[1])}),
                         roots[1] / "uploads" / "meeting.m4a")

    def test_windows_separators_in_shared_reference_are_portable(self):
        root = self.tmp / "shared"
        expected = root / "transcripts" / "meeting" / "audio.m4a"
        expected.parent.mkdir(parents=True)
        expected.write_bytes(b"audio")
        self.assertEqual(library.resolve_source(r"transcripts\meeting\audio.m4a", {"library_dir": str(root)}),
                         expected)

    def test_recording_id_uses_relative_library_path(self):
        roots = [self.tmp / "onedrive-win", self.tmp / "onedrive-mac"]
        paths = [root / "voicenote_database" / "uploads" / "meeting.m4a" for root in roots]
        refs = [{"library_dir": str(path.parents[1])} for path in paths]
        ids = [library.rec_id_for(path, cfg) for path, cfg in zip(paths, refs)]
        self.assertEqual(ids[0], ids[1])

    def test_audio_outside_shared_library_keeps_absolute_reference(self):
        outside = self.tmp / "voice-memos" / "memo.m4a"
        outside.parent.mkdir()
        outside.write_bytes(b"audio")
        self.assertEqual(library.source_reference(outside, {"library_dir": str(self.tmp / "shared")}),
                         str(outside.resolve()))


if __name__ == "__main__":
    unittest.main()
