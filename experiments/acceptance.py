"""在 Mac 上用 voicenote.memos_control 对「VN测试」录音做验收（规格 C5–C8）。拒绝对别的录音动手。"""
import subprocess, sys, time
sys.path.insert(0, ".")
from voicenote import config as C, library, memos_control as mc

cfg = dict(C.load_config(), memos_control_enabled=True)
m = mc.Memos(cfg)
def items(): return [i for i in library.scan(cfg)["items"] if i["title"].startswith("VN测试")]
def rid(title, dur=None):
    c = [i for i in items() if i["title"] == title and (dur is None or abs(i["duration"] - dur) < 0.5)]
    assert len(c) == 1, (title, len(c)); return c[0]["id"]
def guard(title): assert title.startswith("VN测试"), "拒绝：不是测试录音"
def state(): return [(r["ZUNIQUEID"][:8], mc._title(r), r["ZEVICTIONDATE"]) for r in mc.read_rows(m.memo_dir())]
def show(x): print("  ", x)

print("== C5 dry-run：4 条测试录音各选中一次（不点删除 / 不写名称）")
before = state()
for t, d in [("VN测试A", 11.07), ("VN测试C", None), ("VN测试B", None), ("VN测试A", 3.77)]:
    guard(t); m.steps = []
    r = m.delete(rid(t, d), dry_run=True)
    show((t, d, r["evidence"]))
assert state() == before; print("  数据库没变 ✔")

print("== C6 重命名：VN测试B → VN测试B3 → 改回")
m.steps = []; r = m.rename(rid("VN测试B"), "VN测试B3"); show(r["steps"])
after = state(); show([x for x in after if x[1].startswith("VN测试B")])
m.steps = []; r = m.rename(rid("VN测试B3"), "VN测试B"); show(r["steps"])
assert state() == before; print("  已改回，数据库回到原样 ✔")

print("== C7 删除：VN测试C")
m.steps = []; r = m.delete(rid("VN测试C")); show(r["steps"])
now = state(); show([x for x in now if x != next(y for y in before if y[0] == x[0])])
print("  VN测试C 还在列表里吗：", any(i["title"] == "VN测试C" for i in library.scan(cfg)["items"]))
m._menu("undo", True); time.sleep(2)
print("  撤销后和原样一致：", state() == before)

print("== C8 故意制造错误")
# ① 选中后多按一次 ↓，让选中的变成别的行，核对必须失败
row = m.lookup(rid("VN测试B")); m.steps = []; m.select(row); m._key("down")
try: m.verify_selected(row); print("  ① 没有发现选歪！✘")
except mc.MemosError as e: print("  ① 发现选歪并中止：", e)
# ② 别的程序在最前面：脚本会先把语音备忘录调回前台再动手（Firefox / Excel 会自己抢前台），所以这里不再中止；
#    “调了仍不在最前面就中止”由 tests/test_app_memos.py 里的假执行器覆盖，真机上没法稳定制造
subprocess.run(["osascript", "-e", 'tell application "Finder" to activate'], check=True); time.sleep(1)
st, f = m.run("focus"); print("  ② Finder 在最前面时读界面（先调回前台）：", st, f)
st, f = m.run("key", 126); print("  ② 按键：", st, f)
m.run("activate")
assert state() == before; print("  全部验收完，数据库回到原样 ✔")
