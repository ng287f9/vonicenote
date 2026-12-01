"""删除 / 重命名「语音备忘录」里的录音（voicenote/memos_control.py）。

这里用一个“假的语音备忘录”：真的 sqlite 数据库 + 一个会按方向键移动选中项、会响应菜单的假界面。
它按 docs/voice-memos-findings.md 里在用户 Mac 上实测到的行为来写（删除只是给 ZEVICTIONDATE 赋值，撤销清空；
改名同时改 ZENCRYPTEDTITLE 和 ZCUSTOMLABELFORSORTING）。**这些测试只能证明代码按这个模型工作，
不能替代 Mac 上的验收（规格 C5–C8）。**
"""
import http.client
import json
import re
import sqlite3
import threading
import unittest
from pathlib import Path

import helpers as h
from voicenote import gui, library, memos_control as mc

COLS = ("Z_PK INTEGER PRIMARY KEY, ZUNIQUEID TEXT, ZPATH TEXT, ZENCRYPTEDTITLE TEXT, ZCUSTOMLABELFORSORTING TEXT, "
        "ZCUSTOMLABEL TEXT, ZDATE REAL, ZDURATION REAL, ZEVICTIONDATE REAL, ZFOLDER INTEGER, ZFLAGS INTEGER")


def dur_text(sec):
    sec = int(round(sec))
    return f"{sec // 60}分钟, {sec % 60}秒钟" if sec >= 60 else f"{sec}秒钟"


