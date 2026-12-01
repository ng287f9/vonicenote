"""提速之后在 Mac 上重新验收：只用 VN测试B、VN测试A（4 秒）。拒绝对别的录音动手。记录每步用时。"""
import sys, time
sys.path.insert(0, ".")
from voicenote import config as C, library, memos_control as mc

cfg = dict(C.load_config(), memos_control_enabled=True)
def items(): return library.scan(cfg)["items"]
def rid(title): c = [i for i in items() if i["title"] == title]; assert len(c) == 1, title; return c[0]["id"]
def state(): return [(r["ZUNIQUEID"][:8], mc._title(r), r["ZEVICTIONDATE"]) for r in mc.read_rows(library.find_memo_dir(cfg))]
def timed(label, fn):
    t = time.time(); r = fn(); print(f"  {label}：{time.time() - t:.1f}s"); return r
def guard(t): assert t.startswith("VN测试"), "拒绝：不是测试录音"

before = state(); print("开始状态:", [x[1] for x in before if x[1].startswith("VN测试")])
print("== dry-run")
for t in ("VN测试B", "VN测试A"):
    guard(t); r = timed(f"dry-run {t}", lambda: mc.Memos(cfg).delete(rid(t), dry_run=True)); print("   ", r["evidence"])
assert state() == before
print("== 改名再改回")
timed("VN测试B → VN测试B2", lambda: mc.Memos(cfg).rename(rid("VN测试B"), "VN测试B2"))
timed("VN测试B2 → VN测试B", lambda: mc.Memos(cfg).rename(rid("VN测试B2"), "VN测试B"))
assert state() == before
print("== 删除再撤销（VN测试A，4 秒那条）")
r = timed("删除", lambda: mc.Memos(cfg).delete(rid("VN测试A")))
print("   ", r["steps"][-1]); print("    还在列表里吗:", any(i["title"] == "VN测试A" for i in items()))
m = mc.Memos(cfg); m._menu("undo", True); time.sleep(1.5)
assert state() == before; print("    撤销后和原样一致 ✔")
print("== 选歪：选中后多按一次 ↓，核对必须发现")
row = mc.Memos(cfg).lookup(rid("VN测试B")); m = mc.Memos(cfg); m.select(row); m._key("down")
try: m.verify_selected(row); print("   ✘ 没有发现")
except mc.MemosError as e: print("    发现并中止：", e)
assert state() == before; print("全部完成，数据库回到原样 ✔")
