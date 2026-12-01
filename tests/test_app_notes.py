"""会议摘要：子要点的层次、每条的出处、行动项勾选写回文件"""
import http.client
import json
import threading
import unittest

import helpers as h
from voicenote import gui, notes, store


def summary_reply(system, user):
    return {
        "title": "试用许可",
        "overview": {"text": "讨论试用许可的流程。", "refs": [0]},
        "summary": [{"topic": "流程", "points": [
            {"text": "先发 MAC 地址", "refs": [1], "details": [{"text": "主机 ID", "refs": [2]}]}]}],
        "decisions": [{"decision": "新的 MSC One 许可，65 个 token", "context": None, "refs": [3],
                       "details": [{"text": "每位用户 13 个 token，共 5 人", "refs": [4]}, "只在德国使用"]}],
        "action_items": [
            {"owner": "Customer", "task": "发送 MAC 地址", "due": None, "refs": [1, 2],
             "details": [{"text": "要许可服务器或电脑的 MAC", "refs": [2]}, {"text": "", "refs": []}]},
            {"owner": None, "task": "准备协议", "due": "12 月 10 日", "refs": [5], "details": None}],
        "open_questions": [{"question": "报价用哪个实体？", "owner": None, "refs": [6], "details": []}],
    }


class NotesBase(h.AppTestCase):
    def setUp(self):
        super().setUp()
        self.use_llm(summary_reply)
        self.d = self.make("t", [f"第{i}句原话" for i in range(8)])
        store.get(self.cfg, "t")

    def gen(self):
        return notes.generate(self.cfg, self.d, "summary", "zh")


class RenderTest(NotesBase):
    def test_details_are_indented_sublists_with_own_refs(self):
        md = self.gen()["markdown"].split("\n")
        i = next(k for k, ln in enumerate(md) if ln.startswith("- [ ] **Customer**"))
        self.assertTrue(md[i + 1].startswith("  - 要许可服务器或电脑的 MAC"))
        self.assertRegex(md[i + 1], r"[\u2460-\u2473]$")           # 子要点有自己的出处
        self.assertEqual(sum(1 for ln in md[i + 1:i + 4] if ln.startswith("  - ")), 1)   # 空的子要点被丢掉
        j = next(k for k, ln in enumerate(md) if ln.startswith("- 新的 MSC One"))
        self.assertTrue(md[j + 1].startswith("  - 每位用户 13") and md[j + 2].startswith("  - 只在德国使用"))  # 字符串形式的子要点也接受

    def test_every_headline_has_refs_and_the_sources_list_matches(self):
        res = self.gen()
        md = res["markdown"]
        for ln in md.split("\n"):
            if ln.startswith("- [ ]") or ln.startswith("- 新的"):
                self.assertRegex(ln, r"[\u2460-\u2473]")
        self.assertIn("## 引用原文", md)
        self.assertEqual(sorted(res["refs"].values()), list(range(7)))   # 回复里引用了 0–6 这七句，同一句始终同一个数字
        for uid in res["refs"].values():
            self.assertIn(uid, range(8))

    def test_no_details_is_fine(self):
        self.use_llm(lambda s, u: {"title": "x", "overview": {"text": "y", "refs": []}, "summary": [], "decisions": [],
                                   "action_items": [{"owner": "A", "task": "t"}], "open_questions": []})
        self.assertIn("- [ ] **A**: t", self.gen()["markdown"])

    def test_prompt_mentions_details_and_roles(self):
        srv = self.llm_server
        self.gen()
        system = srv.calls[0]["system"]
        self.assertIn("details", system)
        self.assertIn(f"0 to {notes.MAX_DETAILS}", system)


