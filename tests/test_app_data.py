"""数据和程序分开放：数据位置检查、升级前自动备份、重新转写前备份、日志（不写密钥）"""
import json
import sys
import types
import unittest
import zipfile
from pathlib import Path

import helpers as h
from voicenote import activity, datastore
from voicenote import config as C


class LocationTest(h.AppTestCase):
    def test_default_layout_is_fine(self):
        self.assertEqual(datastore.location_warnings(self.cfg), [])

    def test_data_inside_program_dir_warns(self):
        inside = str(datastore.program_dir() / "transcripts")
        ws = datastore.location_warnings({**self.cfg, "output_dir": inside})
        self.assertEqual(len(ws), 1)
        self.assertIn("程序目录", ws[0])

    def test_relative_path_warns(self):
        ws = datastore.location_warnings({**self.cfg, "learning_dir": "learning"})
        self.assertTrue(any("相对路径" in w for w in ws))

    def test_defaults_are_outside_program(self):
        for key in datastore.DATA_KEYS:
            if key == "library_dir":
                self.assertEqual(C.DEFAULTS[key], "")   # 可选：留空表示不启用共享资料库
                continue
            self.assertTrue(C.DEFAULTS[key].startswith("~/"), key)


class VersionTest(unittest.TestCase):
    def test_version_matches_pyproject(self):
        """升级备份靠版本号判断“程序变了”，两处版本号必须一致"""
        import re
        text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        self.assertEqual(re.search(r'^version = "([^"]+)"', text, re.M).group(1), datastore.__version__)

    def test_example_config_keeps_data_outside_program(self):
        ex = json.loads((Path(__file__).resolve().parents[1] / "config.example.json").read_text(encoding="utf-8"))
        for key in datastore.DATA_KEYS:
            if key == "library_dir":
                self.assertEqual(ex[key], "")   # 可选：留空表示不启用共享资料库
                continue
            self.assertTrue(ex[key].startswith("~/"), key)


class UpgradeBackupTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        d = self.make("t", ["你好"])
        (d / "audio.m4a").write_bytes(b"AUDIO" * 1000)
        (d / "embeddings.npz").write_bytes(b"NPZ")
        (d / "summary.zh.md").write_text("# 摘要", encoding="utf-8")
        from voicenote import learning
        learning.rule_action(self.cfg, "term", "", "DSG")
        import sqlite3
        con = sqlite3.connect(self.cfg["db_path"])
        con.execute("CREATE TABLE x(a)")
        con.execute("INSERT INTO x VALUES (42)")
        con.commit()
        con.close()
        self.logs = []

    def start(self):
        return datastore.on_start(self.cfg, log=self.logs.append)

    def backups(self):
        return sorted(Path(self.cfg["backup_dir"]).glob("*.zip"))

    def test_first_start_with_existing_data_backs_up(self):
        r = self.start()
        self.assertEqual(len(self.backups()), 1)
        names = zipfile.ZipFile(self.backups()[0]).namelist()
        for want in ("config/config.json", "learning/glossary.json", "voiceprints/db.sqlite",
                     "transcripts/t/transcript.json", "transcripts/t/embeddings.npz", "transcripts/t/summary.zh.md", "manifest.json"):
            self.assertIn(want, names)
        self.assertFalse(any(n.endswith(".m4a") for n in names))       # 音频不备份（程序从不改它）
        self.assertIsNotNone(r["backup"])
        self.assertEqual(json.loads((C.CONFIG_PATH.parent / "state.json").read_text())["version"], datastore.__version__)

    def test_sqlite_copy_is_readable(self):
        self.start()
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            zipfile.ZipFile(self.backups()[0]).extract("voiceprints/db.sqlite", td)
            con = sqlite3.connect(str(Path(td) / "voiceprints" / "db.sqlite"))
            self.assertEqual(con.execute("SELECT a FROM x").fetchone()[0], 42)
            con.close()

    def test_same_version_does_not_back_up_again(self):
        self.start()
        self.start()
        self.assertEqual(len(self.backups()), 1)

    def test_version_change_backs_up_and_never_deletes_old_backups(self):
        self.start()
        old = datastore.__version__
        try:
            datastore.__version__ = "9.9.9"
            self.start()
        finally:
            datastore.__version__ = old
        self.assertEqual(len(self.backups()), 2)
        self.assertTrue(any("to-v9.9.9" in p.name for p in self.backups()))

    def test_downgrade_warns(self):
        (C.CONFIG_PATH.parent / "state.json").write_text(json.dumps({"version": "99.0"}), encoding="utf-8")
        r = self.start()
        self.assertTrue(any("较新的版本" in w for w in r["warnings"]))
        self.assertEqual(len(self.backups()), 1)

    def test_backup_failure_does_not_mark_done(self):
        blocker = self.tmp / "file-not-dir"
        blocker.write_text("x")
        self.cfg["backup_dir"] = str(blocker / "sub")
        r = self.start()
        self.assertIsNone(r["backup"])
        self.assertTrue(any("备份失败" in w for w in r["warnings"]))
        self.assertFalse((C.CONFIG_PATH.parent / "state.json").exists())   # 下次启动还会再备份
        self.assertTrue((self.tmp / "out" / "t" / "transcript.json").exists())   # 数据没被动

    def test_empty_install_does_not_back_up(self):
        import shutil
        shutil.rmtree(self.tmp / "out")
        shutil.rmtree(self.cfg["learning_dir"])
        Path(self.cfg["db_path"]).unlink()
        self.start()
        self.assertEqual(self.backups(), [])

    def test_backup_files_are_private(self):
        from voicenote.permissions import is_private
        self.start()
        # POSIX 看权限位，Windows 看 ACL（Windows 的 chmod 只管“只读”那一位，600 没有意义）
        self.assertTrue(is_private(self.backups()[0]))
        self.assertTrue(is_private(Path(self.cfg["backup_dir"])))


class RetranscribeBackupTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.stubbed = "numpy" not in sys.modules
        if self.stubbed:
            try:
                import numpy  # noqa: F401
                self.stubbed = False
            except ImportError:
                m = types.ModuleType("numpy")
                m.ndarray, m.float32 = object, float
                sys.modules["numpy"] = m
        from voicenote import pipeline
        self.pipeline = pipeline

    def tearDown(self):
        if self.stubbed:
            for k in [k for k in sys.modules if k == "numpy" or k.startswith("voicenote.pipeline")
                      or k in ("voicenote.voiceprint", "voicenote.audio", "voicenote.backends")]:
                sys.modules.pop(k, None)
        super().tearDown()

    def test_previous_transcript_and_history_are_kept_every_time(self):
        from voicenote import store
        d = self.make("t", ["原来的"])
        store.get(self.cfg, "t")
        store.edit_utterance(self.cfg, "t", 0, "我改过的")
        (d / "embeddings.npz").write_bytes(b"V1")
        first = self.pipeline.backup_previous(d)
        self.assertEqual(json.loads((first / "transcript.json").read_text(encoding="utf-8"))["utterances"][0]["text"], "我改过的")
        self.assertTrue((first / "history").is_dir())
        self.assertEqual((first / "embeddings.npz").read_bytes(), b"V1")
        (d / "embeddings.npz").write_bytes(b"V2")
        second = self.pipeline.backup_previous(d)
        self.assertNotEqual(first, second)
        self.assertEqual((first / "embeddings.npz").read_bytes(), b"V1")   # 第一次的备份没被覆盖
        self.assertEqual((second / "embeddings.npz").read_bytes(), b"V2")

    def test_nothing_to_back_up(self):
        self.assertIsNone(self.pipeline.backup_previous(self.tmp / "new"))


class ActivityTest(h.AppTestCase):
    def test_newest_first_and_filter(self):
        activity.log(self.cfg, "同步", "第一条")
        activity.error(self.cfg, "AI 核对", "出错了", target="会议", secs=3.21)
        activity.log(self.cfg, "转录完成", "第三条")
        items = activity.recent(self.cfg)
        self.assertEqual([e["msg"] for e in items], ["第三条", "出错了", "第一条"])
        errs = activity.recent(self.cfg, errors_only=True)
        self.assertEqual(len(errs), 1)
        self.assertEqual((errs[0]["level"], errs[0]["target"], errs[0]["secs"]), ("error", "会议", 3.2))

    def test_rotation_keeps_previous_file_readable(self):
        old = activity.ROTATE_BYTES
        activity.ROTATE_BYTES = 50
        try:
            for i in range(5):
                activity.log(self.cfg, "op", f"m{i}")
        finally:
            activity.ROTATE_BYTES = old
        self.assertEqual([e["msg"] for e in activity.recent(self.cfg, limit=2)], ["m4", "m3"])

    def test_long_messages_are_clipped(self):
        activity.log(self.cfg, "op", "x" * 5000)
        self.assertLess(len(activity.recent(self.cfg)[0]["msg"]), 700)

    def test_unwritable_log_does_not_raise(self):
        blocker = self.tmp / "f"
        blocker.write_text("x")
        activity.log({**self.cfg, "log_dir": str(blocker / "sub")}, "op", "m")


if __name__ == "__main__":
    unittest.main()
