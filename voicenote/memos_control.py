"""在 VoiceNote 里删除、重命名「语音备忘录」里的录音。规格：docs/voice-memos-delete-rename-spec.md

做法（只在 macOS 上有效）：
- 所有写操作都通过「语音备忘录」自己的菜单完成（文件 → 重新命名…、编辑 → 删除、编辑 → 撤销），
  绝不直接改 CloudRecordings.db，也不动 .m4a 文件（约束 I1、I2）。
- 动手前，用方向键把列表选中到目标行，再从界面读出被选中那一行的「标题 / 时长」，和数据库里目标那一行比对（I3）。
  对不上就不执行。
- 动手后，复制数据库只读地检查：目标行变了、别的行都没变（I4）。不对就「编辑 → 撤销」，再检查。
- 同一时间只处理一条（全局锁，I9）。按键只有 ↑ ↓ 回车 Esc 四个（I6），每次按键前先确认「语音备忘录」在最前面。
- 新名称通过 osascript 的参数传入，不拼进脚本（不会被引号 / 换行弄坏）。

osascript 和数据库目录都可以注入，所以测试里用假的（tests/test_app_memos.py）。
**没有在 Mac 上跑过的部分不要说成“已测试”**：真实行为见 docs/voice-memos-findings.md。
"""
import glob
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from . import library

SEP = "\x1f"   # AppleScript 返回值里的分隔符（ASCII 单元分隔符），录音名里不会有
KEYS = {"down": 125, "up": 126, "return": 36, "esc": 53}   # 按键白名单（约束 I6）
DEFAULT_MENU = {"file": "文件", "edit": "编辑", "rename": "重新命名", "delete": "删除", "undo": "撤销"}
POLL_SECONDS, POLL_STEP = 10.0, 0.25
MAX_TITLE = 200
SELECT_TRIES = 3

# ---------------------------------------------------------------- AppleScript（常量；变量名一律 x 开头，避开保留字）
# 每个会读界面 / 按键 / 点菜单的脚本，动手前都先把「语音备忘录」调到最前面（别的程序，比如 Excel，会自己抢回前台），
# 调了之后仍不在最前面才中止。
_ACTIVATE = r'''
tell application id "com.apple.VoiceMemos" to activate
delay 0.5
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	return "OK" & (character id 31) & ((frontmost of xProc) as text)
end tell
'''

_ACCESS = r'''
tell application "System Events"
	return "OK" & (character id 31) & ((count of (every process whose bundle identifier is "com.apple.VoiceMemos")) as text)
end tell
'''

# 当前焦点元素：被选中的录音行是一个 AXButton，desc =「标题, 时间, …」，value = 时长
_FOCUS = r'''
on xFrontName()
	tell application "System Events"
		try
			return name of first process whose frontmost is true
		end try
	end tell
	return "未知"
end xFrontName
on xEnsureFront()
	tell application "System Events"
		set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
		if (count of xProcs) > 0 then
			if frontmost of (item 1 of xProcs) then return true
		end if
	end tell
	repeat 6 times
		tell application id "com.apple.VoiceMemos" to activate
		delay 0.15
		tell application "System Events"
			set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
			if (count of xProcs) > 0 then
				if frontmost of (item 1 of xProcs) then return true
			end if
		end tell
	end repeat
	return false
end xEnsureFront

my xEnsureFront()
tell application "System Events"
	set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
	if (count of xProcs) is 0 then return "ABORT" & (character id 31) & "语音备忘录没有运行"
	set xProc to item 1 of xProcs
	if frontmost of xProc is false then return "ABORT" & (character id 31) & "语音备忘录不在最前面（现在在最前面的是「" & my xFrontName() & "」）"
	set xFocus to missing value
	try
		set xFocus to value of attribute "AXFocusedUIElement" of xProc
	end try
	if xFocus is missing value then return "OK" & (character id 31) & "" & (character id 31) & "" & (character id 31) & "" & (character id 31) & "false"
	set xRole to ""
	set xDesc to ""
	set xVal to ""
	set xSel to "false"
	try
		set xRole to (role of xFocus) as text
	end try
	try
		set xDesc to (description of xFocus) as text
	end try
	try
		set xVal to (value of xFocus) as text
	end try
	try
		set xSel to (value of attribute "AXSelected" of xFocus) as text
	end try
	return "OK" & (character id 31) & xRole & (character id 31) & xDesc & (character id 31) & xVal & (character id 31) & xSel
end tell
'''