class CheckTest(NotesBase):
    def line_of(self, md, prefix):
        return next(k for k, ln in enumerate(md.split("\n")) if ln.startswith(prefix))

    def test_check_and_uncheck_rewrite_the_file(self):
        md = self.gen()["markdown"]
        n = self.line_of(md, "- [ ] **Customer**")
        r = notes.set_check(self.d, "zh", n, True, md.split("\n")[n])
        self.assertTrue(r["line"].startswith("- [x] **Customer**"))
        self.assertTrue(notes.read(self.d, "summary", "zh")["markdown"].split("\n")[n].startswith("- [x]"))
        # 其他行一个字都没动
        a, b = md.split("\n"), notes.read(self.d, "summary", "zh")["markdown"].split("\n")
        self.assertEqual([x for k, x in enumerate(a) if k != n], [x for k, x in enumerate(b) if k != n])
        notes.set_check(self.d, "zh", n, False, b[n])
        self.assertEqual(notes.read(self.d, "summary", "zh")["markdown"], md)

    def test_request_with_old_state_still_matches(self):
        md = self.gen()["markdown"]
        n = self.line_of(md, "- [ ] **Customer**")
        notes.set_check(self.d, "zh", n, True, md.split("\n")[n])
        notes.set_check(self.d, "zh", n, True, md.split("\n")[n])   # 第二次带的还是旧状态：幂等，不报错
        self.assertTrue(notes.read(self.d, "summary", "zh")["markdown"].split("\n")[n].startswith("- [x]"))

    def test_wrong_line_or_changed_file_is_rejected(self):
        md = self.gen()["markdown"]
        n = self.line_of(md, "- [ ] **Customer**")
        with self.assertRaises(notes.NoteError):
            notes.set_check(self.d, "zh", 0, True, "# 标题")                  # 不是行动项
        with self.assertRaises(notes.NoteError):
            notes.set_check(self.d, "zh", n, True, "- [ ] **别人**: 别的任务")   # 界面上的和文件里的不是同一条
        with self.assertRaises(notes.NoteError):
            notes.set_check(self.d, "zh", 9999, True, "- [ ] x")
        with self.assertRaises(notes.NoteError):
            notes.set_check(self.d, "zh", n, "yes", md.split("\n")[n])
        with self.assertRaises(notes.NoteError):
            notes.set_check(self.d, "en", n, True, md.split("\n")[n])          # 没有英文版

    def test_nested_task_lines_are_supported(self):
        md = self.gen()["markdown"]
        p = self.d / "summary.zh.md"
        p.write_text(md + "\n  - [ ] 子任务\n", encoding="utf-8")
        n = len(p.read_text(encoding="utf-8").split("\n")) - 2
        notes.set_check(self.d, "zh", n, True, "- [ ] 子任务")
        self.assertIn("  - [x] 子任务", p.read_text(encoding="utf-8"))

    def test_regenerate_resets_checks(self):
        md = self.gen()["markdown"]
        n = self.line_of(md, "- [ ] **Customer**")
        notes.set_check(self.d, "zh", n, True, md.split("\n")[n])
        self.assertNotIn("- [x]", self.gen()["markdown"])


class CheckHttpTest(NotesBase):
    def setUp(self):
        super().setUp()
        self.srv = gui.make_server(0)
        self.srv.daemon_threads = False   # 关闭时等处理请求的线程做完（它们可能还在写日志）
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def post(self, path, body):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", path, body=json.dumps(body), headers={
            "Host": f"127.0.0.1:{self.port}", "X-Requested-With": "voicenote", "Content-Type": "application/json"})
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def test_route(self):
        md = self.gen()["markdown"]
        n = next(k for k, ln in enumerate(md.split("\n")) if ln.startswith("- [ ] **Customer**"))
        st, r = self.post("/api/transcripts/t/note/summary/zh/check", {"line": n, "checked": True, "expect": md.split("\n")[n]})
        self.assertEqual(st, 200)
        self.assertTrue(r["line"].startswith("- [x]"))
        st, r = self.post("/api/transcripts/t/note/summary/zh/check", {"line": 0, "checked": True, "expect": "x"})
        self.assertEqual(st, 400)
        st, _ = self.post("/api/transcripts/t/note/summary/fr/check", {"line": n, "checked": True, "expect": ""})
        self.assertEqual(st, 404)


if __name__ == "__main__":
    unittest.main()
