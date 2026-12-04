"""换机器迁移（macOS → Windows）：撤销记录里的路径、声纹库合并、补传录音后的原地升级、重复运行。

只用标准库（声纹库用原始 SQL 造），所以 CI 的纯标准库环境也能跑；个别用到 numpy 的用例会自己跳过。
"""
import base64
import contextlib
import hashlib
import io
import json
import sqlite3
import unittest
from pathlib import Path

import helpers as h

from voicenote import library, migrate
from voicenote import transcript as T
from voicenote.library import rec_id_for

MAC = "/Users/demo/VoiceNotes"
OLD_RID = "abcdef12"
OLD_NAME = f"2026-11-30_1200_会议_{OLD_RID}"
MAC_DIR = f"{MAC}/transcripts/{OLD_NAME}"

SCHEMA = """
CREATE TABLE IF NOT EXISTS people(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created TEXT);
CREATE TABLE IF NOT EXISTS embeddings(
  id INTEGER PRIMARY KEY,
  person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
  model TEXT, source TEXT, speaker TEXT, dim INTEGER, vec BLOB, created TEXT);
CREATE INDEX IF NOT EXISTS idx_emb_src ON embeddings(source, speaker);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def open_db(path):
    con = sqlite3.connect(str(path))
    con.executescript(SCHEMA)
    return con


def add_vp(con, name, source, speaker="S1", vec=b"\x00\x00\x80\x3f"):
    row = con.execute("SELECT id FROM people WHERE name=?", (name,)).fetchone()
    pid = row[0] if row else con.execute("INSERT INTO people(name, created) VALUES(?, 'x')", (name,)).lastrowid
    con.execute("INSERT INTO embeddings(person_id, model, source, speaker, dim, vec, created) VALUES(?,?,?,?,?,?,?)",
                (pid, "m", source, speaker, 1, vec, "x"))
    con.commit()


def read_rows(path):
    con = sqlite3.connect(str(path))
    try:
        return con.execute("SELECT p.name, e.source, e.speaker FROM embeddings e JOIN people p ON p.id=e.person_id "
                           "ORDER BY p.name, e.source, e.speaker").fetchall()
    finally:
        con.close()


def tree_digest(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha1(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def history_entry(name="Alice"):
    return {"label": "改说话人", "snapshot": {"utterances": []}, "learned": None, "files": None,
            "db": {"pairs": [[MAC_DIR, "S1"]],
                   "rows": [{"source": MAC_DIR, "speaker": "S1", "name": name, "model": "m", "dim": 1,
                             "vec": base64.b64encode(b"\x00\x00\x80\x3f").decode(), "created": "x"}]}}


class MigrateCase(h.AppTestCase):
    def mac_tree(self, with_uploaded_audio=False, history=True, voiceprint_name="Alice"):
        mac = self.tmp / "mac"
        d = mac / "transcripts" / OLD_NAME
        d.mkdir(parents=True)
        data = {"title": "会议", "source": f"{MAC}/uploads/会议.m4a", "rec_id": OLD_RID, "language": "zh",
                "embedding_model": "m", "duration": 20, "rev": 3,
                "utterances": [{"id": 0, "speaker": "S1", "start": 0, "end": 8, "text": "你好"}],
                "speakers": {"S1": {"name": voiceprint_name, "confirmed": True}}}
        (d / "transcript.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        (d / "audio.m4a").write_bytes(b"PLAYBACK")
        if history:
            (d / "history").mkdir()
            (d / "history" / "000001.json").write_text(json.dumps(history_entry(voiceprint_name), ensure_ascii=False),
                                                       encoding="utf-8")
            (d / "history" / "index.json").write_text(json.dumps({"next": 2, "undo": [1], "redo": []}), encoding="utf-8")
            (d / "backups" / "20261130-120000" / "history").mkdir(parents=True)
            (d / "backups" / "20261130-120000" / "history" / "000001.json").write_text(
                json.dumps(history_entry(voiceprint_name), ensure_ascii=False), encoding="utf-8")
        con = open_db(mac / "voiceprints.sqlite")
        add_vp(con, voiceprint_name, MAC_DIR)
        con.close()
        (mac / "learning").mkdir()
        (mac / "learning" / "corrections.jsonl").write_text(
            json.dumps({"type": "text_edit", "transcript": OLD_NAME}, ensure_ascii=False) + "\n", encoding="utf-8")
        if with_uploaded_audio:
            (mac / "uploads").mkdir()
            (mac / "uploads" / "会议.m4a").write_bytes(b"ORIGINAL AUDIO")
        return mac

    @property
    def upload_map(self):
        return [(f"{MAC}/uploads", self.cfg["upload_dir"])]

    def run_migrate(self, mac, **kw):
        return migrate.migrate(self.cfg, mac, progress=None, **kw)

    def dirs(self):
        root = Path(self.cfg["output_dir"])
        return sorted(p.name for p in root.iterdir()) if root.exists() else []


class HistoryPathTest(MigrateCase):
    """撤销记录里记着“改这一步时声纹库里相关的行”，source 是 Mac 的路径。不改的话撤销会把声纹写进不存在的路径"""

    def test_history_points_at_the_new_directory(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        new_dir = str((Path(self.cfg["output_dir"]) / OLD_NAME).resolve())
        entry = json.loads((Path(self.cfg["output_dir"]) / OLD_NAME / "history" / "000001.json").read_text(encoding="utf-8"))
        self.assertEqual(entry["db"]["pairs"], [[new_dir, "S1"]])
        self.assertEqual([r["source"] for r in entry["db"]["rows"]], [new_dir])
        self.assertNotIn("/Users/", json.dumps(entry))

    def test_backed_up_history_is_rewritten_too(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        f = Path(self.cfg["output_dir"]) / OLD_NAME / "backups" / "20261130-120000" / "history" / "000001.json"
        self.assertNotIn("/Users/", f.read_text(encoding="utf-8"))

    def test_index_file_and_source_are_left_alone(self):
        mac = self.mac_tree()
        before = tree_digest(mac)
        self.run_migrate(mac)
        self.assertEqual(tree_digest(mac), before, "来源数据一个字节都不能变")
        index = json.loads((Path(self.cfg["output_dir"]) / OLD_NAME / "history" / "index.json").read_text())
        self.assertEqual(index, {"next": 2, "undo": [1], "redo": []})

    def test_undo_after_migration_restores_the_right_rows(self):
        """真正的后果：迁移后撤销一次，声纹库里不能留下 Mac 路径的行，新路径上的行要被还原"""
        try:
            from voicenote.voiceprint import VoiceDB
        except ImportError:
            self.skipTest("没装 numpy")
        mac = self.mac_tree()
        self.run_migrate(mac)
        new_dir = str((Path(self.cfg["output_dir"]) / OLD_NAME).resolve())
        entry = json.loads((Path(self.cfg["output_dir"]) / OLD_NAME / "history" / "000001.json").read_text(encoding="utf-8"))
        with VoiceDB(self.cfg["db_path"]) as db:
            db.replace_rows([tuple(p) for p in entry["db"]["pairs"]], entry["db"]["rows"])
        rows = read_rows(self.cfg["db_path"])
        self.assertEqual(rows, [("Alice", new_dir, "S1")])           # 只有新路径上的一行（被还原成撤销记录里的内容）
        self.assertFalse([r for r in rows if r[1].startswith("/Users/")])

    def test_retry_repairs_older_import_and_undo_uses_local_voiceprints(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        d = Path(self.cfg["output_dir"]) / OLD_NAME
        history = d / "history" / "000001.json"
        history.write_text(json.dumps(history_entry("Bob")), encoding="utf-8")
        self.assertEqual(self.run_migrate(mac)["history_files"], 1)
        self.assertEqual(self.run_migrate(mac)["history_files"], 0)
        entry = json.loads(history.read_text(encoding="utf-8"))
        self.assertEqual(entry["db"]["pairs"], [[str(d.resolve()), "S1"]])
        try:
            import numpy  # noqa: F401
        except ImportError:
            return
        from voicenote import store
        store.undo(self.cfg, OLD_NAME)
        self.assertEqual(read_rows(self.cfg["db_path"]), [("Bob", str(d.resolve()), "S1")])

    def test_history_of_a_transcript_that_was_skipped_is_not_touched(self):
        """本机已有的那份保留原样，连撤销记录也不改"""
        mac = self.mac_tree()
        self.run_migrate(mac)
        hist = Path(self.cfg["output_dir"]) / OLD_NAME / "history" / "000001.json"
        hist.write_text(json.dumps({"label": "本机自己的记录", "db": None}), encoding="utf-8")
        self.run_migrate(mac)
        self.assertEqual(json.loads(hist.read_text(encoding="utf-8"))["label"], "本机自己的记录")


class VoiceprintMergeTest(MigrateCase):
    def local_db(self, people=("Bob",), meta=None):
        con = open_db(self.cfg["db_path"])
        for name in people:
            add_vp(con, name, f"/local/{name}-recording")
        for k, v in (meta or {}).items():
            con.execute("INSERT INTO meta(key,value) VALUES(?,?)", (k, v))
        con.commit()
        con.close()

    def test_source_voiceprints_are_merged_into_an_existing_local_database(self):
        """原来的缺陷：本机已有库时，来源库被完全忽略（来源 Alice + 本机 Bob → 只剩 Bob）"""
        mac = self.mac_tree()
        self.local_db(["Bob"])
        rep = self.run_migrate(mac)
        new_dir = str((Path(self.cfg["output_dir"]) / OLD_NAME).resolve())
        self.assertEqual(read_rows(self.cfg["db_path"]), [("Alice", new_dir, "S1"), ("Bob", "/local/Bob-recording", "S1")])
        self.assertEqual(rep["voiceprint_rows"], 1)

    def test_local_database_is_backed_up_before_merging(self):
        mac = self.mac_tree()
        self.local_db(["Bob"])
        self.run_migrate(mac)
        backup = Path(self.cfg["db_path"] + ".before-migrate")
        self.assertTrue(backup.exists())
        self.assertEqual(read_rows(backup), [("Bob", "/local/Bob-recording", "S1")])

    def test_same_person_in_both_is_one_person(self):
        mac = self.mac_tree(voiceprint_name="Alice")
        self.local_db(["Alice"])
        self.run_migrate(mac)
        con = sqlite3.connect(self.cfg["db_path"])
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM people WHERE name='Alice'").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0], 2)
        finally:
            con.close()

    def test_running_twice_does_not_duplicate(self):
        mac = self.mac_tree()
        self.local_db(["Bob"])
        self.run_migrate(mac)
        first = read_rows(self.cfg["db_path"])
        rep = self.run_migrate(mac)
        self.assertEqual(read_rows(self.cfg["db_path"]), first)
        self.assertEqual(rep["voiceprint_rows"], 0)

    def test_local_threshold_wins_and_missing_one_is_filled_in(self):
        mac = self.mac_tree()
        con = open_db(Path(mac) / "voiceprints.sqlite")
        con.execute("INSERT INTO meta(key,value) VALUES('threshold','0.9'),('other','x')")
        con.commit()
        con.close()
        self.local_db(["Bob"], meta={"threshold": "0.6"})
        self.run_migrate(mac)
        con = sqlite3.connect(self.cfg["db_path"])
        try:
            meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        finally:
            con.close()
        self.assertEqual(meta, {"threshold": "0.6", "other": "x"})

    def test_committed_data_still_in_the_wal_file_is_not_lost(self):
        """来源库开着 WAL：已提交的数据可能还只在 -wal 里，只复制主文件会漏掉"""
        mac = self.mac_tree()
        db = mac / "voiceprints.sqlite"
        con = sqlite3.connect(str(db))
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            add_vp(con, "Carol", MAC_DIR, "S2")
            wal = db.with_name(db.name + "-wal")
            self.assertTrue(wal.exists() and wal.stat().st_size > 0, "前提：数据还在 -wal 里")
            main_only = self.tmp / "main-only.sqlite"
            main_only.write_bytes(db.read_bytes())
            self.assertNotIn("Carol", [r[0] for r in read_rows(main_only)], "前提：主文件里没有它")
            self.run_migrate(mac)
        finally:
            con.close()
        self.assertIn("Carol", [r[0] for r in read_rows(self.cfg["db_path"])])

    def test_source_database_is_never_modified(self):
        mac = self.mac_tree()
        self.local_db(["Bob"])
        before = tree_digest(mac)
        self.run_migrate(mac)
        self.assertEqual(tree_digest(mac), before)


class SameLocationTest(MigrateCase):
    def test_source_database_equal_to_the_local_one_is_refused(self):
        mac = self.mac_tree()
        self.write_config(db_path=str(mac / "voiceprints.sqlite"))
        before = tree_digest(mac)
        with self.assertRaises(ValueError) as ctx:
            self.run_migrate(mac)
        self.assertIn("声纹库", str(ctx.exception))
        self.assertEqual(tree_digest(mac), before, "拒绝之前不能动来源")

    def test_source_transcripts_equal_to_the_local_ones_is_refused(self):
        mac = self.mac_tree()
        self.write_config(output_dir=str(mac / "transcripts"))
        with self.assertRaises(ValueError) as ctx:
            self.run_migrate(mac)
        self.assertIn("转写稿目录", str(ctx.exception))


class AttachAudioLaterTest(MigrateCase):
    """补拷了原录音之后再迁移一次：不能多出第二份，本机做过的修改不能丢"""

    def put_audio(self):
        up = Path(self.cfg["upload_dir"])
        up.mkdir(parents=True, exist_ok=True)
        (up / "会议.m4a").write_bytes(b"ORIGINAL AUDIO")
        return up / "会议.m4a"

    def test_second_run_upgrades_in_place_instead_of_importing_a_duplicate(self):
        """原来的缺陷：第二次迁移多出 record_<新编号> 一份，旧的一份还留着"""
        mac = self.mac_tree()
        self.run_migrate(mac)
        self.assertEqual(self.dirs(), [OLD_NAME])
        audio = self.put_audio()
        new_rid = rec_id_for(audio)
        rep = self.run_migrate(mac, audio_maps=self.upload_map)
        self.assertEqual(rep["relinked"], 1)
        self.assertEqual(self.dirs(), [f"2026-11-30_1200_会议_{new_rid}"])      # 只有一份，目录名换成新编号
        data = T.load(Path(self.cfg["output_dir"]) / self.dirs()[0])
        self.assertEqual(data["rec_id"], new_rid)
        self.assertEqual(Path(data["source"]).resolve(), audio.resolve())

    def test_local_edits_survive_the_upgrade(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        d = Path(self.cfg["output_dir"]) / OLD_NAME
        local = T.load(d)
        local["utterances"][0]["text"] = "我在本机改过的"
        local["rev"] = 99
        T.save(d, local)
        (d / "summary.zh.md").write_text("本机生成的摘要", encoding="utf-8")
        self.put_audio()
        self.run_migrate(mac, audio_maps=self.upload_map)
        new = Path(self.cfg["output_dir"]) / self.dirs()[0]
        data = T.load(new)
        self.assertEqual(data["utterances"][0]["text"], "我在本机改过的")
        self.assertEqual(data["rev"], 99)
        self.assertEqual((new / "summary.zh.md").read_text(encoding="utf-8"), "本机生成的摘要")

    def test_voiceprints_and_history_follow_the_rename(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        self.put_audio()
        self.run_migrate(mac, audio_maps=self.upload_map)
        new_dir = str((Path(self.cfg["output_dir"]) / self.dirs()[0]).resolve())
        self.assertEqual(read_rows(self.cfg["db_path"]), [("Alice", new_dir, "S1")])     # 没有留在旧路径上的行
        entry = json.loads((Path(self.cfg["output_dir"]) / self.dirs()[0] / "history" / "000001.json").read_text(encoding="utf-8"))
        self.assertEqual(entry["db"]["pairs"], [[new_dir, "S1"]])
        correction = Path(self.cfg["learning_dir"]) / "corrections.jsonl"
        self.assertEqual(json.loads(correction.read_text(encoding="utf-8"))["transcript"], self.dirs()[0])

    def test_library_now_shows_the_recording_as_already_transcribed(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        self.put_audio()
        self.run_migrate(mac, audio_maps=self.upload_map)
        items = [i for i in library.scan(self.cfg)["items"] if i["name"] == "会议.m4a"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["transcript_id"], self.dirs()[0])        # 不会再被当成“还没转写”

    def test_audio_unavailable_after_relink_preserves_the_import(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        audio = self.put_audio()
        self.run_migrate(mac, audio_maps=self.upload_map)
        dirs = self.dirs()
        audio.unlink()
        self.run_migrate(mac, audio_maps=self.upload_map)
        self.assertEqual(self.dirs(), dirs)

    def test_retry_after_failed_directory_rename_preserves_local_edits(self):
        from unittest import mock
        mac = self.mac_tree()
        self.run_migrate(mac)
        d = Path(self.cfg["output_dir"]) / OLD_NAME
        data = T.load(d)
        data["title"] = "我在 Windows 改的标题"
        T.save(d, data)
        self.put_audio()
        with mock.patch.object(Path, "rename", side_effect=OSError("暂时无法改名")), self.assertRaises(OSError):
            self.run_migrate(mac, audio_maps=self.upload_map)
        self.run_migrate(mac, audio_maps=self.upload_map)
        self.assertEqual(len(self.dirs()), 1)
        current = Path(self.cfg["output_dir"]) / self.dirs()[0]
        self.assertEqual(T.load(current)["title"], "我在 Windows 改的标题")
        self.assertEqual(read_rows(self.cfg["db_path"])[0][1], str(current.resolve()))

    def test_retry_does_not_recreate_a_removed_voiceprint(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        with contextlib.closing(sqlite3.connect(self.cfg["db_path"])) as con, con:
            con.execute("DELETE FROM embeddings")
        self.put_audio()
        self.run_migrate(mac, audio_maps=self.upload_map)
        self.assertEqual(read_rows(self.cfg["db_path"]), [])

    def test_a_third_run_changes_nothing(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        self.put_audio()
        self.run_migrate(mac, audio_maps=self.upload_map)
        names, rows = self.dirs(), read_rows(self.cfg["db_path"])
        rep = self.run_migrate(mac, audio_maps=self.upload_map)
        self.assertEqual((self.dirs(), read_rows(self.cfg["db_path"]), rep["relinked"]), (names, rows, 0))

    def test_dry_run_reports_the_upgrade_without_doing_it(self):
        mac = self.mac_tree()
        self.run_migrate(mac)
        self.put_audio()
        before = self.dirs()
        lines = []
        migrate.migrate(self.cfg, mac, dry_run=True, audio_maps=self.upload_map, progress=lines.append)
        self.assertEqual(self.dirs(), before)
        self.assertTrue(any("升级" in ln for ln in lines), lines)


class UploadsCopiedFirstTest(MigrateCase):
    """原来的缺陷：先决定录音编号、最后才拷上传的音频，于是编号按“文件不存在”算，之后界面里这条录音对不上转写稿"""

    def test_one_run_with_uploads_links_the_audio_and_the_transcript(self):
        mac = self.mac_tree(with_uploaded_audio=True)
        rep = self.run_migrate(mac, audio_maps=self.upload_map)
        audio = Path(self.cfg["upload_dir"]) / "会议.m4a"
        self.assertTrue(audio.exists())
        self.assertEqual(rep["audio_linked"], 1)
        self.assertEqual(self.dirs(), [f"2026-11-30_1200_会议_{rec_id_for(audio)}"])
        item = next(i for i in library.scan(self.cfg)["items"] if i["name"] == "会议.m4a")
        self.assertEqual(item["transcript_id"], self.dirs()[0])

    def test_existing_different_upload_is_not_attached(self):
        mac = self.mac_tree(with_uploaded_audio=True)
        upload = Path(self.cfg["upload_dir"]) / "会议.m4a"
        upload.parent.mkdir()
        upload.write_bytes(b"DIFFERENT AUDIO")
        report = self.run_migrate(mac, audio_maps=self.upload_map)
        self.assertEqual(report["audio_linked"], 0)
        self.assertEqual(upload.read_bytes(), b"DIFFERENT AUDIO")
        self.assertEqual(self.dirs(), [OLD_NAME])

    def test_dry_run_knows_the_upload_will_be_there(self):
        mac = self.mac_tree(with_uploaded_audio=True)
        lines = []
        rep = migrate.migrate(self.cfg, mac, dry_run=True, audio_maps=self.upload_map, progress=lines.append)
        self.assertEqual(rep["audio_linked"], 1)
        self.assertFalse(Path(self.cfg["upload_dir"]).exists(), "试运行什么都不能写")
        self.assertTrue(any("改编号" in ln for ln in lines), lines)


class DryRunSideEffectsTest(MigrateCase):
    def run_cli(self, *argv):
        try:
            from voicenote import cli
        except ImportError:
            self.skipTest("没装 numpy")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cli.main(list(argv))
        return out.getvalue()

    def test_dry_run_does_not_write_state_or_make_a_backup(self):
        """承诺了“什么都不写”：启动时的版本备份、state.json 不能抢在前面发生"""
        mac = self.mac_tree()
        self.local_db_with_data()
        from voicenote import config as C
        state = C.CONFIG_PATH.parent / "state.json"
        self.assertFalse(state.exists())
        self.run_cli("migrate", str(mac), "--dry-run")
        self.assertFalse(state.exists())
        self.assertFalse(Path(self.cfg["backup_dir"]).exists())

    def test_a_real_run_still_does_the_startup_check(self):
        mac = self.mac_tree()
        from voicenote import config as C
        self.run_cli("migrate", str(mac))
        self.assertTrue((C.CONFIG_PATH.parent / "state.json").exists())

    def local_db_with_data(self):
        """本机已经有数据：这时版本变化才会触发备份"""
        Path(self.cfg["output_dir"], "t").mkdir(parents=True)
        Path(self.cfg["output_dir"], "t", "transcript.json").write_text("{}", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