# 连按白名单里的键。参数：一串键码（Python 里限定只有 ↑ ↓ 回车 Esc）。每个键之前都先确认语音备忘录在最前面，不在就中止
_KEY = r'''
on xFrontName()
	tell application "System Events"
		try
			return name of first process whose frontmost is true
		end try
	end tell
	return "未知"
end xFrontName
on xEnsureFront()
	tell application "System Events"
		set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
		if (count of xProcs) > 0 then
			if frontmost of (item 1 of xProcs) then return true
		end if
	end tell
	repeat 6 times
		tell application id "com.apple.VoiceMemos" to activate
		delay 0.15
		tell application "System Events"
			set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
			if (count of xProcs) > 0 then
				if frontmost of (item 1 of xProcs) then return true
			end if
		end tell
	end repeat
	return false
end xEnsureFront

on run xArgv
	set xDone to 0
	repeat with xRaw in xArgv
		set xCode to (xRaw as text) as integer
		if not (my xEnsureFront()) then return "ABORT" & (character id 31) & "语音备忘录不在最前面（现在在最前面的是「" & my xFrontName() & "」），已按 " & (xDone as text) & " 个键后中止"
		tell application "System Events"
			key code xCode
		end tell
		set xDone to xDone + 1
		delay 0.08
	end repeat
	delay 0.3
	return "OK"
end run
'''

# 菜单项。参数：菜单名、菜单项名（前缀匹配）、yes=点 / no=只看是否可用
_MENU = r'''
on xFrontName()
	tell application "System Events"
		try
			return name of first process whose frontmost is true
		end try
	end tell
	return "未知"
end xFrontName
on xEnsureFront()
	tell application "System Events"
		set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
		if (count of xProcs) > 0 then
			if frontmost of (item 1 of xProcs) then return true
		end if
	end tell
	repeat 6 times
		tell application id "com.apple.VoiceMemos" to activate
		delay 0.15
		tell application "System Events"
			set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
			if (count of xProcs) > 0 then
				if frontmost of (item 1 of xProcs) then return true
			end if
		end tell
	end repeat
	return false
end xEnsureFront

on run xArgv
	set xMenuName to item 1 of xArgv
	set xPrefix to item 2 of xArgv
	set xDo to item 3 of xArgv
	my xEnsureFront()
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		if frontmost of xProc is false then return "ABORT" & (character id 31) & "语音备忘录不在最前面（现在在最前面的是「" & my xFrontName() & "」），没有点菜单"
		set xAll to ""
		try
			set xItems to menu items of menu 1 of menu bar item xMenuName of menu bar 1 of xProc
		on error
			return "NOTFOUND" & (character id 31) & "没有名为「" & xMenuName & "」的菜单"
		end try
		repeat with xItem in xItems
			set xNm to ""
			try
				set xNm to (name of xItem) as text
			end try
			set xAll to xAll & xNm & "、"
			if xNm starts with xPrefix then
				set xEnabled to true
				try
					set xEnabled to enabled of xItem
				end try
				if xEnabled is false then return "DISABLED" & (character id 31) & xNm
				if xDo is "yes" then click xItem
				return "OK" & (character id 31) & xNm
			end if
		end repeat
		return "NOTFOUND" & (character id 31) & xAll
	end tell
end run
'''