class FakeVoiceMemos:
    """假的「语音备忘录」。executor(name, *args) 的行为和真的 osascript 执行器一致：返回 (状态, [字段])"""

    def __init__(self, memo_dir, rows):
        self.dir = Path(memo_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = self.dir / "CloudRecordings.db"
        con = sqlite3.connect(self.db)
        con.execute(f"CREATE TABLE ZCLOUDRECORDING ({COLS})")
        for i, (title, date, duration) in enumerate(rows, 1):
            path = f"2026120{i} 10000{i}.m4a"
            (self.dir / path).write_bytes(b"x" * 100)
            con.execute("INSERT INTO ZCLOUDRECORDING VALUES (?,?,?,?,?,?,?,?,NULL,NULL,1548)",
                        (i, f"UID{i:030d}", path, title, title, "2026-12-0%d" % i, date, duration))
        con.commit()
        con.close()
        self.focus = 0
        self.focus_offset = 0          # 让界面“选歪”：显示的是别的行（只改显示；真实的选歪用 drop 模拟）
        self.drop = set()              # 这些键码按了没有效果（模拟按键被别的程序抢走）
        self.focus_role = "AXButton"
        self.calls, self.keys, self.menu_clicks, self.writes = [], [], [], []
        self.undo_stack, self.editing, self.edit_title = [], False, None
        self.misbehave = None          # "other_too" | "no_effect" | None
        self.field_title_override = None
        self.front = True

    # ---- 数据库（App 自己写）
    def _sql(self, sql, *a):
        con = sqlite3.connect(self.db)
        try:
            cur = con.execute(sql, a)
            con.commit()
            return cur.fetchall()
        finally:
            con.close()

    def visible(self):
        return self._sql("SELECT ZUNIQUEID, ZENCRYPTEDTITLE, ZDURATION FROM ZCLOUDRECORDING WHERE ZEVICTIONDATE IS NULL ORDER BY ZDATE DESC")

    def row(self, title):
        return self._sql("SELECT ZUNIQUEID, ZPATH, ZEVICTIONDATE FROM ZCLOUDRECORDING WHERE ZENCRYPTEDTITLE=?", title)

    def state(self):
        return self._sql("SELECT ZUNIQUEID, ZENCRYPTEDTITLE, ZCUSTOMLABELFORSORTING, ZEVICTIONDATE FROM ZCLOUDRECORDING ORDER BY Z_PK")

    # ---- 执行器
    def __call__(self, name, *args, **kw):
        self.calls.append((name, args))
        if not self.front and name in ("key", "menu", "focus", "field"):
            return "ABORT", ["语音备忘录不在最前面"]
        if name == "activate":
            return "OK", ["True"]
        if name == "access":
            return "OK", ["1"]
        vis = self.visible()
        if name == "focus":
            if not vis:
                return "OK", ["", "", "", "false"]
            u, t, d = vis[min(max(self.focus + self.focus_offset, 0), len(vis) - 1)]
            return "OK", [self.focus_role, f"{t}, 晚上8:23, 可使用听写文本", dur_text(d), "true"]
        if name == "key":
            for code in map(int, args):
                self.keys.append(code)
                if code in self.drop:
                    continue
                if code == 125:
                    self.focus = min(self.focus + 1, len(vis) - 1)
                elif code == 126:
                    self.focus = max(self.focus - 1, 0)
                elif code == 53:
                    self.editing = False
                elif code == 36 and self.editing:
                    self._commit_rename(vis)
                vis = self.visible()
            return "OK", []
        if name == "menu":
            menu, item, do = args
            self.menu_clicks.append((menu, item, do))
            if item not in ("删除", "撤销", "重新命名"):
                return "NOTFOUND", ["复制、粘贴、"]
            if item == "撤销" and not self.undo_stack:
                return "DISABLED", ["撤销"]
            if do == "yes":
                if item == "删除":
                    self._delete(vis)
                elif item == "撤销":
                    for sql, a in self.undo_stack.pop():
                        self._sql(sql, *a)
                elif item == "重新命名":
                    self.editing = True
            return "OK", [item]
        if name == "field":
            mode = args[0]
            if not self.editing:
                return "NOTFOUND", ["没有找到获得焦点的输入框"]
            cur = vis[self.focus][1]
            if mode == "write":
                self.edit_title = args[1]
                self.writes.append(args[1])
            return "OK", [self.field_title_override if self.field_title_override is not None else cur]
        raise AssertionError("未知的脚本名 " + name)

    def _delete(self, vis):
        if self.misbehave == "no_effect":
            return
        u = vis[self.focus][0]
        undo = [("UPDATE ZCLOUDRECORDING SET ZEVICTIONDATE=NULL WHERE ZUNIQUEID=?", (u,))]
        self._sql("UPDATE ZCLOUDRECORDING SET ZEVICTIONDATE=817846685.2 WHERE ZUNIQUEID=?", u)
        if self.misbehave == "other_too":
            o = vis[(self.focus + 1) % len(vis)][0]
            self._sql("UPDATE ZCLOUDRECORDING SET ZEVICTIONDATE=817846685.2 WHERE ZUNIQUEID=?", o)
            undo.append(("UPDATE ZCLOUDRECORDING SET ZEVICTIONDATE=NULL WHERE ZUNIQUEID=?", (o,)))
        self.undo_stack.append(undo)

    def _commit_rename(self, vis):
        self.editing = False
        if self.misbehave == "no_effect" or self.edit_title is None:
            return
        u, old, _ = vis[self.focus]
        undo = [("UPDATE ZCLOUDRECORDING SET ZENCRYPTEDTITLE=?, ZCUSTOMLABELFORSORTING=? WHERE ZUNIQUEID=?", (old, old, u))]
        self._sql("UPDATE ZCLOUDRECORDING SET ZENCRYPTEDTITLE=?, ZCUSTOMLABELFORSORTING=? WHERE ZUNIQUEID=?", self.edit_title, self.edit_title, u)
        if self.misbehave == "other_too":
            o, oold, _ = vis[(self.focus + 1) % len(vis)]
            self._sql("UPDATE ZCLOUDRECORDING SET ZENCRYPTEDTITLE=? WHERE ZUNIQUEID=?", self.edit_title, o)
            undo.append(("UPDATE ZCLOUDRECORDING SET ZENCRYPTEDTITLE=? WHERE ZUNIQUEID=?", (oold, o)))
        self.undo_stack.append(undo)


ROWS = [("VN测试A", 817845747.7, 3.77), ("VN测试B", 817845771.6, 2.09), ("VN测试C", 817845792.8, 11.39), ("录音 2", 817808426.5, 3579.76)]


class MemosCase(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(memos_control_enabled=True)
        self.app = FakeVoiceMemos(self.tmp / "memos", ROWS)
        self.m = self.memos()

    def memos(self, **kw):
        return mc.Memos(self.cfg, executor=self.app, sleep=lambda s: None, memo_dir=self.tmp / "memos", system=kw.get("system", "Darwin"))

    def rid(self, title):
        name = self.app.row(title)[0][1]
        return next(i["id"] for i in library.scan(self.cfg)["items"] if i["name"] == name)

    def clicks(self, item):
        return [c for c in self.app.menu_clicks if c[1] == item and c[2] == "yes"]


class CapabilityTest(MemosCase):
    def test_not_macos_means_unsupported_and_nothing_runs(self):
        c = self.memos(system="Linux").capabilities()
        self.assertFalse(c["supported"])
        self.assertIn("macOS", c["reason"])
        self.assertEqual(self.app.calls, [])
        with self.assertRaises(mc.MemosError):
            self.memos(system="Linux").delete(self.rid("VN测试A"))
        self.assertEqual(self.app.calls, [])

    def test_disabled_by_default(self):
        self.write_config()   # 没有 memos_control_enabled
        c = mc.Memos(self.cfg, executor=self.app, memo_dir=self.tmp / "memos", system="Darwin").capabilities()
        self.assertFalse(c["supported"])
        self.assertFalse(c["enabled"])
        with self.assertRaises(mc.MemosError):
            mc.Memos(self.cfg, executor=self.app, memo_dir=self.tmp / "memos", system="Darwin").delete(self.rid("VN测试A"))
        self.assertEqual([c for c in self.app.calls if c[0] in ("key", "menu")], [])

    def test_enabled_on_mac(self):
        c = self.m.capabilities()
        self.assertTrue(c["supported"] and c["enabled"] and c["db_readable"])


class DeleteTest(MemosCase):
    def test_delete_selects_by_position_and_marks_only_target(self):
        before = self.app.state()
        res = self.m.delete(self.rid("VN测试A"))   # 按时间从新到旧：C、B、A、录音 2，A 在序号 2
        self.assertTrue(res["ok"])
        after = self.app.state()
        changed = [(b, a) for b, a in zip(before, after) if b != a]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0][0][1], "VN测试A")
        self.assertIsNotNone(changed[0][1][3])
        self.assertEqual(len(self.clicks("删除")), 1)
        self.assertEqual(self.clicks("撤销"), [])
        self.assertTrue(set(self.app.keys) <= {125, 126})
        self.assertEqual(self.app.keys[-2:], [125, 125])   # 回到顶之后按 ↓ 两次

    def test_deleted_recording_disappears_from_the_list(self):
        self.m.delete(self.rid("VN测试B"))
        names = [i["title"] for i in library.scan(self.cfg)["items"]]
        self.assertNotIn("VN测试B", names)
        self.assertIn("VN测试A", names)

    def test_wrong_row_selected_means_nothing_is_deleted(self):
        self.app.drop = {125}   # ↓ 全丢了：选中停在第一行，不是目标
        with self.assertRaises(mc.MemosError) as cm:
            self.m.delete(self.rid("VN测试B"))
        self.assertTrue(cm.exception.manual)
        self.assertEqual(self.clicks("删除"), [])
        self.assertTrue(all(r[3] is None for r in self.app.state()))

    def test_selection_is_retried_when_a_key_press_is_lost(self):
        """某次按键丢了（别的程序抢走前台的瞬间），选中偏了一行：还没写任何东西，重试一次就对了"""
        orig, state = self.app.__call__, {"drop": 1}

        def flaky(name, *args, **kw):
            if name == "key" and int(args[0]) == 125 and state["drop"]:
                state["drop"] -= 1
                return "OK", []   # 这次 ↓ 丢了
            return orig(name, *args, **kw)
        m = mc.Memos(self.cfg, executor=flaky, sleep=lambda s: None, memo_dir=self.tmp / "memos", system="Darwin")
        m.delete(self.rid("VN测试A"))
        self.assertEqual([r[1] for r in self.app.state() if r[3] is not None], ["VN测试A"])
        self.assertEqual(len(self.clicks("删除")), 1)

    def test_selection_moves_only_the_distance_when_current_row_is_known(self):
        """界面上现在选中的是第 2 行（VN测试B），目标是第 3 行（VN测试A）：只按 1 次 ↓，不再回到顶重数"""
        self.app.focus = 1
        self.m.delete(self.rid("VN测试A"), dry_run=True)
        self.assertEqual(self.app.keys, [125])
        self.app.keys.clear()
        self.m.delete(self.rid("VN测试C"), dry_run=True)   # 回到第 1 行：2 次 ↑
        self.assertEqual(self.app.keys, [126, 126])

    def test_selection_gives_up_after_three_tries_without_writing(self):
        self.app.drop = {125}
        with self.assertRaises(mc.MemosError):
            self.m.delete(self.rid("VN测试B"))
        # 第 1 次按相差的次数（0 次 ↑，1 次 ↓ 丢了）；第 2、3 次各回到顶（共 2 × (行数 + 2) 次 ↑）再往下
        self.assertEqual(self.app.keys.count(126), 2 * (len(ROWS) + 2))
        self.assertEqual(self.clicks("删除"), [])

    def test_other_row_also_changed_is_undone(self):
        self.app.misbehave = "other_too"
        before = self.app.state()
        with self.assertRaises(mc.MemosError) as cm:
            self.m.delete(self.rid("VN测试A"))
        self.assertIn("已撤销", str(cm.exception))
        self.assertEqual(len(self.clicks("撤销")), 1)
        self.assertEqual(self.app.state(), before)

    def test_no_change_in_db_reports_and_does_not_retry(self):
        self.app.misbehave = "no_effect"
        with self.assertRaises(mc.MemosError) as cm:
            self.m.delete(self.rid("VN测试A"))
        self.assertIn("没有确认", str(cm.exception))
        self.assertEqual(len(self.clicks("删除")), 1)   # 不重复点
        self.assertEqual(self.clicks("撤销"), [])

    def test_dry_run_selects_and_verifies_but_does_not_click(self):
        res = self.m.delete(self.rid("VN测试B"), dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertIn("VN测试B", res["evidence"])
        self.assertEqual(self.clicks("删除"), [])
        self.assertTrue(all(r[3] is None for r in self.app.state()))

    def test_indistinguishable_duplicate_is_refused(self):
        app = FakeVoiceMemos(self.tmp / "memos2", [("同名", 817845747.7, 5.0), ("同名", 817845700.0, 5.2)])
        self.write_config(memos_control_enabled=True, watch_dir=str(self.tmp / "memos2"))
        m = mc.Memos(self.cfg, executor=app, sleep=lambda s: None, memo_dir=self.tmp / "memos2", system="Darwin")
        rid = next(i["id"] for i in library.scan(self.cfg)["items"])
        with self.assertRaises(mc.MemosError) as cm:
            m.delete(rid)
        self.assertTrue(cm.exception.manual)
        self.assertEqual([c for c in app.menu_clicks if c[2] == "yes"], [])

    def test_same_name_but_different_duration_is_fine(self):
        app = FakeVoiceMemos(self.tmp / "memos2", [("VN测试A", 817845771.0, 11.0), ("VN测试A", 817845747.7, 4.0)])
        self.write_config(memos_control_enabled=True, watch_dir=str(self.tmp / "memos2"))
        m = mc.Memos(self.cfg, executor=app, sleep=lambda s: None, memo_dir=self.tmp / "memos2", system="Darwin")
        target = [i for i in library.scan(self.cfg)["items"] if abs(i["duration"] - 4.0) < 0.1][0]
        m.delete(target["id"])
        self.assertEqual([(r[1], r[3] is not None) for r in app.state()], [("VN测试A", False), ("VN测试A", True)])

    def test_expected_title_must_match(self):
        with self.assertRaises(mc.MemosError):
            self.m.delete(self.rid("VN测试A"), expect_title="别的名字")
        self.assertEqual(self.app.keys, [])

    def test_not_in_front_aborts_without_acting(self):
        self.app.front = False
        with self.assertRaises(mc.MemosError):
            self.m.delete(self.rid("VN测试A"))
        self.assertEqual(self.app.keys, [])
        self.assertEqual(self.clicks("删除"), [])

    def test_manual_mode_does_not_press_keys(self):
        self.app.focus = 1   # 用户自己点选了第 2 条
        self.m.delete(self.rid("VN测试B"), manual=True)
        self.assertEqual(self.app.keys, [])
        self.assertEqual(len(self.clicks("删除")), 1)

    def test_manual_mode_still_checks_what_is_selected(self):
        self.app.focus = 0   # 用户选的是 A，要删的是 B
        with self.assertRaises(mc.MemosError):
            self.m.delete(self.rid("VN测试B"), manual=True)
        self.assertEqual(self.clicks("删除"), [])

    def test_no_selection_in_list_asks_for_manual(self):
        self.app.focus_role = "AXGroup"
        with self.assertRaises(mc.MemosError) as cm:
            self.m.delete(self.rid("VN测试A"))
        self.assertTrue(cm.exception.manual)
        self.assertEqual(self.app.keys, [])

    def test_second_request_while_busy_is_rejected(self):
        mc._LOCK.acquire()
        try:
            with self.assertRaises(mc.Busy):
                self.m.delete(self.rid("VN测试A"))
        finally:
            mc._LOCK.release()
        self.assertEqual(self.app.keys, [])

    def test_lock_is_released_after_failure(self):
        self.app.misbehave = "no_effect"
        with self.assertRaises(mc.MemosError):
            self.m.delete(self.rid("VN测试A"))
        self.assertTrue(mc._LOCK.acquire(blocking=False))
        mc._LOCK.release()

    def test_uploaded_recording_is_not_in_voice_memos(self):
        up = self.tmp / "up"
        up.mkdir(exist_ok=True)
        (up / "我的录音.m4a").write_bytes(b"x" * 10)
        rid = next(i["id"] for i in library.scan(self.cfg)["items"] if i["origin"] == "upload")
        with self.assertRaises(mc.MemosError):
            self.m.delete(rid)


class RenameTest(MemosCase):
    def test_rename_changes_only_target_row(self):
        before = self.app.state()
        res = self.m.rename(self.rid("VN测试B"), "VN测试B2")
        self.assertEqual(res["title"], "VN测试B2")
        after = self.app.state()
        diff = [(b, a) for b, a in zip(before, after) if b != a]
        self.assertEqual(len(diff), 1)
        self.assertEqual((diff[0][1][1], diff[0][1][2]), ("VN测试B2", "VN测试B2"))

    def test_special_characters_are_passed_as_arguments_not_into_scripts(self):
        weird = 'VN "测试" \\ \'q\' 😀 末;`$(x)'
        self.m.rename(self.rid("VN测试A"), weird)
        self.assertEqual(self.app.writes, [weird])
        self.assertEqual([r[1] for r in self.app.state()][0], weird)
        for name, src in mc.SCRIPTS.items():
            self.assertNotIn("😀", src)

    def test_whitespace_is_normalised_and_bad_titles_refused(self):
        self.assertEqual(mc.clean_title("  a \n b\t"), "a b")
        for bad in ("", "   ", "x" * 201, "a\x07b", 5):
            with self.assertRaises(mc.MemosError):
                mc.clean_title(bad)
        with self.assertRaises(mc.MemosError):
            self.m.rename(self.rid("VN测试A"), "")
        self.assertEqual(self.app.keys, [])

    def test_field_with_other_title_cancels_with_esc_and_writes_nothing(self):
        self.app.field_title_override = "别的录音"
        before = self.app.state()
        with self.assertRaises(mc.MemosError):
            self.m.rename(self.rid("VN测试A"), "新名字")
        self.assertEqual(self.app.writes, [])
        self.assertIn(53, self.app.keys)
        self.assertNotIn(36, self.app.keys)
        self.assertEqual(self.app.state(), before)

    def test_other_row_also_renamed_is_undone(self):
        self.app.misbehave = "other_too"
        before = self.app.state()
        with self.assertRaises(mc.MemosError) as cm:
            self.m.rename(self.rid("VN测试A"), "新名字")
        self.assertIn("已撤销", str(cm.exception))
        self.assertEqual(self.app.state(), before)

    def test_no_change_reports_error_without_second_attempt(self):
        self.app.misbehave = "no_effect"
        with self.assertRaises(mc.MemosError) as cm:
            self.m.rename(self.rid("VN测试A"), "新名字")
        self.assertIn("没有确认", str(cm.exception))
        self.assertEqual(self.app.keys.count(36), 1)

    def test_same_title_is_refused(self):
        with self.assertRaises(mc.MemosError):
            self.m.rename(self.rid("VN测试A"), "VN测试A")
        self.assertEqual(self.clicks("重新命名"), [])

    def test_dry_run_does_not_open_rename(self):
        res = self.m.rename(self.rid("VN测试C"), "新名字", dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(self.clicks("重新命名"), [])

    def test_wrong_menu_name_lists_what_was_found(self):
        m = mc.Memos(dict(self.cfg, memos_menu_names={"rename": "Rename"}), executor=self.app, sleep=lambda s: None,
                     memo_dir=self.tmp / "memos", system="Darwin")
        with self.assertRaises(mc.MemosError) as cm:
            m.rename(self.rid("VN测试A"), "x")
        self.assertIn("找不到", str(cm.exception))
        self.assertIn("复制", str(cm.exception))


class TitleSyncTest(MemosCase):
    """已转录的录音改标题：同步改「语音备忘录」里的名称。原录音不在了就静默跳过"""

    def setUp(self):
        super().setUp()
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        # 让 gui 里新建的 Memos 用假的语音备忘录
        self._orig_init = mc.Memos.__init__
        app, tmp = self.app, self.tmp

        def init(me, cfg, executor=None, sleep=None, memo_dir=None, system=None):
            self._orig_init(me, cfg, executor=app, sleep=lambda s: None, memo_dir=tmp / "memos", system="Darwin")
        mc.Memos.__init__ = init

    def tearDown(self):
        mc.Memos.__init__ = self._orig_init
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def patch_title(self, tid, title):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("PATCH", f"/api/transcripts/{tid}/title", body=json.dumps({"title": title}),
                  headers={"Host": f"127.0.0.1:{self.port}", "X-Requested-With": "voicenote", "Content-Type": "application/json"})
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def make_for(self, memo_title):
        rid = self.rid(memo_title)
        self.make("tr1", ["你好"], rec_id=rid)
        return rid

    def test_rename_transcript_also_renames_voice_memo(self):
        self.make_for("VN测试B")
        st, data = self.patch_title("tr1", "项目周会")
        self.assertEqual(st, 200)
        self.assertEqual(data["data"]["title"], "项目周会")
        self.assertEqual(data["memos"], {"ok": True})
        self.assertIn("项目周会", [r[1] for r in self.app.state()])
        self.assertNotIn("VN测试B", [r[1] for r in self.app.state()])

    def test_recording_already_deleted_is_skipped_silently(self):
        rid = self.make_for("VN测试B")
        self.m.delete(rid)   # 原录音进了「最近删除」
        keys_before = len(self.app.keys)
        st, data = self.patch_title("tr1", "项目周会")
        self.assertEqual(st, 200)
        self.assertEqual(data["data"]["title"], "项目周会")   # VoiceNote 里照常改名
        self.assertTrue(data["memos"]["ok"])
        self.assertIn("skipped", data["memos"])
        self.assertEqual(len(self.app.keys), keys_before)    # 没有去按任何键

    def test_sync_off_does_not_touch_voice_memos(self):
        self.write_config(memos_control_enabled=True, memos_sync_title=False)
        self.make_for("VN测试B")
        st, data = self.patch_title("tr1", "项目周会")
        self.assertEqual(st, 200)
        self.assertNotIn("memos", data)
        self.assertEqual(self.app.keys, [])

    def test_sync_failure_is_reported_but_rename_stays(self):
        self.make_for("VN测试B")
        self.app.field_title_override = "别的录音"   # 输入框里的标题对不上：取消，没改名
        st, data = self.patch_title("tr1", "项目周会")
        self.assertEqual(st, 200)
        self.assertEqual(data["data"]["title"], "项目周会")
        self.assertFalse(data["memos"]["ok"])
        self.assertIn("VN测试B", [r[1] for r in self.app.state()])


class StaticSafetyTest(unittest.TestCase):
    """规格 C2：静态检查。AppleScript 没法在这里运行，只能检查这些约束"""
    src = Path(mc.__file__).read_text(encoding="utf-8")

    def code(self, script):
        return "\n".join(ln for ln in script.splitlines() if ln.strip() and not ln.strip().startswith("--"))

    def test_key_whitelist(self):
        self.assertEqual(set(mc.KEYS.values()), {125, 126, 36, 53})
        for name, s in mc.SCRIPTS.items():
            for m in re.finditer(r"key code\s+(\S+)", self.code(s)):
                self.assertEqual((name, m.group(1)), ("key", "xCode"))   # 只有 key 脚本按键，而且键码来自参数

    def test_no_keystroke_and_no_user_text_in_scripts(self):
        for name, s in mc.SCRIPTS.items():
            self.assertNotIn("keystroke", self.code(s), name)
            self.assertNotIn("do shell script", self.code(s), name)
            self.assertNotIn("delete ", self.code(s).replace("delete\"", ""), name) if name != "menu" else None

    def test_variables_start_with_x(self):
        for name, s in mc.SCRIPTS.items():
            for ln in self.code(s).splitlines():
                ln = ln.strip()
                for m in re.finditer(r"\bset\s+(\w+)\s+to\b", ln):
                    self.assertTrue(m.group(1).startswith("x"), f"{name}: {ln}")
                for m in re.finditer(r"\brepeat with\s+(\w+)\s+in\b", ln):
                    self.assertTrue(m.group(1).startswith("x"), f"{name}: {ln}")
                m = re.match(r"on\s+(\w+)(?:\((.*)\))?", ln)
                if m and m.group(1) not in ("run", "error"):
                    self.assertTrue(m.group(1).startswith("x"), f"{name}: {ln}")
                if m and m.group(2):
                    for a in m.group(2).split(","):
                        self.assertTrue(a.strip().startswith("x"), f"{name}: {ln}")
                if ln.startswith("on run"):
                    self.assertIn("xArgv", ln)

    def test_every_script_touches_only_voice_memos(self):
        for name, s in mc.SCRIPTS.items():
            self.assertIn("com.apple.VoiceMemos", s, name)

    def test_no_writes_to_the_database_or_recordings(self):
        code = "\n".join(ln.split("#")[0] for ln in self.src.splitlines())
        for bad in (r"\bINSERT\b", r"\bUPDATE\b", r"\bDELETE\s+FROM\b", r"\bDROP\b", r"\bALTER\b", r"os\.remove", r"os\.unlink",
                    r"\.unlink\(", r"rmtree", r"os\.rename", r"os\.replace", r"\.rename\(", r"shutil\.move", r"open\([^)]*['\"][wax]"):
            self.assertIsNone(re.search(bad, code), bad)
        self.assertIn("mode=ro", code)
        self.assertEqual(len(re.findall(r"sqlite3\.connect", code)), 1)


class GuiTest(MemosCase):
    def setUp(self):
        super().setUp()
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hd = {"Host": f"127.0.0.1:{self.port}", "X-Requested-With": "voicenote", "Content-Type": "application/json"}
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=hd)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw)

    def test_capabilities_endpoint(self):
        st, data = self.call("GET", "/api/memos/capabilities")
        self.assertEqual(st, 200)
        self.assertIn("supported", data)

    def test_delete_needs_confirm(self):
        st, data = self.call("POST", f"/api/recordings/{self.rid('VN测试A')}/delete", {})
        self.assertEqual(st, 400)
        self.assertIn("确认", data["error"])

    def test_errors_carry_manual_flag_and_are_logged(self):
        # 非 macOS（测试环境）下接口报错，且不会碰任何界面
        import platform
        if platform.system() == "Darwin":
            self.skipTest("在 Mac 上这个接口会真的去控制语音备忘录")
        st, data = self.call("POST", f"/api/recordings/{self.rid('VN测试A')}/rename", {"title": "x"})
        self.assertEqual(st, 400)
        self.assertIn("macOS", data["error"])
        self.assertIn("manual", data)
        st, log = self.call("GET", "/api/activity?errors=1")
        self.assertTrue(any("语音备忘录" in i.get("op", i.get("label", "")) for i in log["items"]), log)

    def test_settings_expose_the_flags(self):
        st, data = self.call("PUT", "/api/settings", {"memos_control_enabled": False})
        self.assertEqual(st, 200)
        self.assertIn("memos_control_enabled", data)


if __name__ == "__main__":
    unittest.main()
