"""声纹库的 SQLite 部分（审查记录 L2）：合并说话人后改记、撤销时放回。
这几个方法不做数值计算；没装 numpy（比如 CI）时，只为了能 import 而放一个空壳，用完撤掉。"""
import sys
import types
import unittest

import helpers as h


def _import_voiceprint():
    try:
        import numpy  # noqa: F401
        stubbed = False
    except ImportError:
        stub = types.ModuleType("numpy")
        stub.ndarray = object
        stub.float32 = float
        sys.modules["numpy"] = stub
        stubbed = True
    from voicenote import voiceprint
    return voiceprint, stubbed


class VoiceDBTest(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.vp, self.stubbed = _import_voiceprint()
        self.db = self.vp.VoiceDB(str(self.tmp / "v.sqlite"))
        pid = self.db.person_id("周瑜")
        for spk in ("S1", "S2"):
            self.db.con.execute("INSERT INTO embeddings(person_id, model, source, speaker, dim, vec, created) "
                                "VALUES(?,?,?,?,?,?,?)", (pid, "m", "/rec/a", spk, 2, b"\x00\x01", "now"))
        self.db.con.commit()

    def tearDown(self):
        self.db.con.close()
        if self.stubbed:
            sys.modules.pop("numpy", None)
            sys.modules.pop("voicenote.voiceprint", None)
        super().tearDown()

    def speakers(self):
        return sorted(r[0] for r in self.db.con.execute("SELECT speaker FROM embeddings WHERE source='/rec/a'"))

    def test_rekey_moves_rows_to_surviving_speaker(self):
        self.db.rekey("/rec/a", "S2", "S1")
        self.assertEqual(self.speakers(), ["S1", "S1"])

    def test_rekey_only_touches_that_source(self):
        self.db.con.execute("INSERT INTO embeddings(person_id, model, source, speaker, dim, vec, created) "
                            "SELECT person_id, model, '/rec/b', 'S2', dim, vec, created FROM embeddings LIMIT 1")
        self.db.rekey("/rec/a", "S2", "S1")
        self.assertEqual(self.db.con.execute("SELECT speaker FROM embeddings WHERE source='/rec/b'").fetchone()[0], "S2")

    def test_export_and_replace_roundtrip(self):
        pairs = [("/rec/a", "S1"), ("/rec/a", "S2")]
        rows = self.db.export_rows(pairs)
        self.assertEqual(len(rows), 2)
        self.db.rekey("/rec/a", "S2", "S1")
        self.db.replace_rows(pairs, rows)
        self.assertEqual(self.speakers(), ["S1", "S2"])


if __name__ == "__main__":
    unittest.main()