# 在窗口里找「正获得焦点的输入框」（重命名时就是标题框）。参数：read / write、新名称（write 时用）
_FIELD = r'''
on xFrontName()
	tell application "System Events"
		try
			return name of first process whose frontmost is true
		end try
	end tell
	return "未知"
end xFrontName
on xEnsureFront()
	tell application "System Events"
		set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
		if (count of xProcs) > 0 then
			if frontmost of (item 1 of xProcs) then return true
		end if
	end tell
	repeat 6 times
		tell application id "com.apple.VoiceMemos" to activate
		delay 0.15
		tell application "System Events"
			set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
			if (count of xProcs) > 0 then
				if frontmost of (item 1 of xProcs) then return true
			end if
		end tell
	end repeat
	return false
end xEnsureFront

on xFind(xElem, xDepth, xMode, xNew)
	if xDepth > 24 then return ""
	tell application "System Events"
		set xRole to ""
		try
			set xRole to (role of xElem) as text
		end try
		if xRole is "AXTextField" then
			set xFocused to ""
			try
				set xFocused to (value of attribute "AXFocused" of xElem) as text
			end try
			if xFocused is "true" then
				set xOld to ""
				try
					set xOld to (value of xElem) as text
				end try
				if xMode is "write" then set value of xElem to xNew
				return "OK" & (character id 31) & xOld
			end if
		end if
		set xKids to {}
		try
			set xKids to UI elements of xElem
		end try
	end tell
	repeat with xKid in xKids
		set xHit to my xFind(contents of xKid, xDepth + 1, xMode, xNew)
		if xHit is not "" then return xHit
	end repeat
	return ""
end xFind

on run xArgv
	set xMode to item 1 of xArgv
	set xNew to ""
	if (count of xArgv) > 1 then set xNew to item 2 of xArgv
	my xEnsureFront()
	set xRoot to missing value
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		if frontmost of xProc is false then return "ABORT" & (character id 31) & "语音备忘录不在最前面（现在在最前面的是「" & my xFrontName() & "」）"
		if (count of windows of xProc) is 0 then return "ABORT" & (character id 31) & "语音备忘录没有打开的窗口"
		-- 重命名的输入框就在被选中的那一行里面（行 → 分组 → 输入框）：只搜这一小块，比搜整个窗口快得多
		try
			set xRoot to value of attribute "AXFocusedUIElement" of xProc
		end try
		set xWin to window 1 of xProc
	end tell
	if xRoot is not missing value then
		set xRes to my xFind(xRoot, 0, xMode, xNew)
		if xRes is not "" then return xRes
	end if
	set xRes to my xFind(xWin, 0, xMode, xNew)
	if xRes is "" then return "NOTFOUND" & (character id 31) & "没有找到获得焦点的输入框"
	return xRes
end run
'''

SCRIPTS = {"activate": _ACTIVATE, "access": _ACCESS, "focus": _FOCUS, "key": _KEY, "menu": _MENU, "field": _FIELD}


class MemosError(ValueError):
    """操作没有做（或做了又撤销了）。manual=True：建议改用“人工确认模式”"""

    def __init__(self, msg, manual=False):
        super().__init__(msg)
        self.manual = manual


class Busy(MemosError):
    pass


class NotInMemos(MemosError):
    """这条录音已经不在「语音备忘录」里了（文件没了、是上传的、或在「最近删除」里）。同步改名时直接跳过"""


_LOCK = threading.Lock()


# ---------------------------------------------------------------- 执行器（可注入）
def osascript_executor(name, *args, timeout=60):
    """真正跑 osascript。参数走 argv，不拼进脚本。返回 (状态, [字段…])"""
    p = subprocess.run(["osascript", "-e", SCRIPTS[name], *[str(a) for a in args]],
                       capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        err = p.stderr.strip()
        if "1002" in err or "assistive" in err.lower() or "辅助" in err:
            raise MemosError("没有「辅助功能」权限：系统设置 → 隐私与安全性 → 辅助功能，打开运行 VoiceNote 的程序（通常是“终端”）")
        raise MemosError(f"控制语音备忘录失败：{err[:300]}")
    parts = p.stdout.rstrip("\n").split(SEP)
    return parts[0], parts[1:]


# ---------------------------------------------------------------- 读数据库（只读副本）
ROW_COLUMNS = ("ZUNIQUEID", "ZPATH", "ZENCRYPTEDTITLE", "ZCUSTOMLABELFORSORTING", "ZDATE", "ZDURATION",
               "ZEVICTIONDATE", "ZFOLDER", "ZFLAGS")
# 复核时比较的列。Z_OPT 只是 Core Data 的版本计数，删除 / 改名时别的行也会跳，所以不比较
COMPARE = ("ZENCRYPTEDTITLE", "ZCUSTOMLABELFORSORTING", "ZEVICTIONDATE", "ZFOLDER", "ZFLAGS", "ZPATH", "ZDATE", "ZDURATION")


def read_rows(memo_dir) -> list:
    """复制 .db / -wal / -shm 到临时目录再读（约束 I1、§9.9）。返回按 ZDATE 从新到旧的行（含已删除的）"""
    memo_dir = str(memo_dir)
    if not os.path.exists(os.path.join(memo_dir, "CloudRecordings.db")):
        raise MemosError("找不到语音备忘录的数据库（需要给运行 VoiceNote 的程序“完全磁盘访问权限”）")
    try:
        with tempfile.TemporaryDirectory() as td:
            for f in glob.glob(os.path.join(memo_dir, "CloudRecordings.db*")):
                if f.endswith(("CloudRecordings.db", "-wal", "-shm")):
                    shutil.copy2(f, td)
            con = sqlite3.connect(f"file:{td}/CloudRecordings.db?mode=ro", uri=True)
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(ZCLOUDRECORDING)")}
                sel = [c for c in ROW_COLUMNS if c in cols]
                if "ZUNIQUEID" not in sel or "ZPATH" not in sel:
                    raise MemosError("语音备忘录的数据库结构和预期不一致（没有 ZUNIQUEID / ZPATH）")
                cur = con.execute(f"SELECT {', '.join(sel)} FROM ZCLOUDRECORDING ORDER BY ZDATE DESC")
                return [dict(zip(sel, r)) for r in cur]
            finally:
                con.close()
    except (sqlite3.Error, OSError) as e:
        raise MemosError(f"读语音备忘录数据库失败：{e}") from e


def _title(row):
    return str(row.get("ZENCRYPTEDTITLE") or row.get("ZCUSTOMLABELFORSORTING") or "").strip()


def _visible(rows):
    return [r for r in rows if r.get("ZEVICTIONDATE") is None]


def _same_except_target(before, after, uid):
    """除目标行外，所有行的比较列都没变，行也没多没少。返回变化的描述（空列表 = 没变）"""
    a = {r["ZUNIQUEID"]: r for r in before}
    b = {r["ZUNIQUEID"]: r for r in after}
    bad = []
    for u in sorted(set(a) | set(b)):
        if u == uid:
            continue
        if u not in a or u not in b:
            bad.append(f"行 {u[:8]} {'新增' if u not in a else '消失'}")
            continue
        diff = {c: (a[u].get(c), b[u].get(c)) for c in COMPARE if a[u].get(c) != b[u].get(c)}
        if diff:
            bad.append(f"行 {u[:8]}（{_title(a[u])}）变了：{diff}")
    return bad


# ---------------------------------------------------------------- 界面上读到的“选中行”
_DUR = re.compile(r"(\d+)\s*(小时|分钟|秒钟)")


def parse_duration(text):
    """“10分钟, 40秒钟” → 640。读不懂（别的语言）返回 None"""
    found = _DUR.findall(text or "")
    if not found:
        return None
    mult = {"小时": 3600, "分钟": 60, "秒钟": 1}
    return sum(int(n) * mult[u] for n, u in found)


def _parse_focus(res):
    status, f = res
    if status != "OK":
        raise MemosError(f[0] if f else "读界面失败", manual=True)
    role, desc, val, sel = (f + ["", "", "", ""])[:4]
    return {"role": role, "desc": desc, "value": val, "selected": sel == "true"}


def _matches(focus, row):
    """界面上选中的这一行，是不是数据库里的 row？返回 (是否一致, 说明)"""
    if focus["role"] != "AXButton" or not focus["selected"]:
        return False, "焦点不在录音列表的某一行上"
    title = _title(row)
    if not focus["desc"].startswith(title + ", ") and focus["desc"] != title:
        return False, f"界面选中的是「{focus['desc'].split(', ')[0]}」，不是「{title}」"
    ui_dur = parse_duration(focus["value"])
    if ui_dur is None:
        return False, "读不懂界面上的时长（可能不是简体中文系统），无法确认"
    if abs(ui_dur - float(row.get("ZDURATION") or 0)) > 1.5:
        return False, f"名称一致，但时长对不上（界面 {ui_dur} 秒，数据库 {row.get('ZDURATION')} 秒）"
    return True, f"界面选中的行：{focus['desc']}，时长 {focus['value']}"


def _ambiguous(rows, row):
    """界面上读得到的信息（名称 + 时长）和目标完全一样的别的行（不含已删除的）"""
    t, d = _title(row), round(float(row.get("ZDURATION") or 0))
    return [r for r in _visible(rows) if r["ZUNIQUEID"] != row["ZUNIQUEID"] and _title(r) == t
            and round(float(r.get("ZDURATION") or 0)) == d]


# ---------------------------------------------------------------- 主体
class Memos:
    def __init__(self, cfg, executor=None, sleep=time.sleep, memo_dir=None, system=None):
        self.cfg = cfg
        self.run = executor or osascript_executor
        self.sleep = sleep
        self._memo_dir = memo_dir
        self.system = system or platform.system()
        self.menu_names = {**DEFAULT_MENU, **(cfg.get("memos_menu_names") or {})}
        self.steps = []   # 每一步做了什么，写日志用

    # -------- 基础
    def memo_dir(self):
        if self._memo_dir:
            return self._memo_dir
        return library.find_memo_dir(self.cfg)

    def _note(self, msg):
        self.steps.append(msg)

    def _key(self, *names):
        """连按几个键（一次 osascript 调用）。只有白名单里的键"""
        codes = [KEYS[n] for n in names]
        if not codes:
            return
        status, f = self.run("key", *codes)
        if status != "OK":
            raise MemosError(f[0] if f else "按键失败", manual=True)

    def _focus(self):
        return _parse_focus(self.run("focus"))

    def _menu(self, which, do):
        status, f = self.run("menu", self.menu_names["edit" if which in ("delete", "undo") else "file"],
                             self.menu_names[which], "yes" if do else "no")
        if status == "NOTFOUND":
            raise MemosError(f"在菜单里找不到「{self.menu_names[which]}」。实际读到的菜单项：{f[0] if f else '（无）'}。"
                             "可以在配置里用 memos_menu_names 改名称。")
        if status == "DISABLED":
            raise MemosError(f"菜单项「{f[0]}」现在是灰色的（没有选中录音？）", manual=True)
        if status != "OK":
            raise MemosError(f[0] if f else "点菜单失败", manual=True)

    # -------- 能力
    def capabilities(self):
        enabled = bool(self.cfg.get("memos_control_enabled"))
        out = {"supported": False, "enabled": enabled, "reason": "", "accessibility": False, "db_readable": False,
               "mode": "auto", "sync_title": bool(self.cfg.get("memos_sync_title", True))}
        if self.system != "Darwin":
            out["reason"] = "不是 macOS，没有「语音备忘录」"
            return out
        try:
            read_rows(self.memo_dir())
            out["db_readable"] = True
        except (MemosError, library.LibraryError) as e:
            out["reason"] = str(e)
            return out
        if not enabled:
            out["reason"] = "功能默认关闭：确认过测试后，在设置里打开 memos_control_enabled"
            return out
        try:
            status, f = self.run("access")
            out["accessibility"] = status == "OK" and f and f[0] != "0"
            if not out["accessibility"]:
                out["reason"] = "「语音备忘录」没有运行"
        except MemosError as e:
            out["reason"] = str(e)
            return out
        out["supported"] = out["accessibility"]
        return out

    # -------- 找目标
    def lookup(self, rec_id):
        """用 VoiceNote 的录音编号找到数据库里那一行。找不到 / 不在语音备忘录里 / 已删除 / 有多行都报错"""
        scan = library.scan(self.cfg)
        item = next((i for i in scan["items"] if i["id"] == rec_id), None)
        if not item:
            raise NotInMemos("找不到这条录音（列表可能过期了，请先刷新）")
        if item["origin"] != "icloud":
            raise NotInMemos("这条录音是在 VoiceNote 里上传的，不在「语音备忘录」里")
        rows = read_rows(self.memo_dir())
        hits = [r for r in rows if os.path.basename(str(r.get("ZPATH") or "")) == item["name"]]
        if len(hits) != 1:
            raise MemosError(f"在语音备忘录的数据库里找到 {len(hits)} 行对应「{item['name']}」，不能确定是哪一条，不操作")
        row = hits[0]
        if row.get("ZEVICTIONDATE") is not None:
            raise NotInMemos("这条录音已经在「最近删除」里了")
        vis = _visible(rows)
        row = dict(row, position=[r["ZUNIQUEID"] for r in vis].index(row["ZUNIQUEID"]), total=len(vis),
                   recorded=item["recorded"], title=_title(row))
        return row

    # -------- 选中并核对
    def select(self, row):
        """方向键把列表选中到 row，并用界面读到的内容核对（I3）。返回证据文字"""
        rows = read_rows(self.memo_dir())
        dup = _ambiguous(rows, row)
        if dup:
            raise MemosError(f"还有 {len(dup)} 条名称和时长都一样的录音，界面上分不出来。请先在语音备忘录里把其中一条改个名字", manual=True)
        start = self._focus()
        if start["role"] != "AXButton" or not start["selected"]:
            raise MemosError("录音列表现在没有选中任何一行（或没有键盘焦点）。请在语音备忘录里点一下任意一条录音再试", manual=True)
        why = ""
        for attempt in range(1, SELECT_TRIES + 1):   # 还没有写任何东西，重试是安全的
            cur = self._current_position(start if attempt == 1 else self._focus(), rows)
            if cur is None or attempt > 1:   # 认不出现在在哪一行（或上一次没选对）：回到最上面（到顶后再按 ↑ 不会跑到别处）再往下数
                self._key(*(["up"] * (row["total"] + 2) + ["down"] * row["position"]))
            else:
                delta = row["position"] - cur
                self._key(*(["down"] * delta if delta > 0 else ["up"] * -delta))
            ok, why = _matches(self._focus(), row)
            if ok:
                self._note(f"选中：{why}" + (f"（第 {attempt} 次）" if attempt > 1 else ""))
                return why
            self._note(f"第 {attempt} 次选中不对：{why}")
        raise MemosError("选中的不是目标录音：" + why, manual=True)

    @staticmethod
    def _current_position(focus, rows):
        """界面上现在选中的行，是数据库里（没删除的）第几行？名称 + 时长能唯一对上才返回，否则 None"""
        if focus["role"] != "AXButton" or not focus["selected"]:
            return None
        vis = _visible(rows)
        hits = [i for i, r in enumerate(vis) if _matches(focus, r)[0]]
        return hits[0] if len(hits) == 1 else None

    def verify_selected(self, row):
        ok, why = _matches(self._focus(), row)
        if not ok:
            raise MemosError("选中的不是目标录音：" + why, manual=True)
        return why

    # -------- 复核与撤销
    def _wait_for(self, check):
        """每 0.5 秒读一次数据库，最多 10 秒，直到 check(rows) 为真。返回最后读到的行，没等到返回 (None, 最后的行)"""
        waited, rows = 0.0, None
        while True:
            rows = read_rows(self.memo_dir())
            if check(rows):
                return True, rows
            if waited >= POLL_SECONDS:
                return False, rows
            self.sleep(POLL_STEP)
            waited += POLL_STEP

    def undo(self, before, uid):
        """编辑 → 撤销，再核对是不是回到了操作前。返回是否恢复"""
        try:
            self._menu("undo", True)
        except MemosError as e:
            self._note(f"撤销失败：{e}")
            return False
        ok, rows = self._wait_for(lambda rs: not _diff_all(before, rs))
        self._note("撤销后数据库回到操作前" if ok else "撤销后数据库还和操作前不一样")
        return ok

    def _finish(self, before, uid, expect_target, what):
        """等目标行变成预期；再确认别的行都没变。不对就撤销。返回操作后的行"""
        ok, after = self._wait_for(lambda rs: expect_target(_find(rs, uid)))
        if not ok:
            others = _same_except_target(before, after, uid)
            if others:   # 目标没变，别的行却变了：撤销
                restored = self.undo(before, uid)
                raise MemosError(f"{what}没有按预期完成，而且别的录音也变了（{'; '.join(others)}）。"
                                 + ("已撤销，数据库回到了操作前。" if restored else "撤销没成功！请到语音备忘录的「最近删除」里检查。"))
            raise MemosError(f"没有确认{what}成功（等了 {int(POLL_SECONDS)} 秒数据库没有变化）。没有重复操作，请在语音备忘录里看一下。")
        others = _same_except_target(before, after, uid)
        if others:
            restored = self.undo(before, uid)
            raise MemosError(f"{what}之后发现别的录音也变了（{'; '.join(others)}）。"
                             + ("已撤销，数据库回到了操作前。" if restored else "撤销没成功！请到语音备忘录的「最近删除」里检查。"))
        return after

    # -------- 删除 / 重命名（外面包一层锁和日志用的步骤记录）
    def delete(self, rec_id, dry_run=False, manual=False, expect_title=None, expect_recorded=None):
        return self._locked(self._delete, rec_id, dry_run, manual, expect_title, expect_recorded)

    def rename(self, rec_id, new_title, dry_run=False, manual=False, expect_title=None, expect_recorded=None):
        new_title = clean_title(new_title)
        return self._locked(self._rename, rec_id, dry_run, manual, expect_title, expect_recorded, new_title)

    def _locked(self, fn, rec_id, dry_run, manual, expect_title, expect_recorded, *extra):
        if not self.capabilities_ok():
            raise MemosError(self.capabilities()["reason"] or "这个功能现在不可用")
        if not _LOCK.acquire(blocking=False):
            raise Busy("正在处理另一条录音，请等它做完")
        try:
            row = self.lookup(rec_id)
            if expect_title is not None and expect_title != row["title"]:
                raise MemosError(f"录音名称已经变了（现在是「{row['title']}」，你看到的是「{expect_title}」），请刷新列表后再试")
            if expect_recorded is not None and expect_recorded != row["recorded"]:
                raise MemosError("录音时间对不上，请刷新列表后再试")
            self._note(f"目标：「{row['title']}」{row['recorded']}，数据库编号 {row['ZUNIQUEID'][:8]}，第 {row['position'] + 1}/{row['total']} 条")
            if manual:
                evidence = self.verify_selected(row)
                if _ambiguous(read_rows(self.memo_dir()), row):
                    raise MemosError("还有名称和时长都一样的录音，界面上分不出来。请先改个名字", manual=True)
                self._note(f"人工选中，核对通过：{evidence}")
            else:
                evidence = self.select(row)
            if dry_run:
                return {"dry_run": True, "title": row["title"], "recorded": row["recorded"], "evidence": evidence,
                        "steps": self.steps}
            return fn(row, *extra)
        finally:
            _LOCK.release()

    def capabilities_ok(self):
        if self.system != "Darwin":
            return False
        return bool(self.cfg.get("memos_control_enabled"))

    def _delete(self, row, *_):
        before = read_rows(self.memo_dir())
        uid = row["ZUNIQUEID"]
        self.verify_selected(row)   # 再读一次：选中项没变
        self._menu("delete", True)
        self._note("已点 编辑 → 删除")
        after = self._finish(before, uid, lambda r: r is not None and r.get("ZEVICTIONDATE") is not None
                             and _title(r) == row["title"], "删除")
        self._note("数据库复核通过：目标行已标记为删除，别的行没变")
        return {"ok": True, "title": row["title"], "steps": self.steps}

    def _rename(self, row, new_title):
        before = read_rows(self.memo_dir())
        uid = row["ZUNIQUEID"]
        if new_title == row["title"]:
            raise MemosError("新名称和现在的一样")
        self.verify_selected(row)
        self._menu("rename", True)
        field = None
        for _ in range(12):   # 编辑框出现要一会儿
            self.sleep(0.25)
            status, f = self.run("field", "read")
            if status == "OK":
                field = f[0] if f else ""
                break
        if field is None:
            self._cancel_edit()
            raise MemosError("点了「重新命名…」，但没有找到标题输入框，已取消，没有改名")
        if field != row["title"]:
            self._cancel_edit()
            raise MemosError(f"输入框里的标题是「{field}」，不是目标「{row['title']}」，已取消，没有改名")
        self._note("重命名输入框里的标题和数据库一致")
        status, f = self.run("field", "write", new_title)
        if status != "OK":
            self._cancel_edit()
            raise MemosError("写入新名称失败，已取消，没有改名")
        self._key("return")
        self._note(f"已写入新名称并回车：「{new_title}」")
        self._finish(before, uid, lambda r: r is not None and _title(r) == new_title and r.get("ZEVICTIONDATE") is None, "改名")
        self._note("数据库复核通过：只有目标行的名称变了")
        return {"ok": True, "title": new_title, "old_title": row["title"], "steps": self.steps}

    def _cancel_edit(self):
        try:
            self._key("esc")
        except MemosError:
            pass


def _find(rows, uid):
    return next((r for r in rows or [] if r["ZUNIQUEID"] == uid), None)


def _diff_all(a, b):
    """所有行（含目标）的比较列是否完全一致，返回差异列表"""
    return _same_except_target(a, b, None)


def clean_title(title):
    if not isinstance(title, str):
        raise MemosError("名称必须是文字")
    t = re.sub(r"\s+", " ", title).strip()
    if not t:
        raise MemosError("名称不能为空")
    if len(t) > MAX_TITLE:
        raise MemosError(f"名称太长（最多 {MAX_TITLE} 个字）")
    if any(ord(c) < 32 for c in t):
        raise MemosError("名称里不能有控制字符")
    return t
