#!/usr/bin/env python3
"""探测（第 5 版：新增 --interactive 交互模式，用方向键选中录音，看菜单能否变可用、能否读出选中录音的标题。不删除、不改名）：看清你 Mac 上「语音备忘录」的界面结构和数据库字段，用来实现“在 VoiceNote 里删除 / 改名 iCloud 录音”。

它**不修改任何东西**：
- 数据库：先复制到临时文件夹再读，原库不碰；
- 界面：只读取窗口里各元素的类型和名字，不点击、不输入。

用法（在 VoiceNote 程序目录里）：
    python3 tools/probe_voice_memos.py > probe.txt
然后把 probe.txt 发给开发者。

录音标题默认打码（只留前两个字和长度）。想显示完整标题：加 --show-titles。
读取界面需要给“终端”开「辅助功能」权限（系统设置 → 隐私与安全性 → 辅助功能）；没开的话这一部分会跳过并提示，
数据库部分照样输出。只用标准库，不需要装 VoiceNote 的依赖。
"""
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

DIRS = [
    "~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings",
    "~/Library/Application Support/com.apple.voicememos/Recordings",
]
APP_PATHS = ["/System/Applications/VoiceMemos.app", "/Applications/VoiceMemos.app"]
PROBE_VERSION = 5
SHOW = "--show-titles" in sys.argv
INTERACTIVE = "--interactive" in sys.argv
TITLES = set()   # 数据库里读到的录音标题、文件名：界面结构里出现时打码


def mask(s):
    if s is None:
        return None
    s = str(s)
    return s if SHOW or len(s) <= 2 else f"{s[:2]}…（{len(s)} 字）"


def section(title):
    print(f"\n===== {title} =====")


def run(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"找不到命令：{cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", "超时"


def system_info():
    section("系统")
    print("Python:", sys.version.split()[0])
    print("macOS:", platform.mac_ver()[0] or "（不是 macOS）")
    for p in APP_PATHS:
        info = Path(p) / "Contents" / "Info.plist"
        if info.exists():
            code, out, _ = run(["defaults", "read", str(info), "CFBundleShortVersionString"])
            code2, out2, _ = run(["defaults", "read", str(info), "CFBundleIdentifier"])
            print(f"语音备忘录：{p}  版本 {out if code == 0 else '?'}  标识 {out2 if code2 == 0 else '?'}")


def database_titles_only():
    """交互模式只需要录音标题（用来打码）和条数，不再整表输出"""
    d = next((Path(x).expanduser() for x in DIRS if Path(x).expanduser().exists()), None)
    if not d or not (d / "CloudRecordings.db").exists():
        print("没有找到语音备忘录数据库")
        return
    with tempfile.TemporaryDirectory() as td:
        for suffix in ("", "-wal", "-shm"):
            f = d / ("CloudRecordings.db" + suffix)
            if f.exists():
                shutil.copy2(f, Path(td) / f.name)
        con = sqlite3.connect(str(Path(td) / "CloudRecordings.db"))
        try:
            cols = [r[1] for r in con.execute('PRAGMA table_info("ZCLOUDRECORDING")')]
            have = [c for c in ("ZENCRYPTEDTITLE", "ZCUSTOMLABELFORSORTING", "ZCUSTOMLABEL") if c in cols]
            n = 0
            order = "ZDATE DESC" if "ZDATE" in cols else "Z_PK DESC"
            print("录音（按日期从新到旧，名称打码）：")
            for row in con.execute(f'SELECT {", ".join(have)}, ZDATE, ZDURATION FROM "ZCLOUDRECORDING" ORDER BY {order}'):
                n += 1
                for v in row[:len(have)]:
                    if isinstance(v, str) and len(v) > 2:
                        TITLES.add(v)
                title = next((v for v in row[:len(have)] if v), "")
                print(f"  {n}. {mask(title)}  时长 {round(row[-1] or 0)} 秒")
        finally:
            con.close()


def database():
    section("数据库（只读副本）")
    d = next((Path(x).expanduser() for x in DIRS if Path(x).expanduser().exists()), None)
    if not d:
        print("没有找到语音备忘录文件夹")
        return
    print("文件夹：", d)
    try:
        names = sorted(os.listdir(d))
    except PermissionError:
        print("没有权限读取（需要给终端开「完全磁盘访问权限」）")
        return
    print("文件数：", len(names), " 音频：", sum(n.lower().endswith((".m4a", ".qta", ".caf")) for n in names))
    TITLES.update(n for n in names if len(n) > 2)
    TITLES.update(Path(n).stem for n in names if len(Path(n).stem) > 2)
    print("示例文件名（打码）：", [mask(n) for n in names[:5]])
    src = d / "CloudRecordings.db"
    if not src.exists():
        print("没有 CloudRecordings.db")
        return
    with tempfile.TemporaryDirectory() as td:
        for suffix in ("", "-wal", "-shm"):
            f = d / ("CloudRecordings.db" + suffix)
            if f.exists():
                shutil.copy2(f, Path(td) / f.name)
        con = sqlite3.connect(str(Path(td) / "CloudRecordings.db"))
        try:
            tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            print("表：", tables)
            for t in tables:
                cols = [(r[1], r[2]) for r in con.execute(f'PRAGMA table_info("{t}")')]
                n = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                print(f"\n[{t}] {n} 行")
                print("  字段：", ", ".join(f"{c}:{ty}" for c, ty in cols))
            if "ZCLOUDRECORDING" in tables:
                cols = [r[1] for r in con.execute('PRAGMA table_info("ZCLOUDRECORDING")')]
                for c in ("ZCUSTOMLABEL", "ZENCRYPTEDTITLE"):
                    if c in cols:
                        TITLES.update(str(v) for (v,) in con.execute(f'SELECT "{c}" FROM "ZCLOUDRECORDING"') if v and len(str(v)) > 2)
                text_cols = [c for c in cols if c in ("ZPATH", "ZCUSTOMLABEL", "ZENCRYPTEDTITLE", "ZUNIQUEID")]
                print("\n最近 5 条录音（文字打码，其余照实）：")
                order = "ZDATE DESC" if "ZDATE" in cols else "Z_PK DESC"
                for row in con.execute(f'SELECT * FROM "ZCLOUDRECORDING" ORDER BY {order} LIMIT 5'):
                    rec = {}
                    for c, v in zip(cols, row):
                        if isinstance(v, bytes):
                            v = f"<{len(v)} 字节>"
                        elif c in text_cols or isinstance(v, str):
                            v = mask(v)
                        rec[c] = v
                    print("  ", json.dumps(rec, ensure_ascii=False))
                print("\n每条录音的名称字段（App 里显示的应该是其中一个）：")
                have = [c for c in ("ZCUSTOMLABEL", "ZCUSTOMLABELFORSORTING", "ZENCRYPTEDTITLE") if c in cols]
                for row in con.execute(f'SELECT {", ".join(have)} FROM "ZCLOUDRECORDING" ORDER BY {order}'):
                    vals = dict(zip(have, row))
                    same = len({str(v) for v in vals.values()}) == 1
                    print("  ", {k: mask(v) for k, v in vals.items()}, "（三个字段相同）" if same else "")
                for c in cols:   # 看哪些字段像“已删除 / 文件夹”标记
                    if any(k in c for k in ("EVICT", "DELET", "FOLDER", "TRASH", "FLAGS")):
                        vals = con.execute(f'SELECT "{c}", COUNT(*) FROM "ZCLOUDRECORDING" GROUP BY 1 ORDER BY 2 DESC LIMIT 6').fetchall()
                        print(f"  {c} 的取值分布：", [(str(v)[:30], n) for v, n in vals])
            if "ZFOLDER" in tables:
                cols = [r[1] for r in con.execute('PRAGMA table_info("ZFOLDER")')]
                print("\n文件夹：")
                for row in con.execute('SELECT * FROM "ZFOLDER" LIMIT 20'):
                    print("  ", json.dumps({c: (mask(v) if isinstance(v, str) else (f"<{len(v)} 字节>" if isinstance(v, bytes) else v))
                                            for c, v in zip(cols, row)}, ensure_ascii=False))
        finally:
            con.close()


# 注意：AppleScript 的保留字很多（plain、text、window、name……），变量名撞上了会在“编译”时整段报错，一条都不会运行。
# 所以这里所有变量和处理函数都用 x 开头；tests/test_app_probe.py 会检查这一点。
# 菜单和窗口结构分成两段，各自运行：一段出错，另一段的结果仍然会输出。

MENU_SCRIPT = r'''
-- 只读：列出「文件」「编辑」菜单，标出灰色（不可用）的项。不点击。
with timeout of 60 seconds
	tell application id "com.apple.VoiceMemos" to activate
	delay 1
	set xOut to ""
	tell application "System Events"
		set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
		if (count of xProcs) is 0 then return "找不到语音备忘录的进程"
		set xProc to item 1 of xProcs
		set xOut to "进程：" & ((name of xProc) as text) & linefeed & "窗口数：" & ((count of windows of xProc) as text) & linefeed
		repeat with xMenu in (menu bar items of menu bar 1 of xProc)
			set xMenuName to ""
			try
				set xMenuName to (name of xMenu) as text
			end try
			if xMenuName is "文件" or xMenuName is "编辑" or xMenuName is "File" or xMenuName is "Edit" then
				set xOut to xOut & "[" & xMenuName & "]" & linefeed
				try
					repeat with xItem in (menu items of menu 1 of xMenu)
						try
							set xItemName to name of xItem
							set xEnabled to true
							try
								set xEnabled to enabled of xItem
							end try
							if xItemName is not missing value then
								set xNote to ""
								if xEnabled is false then set xNote to "   （灰色，不可用）"
								set xOut to xOut & "  " & (xItemName as text) & xNote & linefeed
							end if
						end try
					end repeat
				end try
			end if
		end repeat
	end tell
	return xOut
end timeout
'''

TREE_SCRIPT = r'''
-- 只读：列出窗口里的元素（名字、说明、是否选中），不点击、不输入。
on xReadInfo(xElem)
	set xRole to "?"
	set xName to ""
	set xDesc to ""
	set xValue to ""
	set xSel to ""
	set xId to ""
	set xActs to ""
	tell application "System Events"
		try
			set xRole to (role of xElem) as text
		end try
		try
			set xName to (name of xElem) as text
		end try
		try
			set xDesc to (description of xElem) as text
		end try
		try
			set xValue to (value of xElem) as text
		end try
		try
			set xSel to (value of attribute "AXSelected" of xElem) as text
		end try
		try
			set xId to (value of attribute "AXIdentifier" of xElem) as text
		end try
		try
			set xActNames to name of every action of xElem
			set AppleScript's text item delimiters to ","
			set xActs to xActNames as text
			set AppleScript's text item delimiters to ""
		end try
	end tell
	return {xRole, xName, xDesc, xValue, xSel, xId, xActs}
end xReadInfo

on xWalk(xElem, xDepth, xMax)
	set xInfo to my xReadInfo(xElem)
	set xRole to item 1 of xInfo
	set xName to item 2 of xInfo
	set xDesc to item 3 of xInfo
	set xValue to item 4 of xInfo
	set xSel to item 5 of xInfo
	set xId to item 6 of xInfo
	set xActs to item 7 of xInfo
	set xOut to ""
	-- 没有名字、没有说明的普通分组不打印（只占地方），但仍然往里读
	set xIsBlank to false
	if xRole is "AXGroup" and xName is "missing value" and xSel is "" and xId is "" then
		if xDesc is "组" or xDesc is "missing value" or xDesc is "" then set xIsBlank to true
	end if
	if xIsBlank is false then
		set xIndent to ""
		repeat xDepth times
			set xIndent to xIndent & " "
		end repeat
		set xOut to xIndent & (xDepth as text) & " " & xRole & " | name=" & xName & " | desc=" & xDesc & " | value=" & xValue & " | selected=" & xSel & " | id=" & xId & " | actions=" & xActs & linefeed
	end if
	if xDepth < xMax then
		set xKids to {}
		tell application "System Events"
			try
				set xKids to UI elements of xElem
			end try
		end tell
		set xCount to 0
		repeat with xKid in xKids
			set xCount to xCount + 1
			if xCount > 80 then
				set xOut to xOut & "  ...（这一层只列前 80 个）" & linefeed
				exit repeat
			end if
			set xOut to xOut & my xWalk(contents of xKid, xDepth + 1, xMax)
		end repeat
	end if
	return xOut
end xWalk

with timeout of 170 seconds
	tell application id "com.apple.VoiceMemos" to activate
	delay 1
	set xWin to missing value
	tell application "System Events"
		set xProcs to (every process whose bundle identifier is "com.apple.VoiceMemos")
		if (count of xProcs) is 0 then return "找不到语音备忘录的进程"
		set xProc to item 1 of xProcs
		if (count of windows of xProc) > 0 then set xWin to window 1 of xProc
	end tell
	if xWin is missing value then return "没有打开的窗口"
	return my xWalk(xWin, 0, 22)
end timeout
'''


# ---------------------------------------------------------------- 交互探测（--interactive）
# 只做三种事：① 方向键 上 / 下 选中录音；② 读菜单是否可用、焦点在哪个元素；③ 点一次「文件 → 重新命名…」读出标题，
# 然后按 Esc 取消。**绝不会点「删除」，也不会真的改名**（tests/test_app_probe.py 会检查）。
# 每次按键前都先确认「语音备忘录」在最前面，不在就中止，免得按键打到别的程序里。

HELPERS = r"""
on xReadInfo(xElem)
	set xRole to "?"
	set xName to ""
	set xDesc to ""
	set xValue to ""
	set xSel to ""
	set xId to ""
	tell application "System Events"
		try
			set xRole to (role of xElem) as text
		end try
		try
			set xName to (name of xElem) as text
		end try
		try
			set xDesc to (description of xElem) as text
		end try
		try
			set xValue to (value of xElem) as text
		end try
		try
			set xSel to (value of attribute "AXSelected" of xElem) as text
		end try
		try
			set xId to (value of attribute "AXIdentifier" of xElem) as text
		end try
	end tell
	return {xRole, xName, xDesc, xValue, xSel, xId}
end xReadInfo

on xDescribe(xElem)
	set xInfo to my xReadInfo(xElem)
	return "role=" & (item 1 of xInfo) & " | name=" & (item 2 of xInfo) & " | desc=" & (item 3 of xInfo) & " | value=" & (item 4 of xInfo) & " | selected=" & (item 5 of xInfo) & " | id=" & (item 6 of xInfo)
end xDescribe

on xAttrNames(xElem)
	set xText to ""
	tell application "System Events"
		try
			set xNames to name of every attribute of xElem
			set AppleScript's text item delimiters to ","
			set xText to xNames as text
			set AppleScript's text item delimiters to ""
		on error xErr
			set xText to "读不到：" & xErr
		end try
	end tell
	return xText
end xAttrNames

on xFindList(xElem, xDepth, xMax)
	tell application "System Events"
		try
			set xId to (value of attribute "AXIdentifier" of xElem) as text
			if xId is "RecordingsList" then return xElem
		end try
	end tell
	if xDepth < xMax then
		set xKids to {}
		tell application "System Events"
			try
				set xKids to UI elements of xElem
			end try
		end tell
		repeat with xKid in xKids
			set xHit to my xFindList(contents of xKid, xDepth + 1, xMax)
			if xHit is not missing value then return xHit
		end repeat
	end if
	return missing value
end xFindList
"""

MENU_STATE_SCRIPT = r"""
-- 只读：「重新命名…」「删除」等菜单项现在是否可用
tell application id "com.apple.VoiceMemos" to activate
delay 0.4
set xOut to ""
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	repeat with xMenu in (menu bar items of menu bar 1 of xProc)
		set xMenuName to ""
		try
			set xMenuName to (name of xMenu) as text
		end try
		if xMenuName is "文件" or xMenuName is "编辑" then
			repeat with xItem in (menu items of menu 1 of xMenu)
				try
					set xItemName to name of xItem
					if xItemName is "重新命名…" or xItemName is "删除" or xItemName is "编辑录音" or xItemName is "复制" then
						set xEnabled to true
						try
							set xEnabled to enabled of xItem
						end try
						set xOut to xOut & xItemName & "=" & (xEnabled as text) & "   "
					end if
				end try
			end repeat
		end if
	end repeat
end tell
return xOut
"""

FOCUS_SCRIPT = HELPERS + r"""
-- 只读：现在焦点在哪个元素上（选中一条录音后，焦点元素可能就是那一行或标题输入框）
tell application id "com.apple.VoiceMemos" to activate
delay 0.4
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	set xFront to frontmost of xProc
	set xFocus to missing value
	try
		set xFocus to value of attribute "AXFocusedUIElement" of xProc
	end try
end tell
set xOut to "最前面=" & (xFront as text) & linefeed
if xFocus is missing value then
	set xOut to xOut & "焦点元素：读不到" & linefeed
else
	set xOut to xOut & "焦点元素：" & my xDescribe(xFocus) & linefeed & "焦点元素的属性：" & my xAttrNames(xFocus) & linefeed
end if
return xOut
"""

LIST_SCRIPT = HELPERS + r"""
-- 只读：找到录音列表（id=RecordingsList），列出它的属性、选中的子元素、前 14 个子元素的属性名
tell application id "com.apple.VoiceMemos" to activate
delay 0.4
set xWin to missing value
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	if (count of windows of xProc) > 0 then set xWin to window 1 of xProc
end tell
if xWin is missing value then return "没有打开的窗口"
set xList to my xFindList(xWin, 0, 22)
if xList is missing value then return "没找到 RecordingsList"
set xOut to "RecordingsList 的属性：" & my xAttrNames(xList) & linefeed
tell application "System Events"
	repeat with xAttrName in {"AXSelectedChildren", "AXSelectedRows", "AXChildren", "AXRows", "AXVisibleChildren", "AXContents"}
		try
			set xVals to value of attribute (xAttrName as text) of xList
			set xOut to xOut & (xAttrName as text) & " 个数=" & ((count of xVals) as text) & linefeed
			if (xAttrName as text) starts with "AXSelected" then
				repeat with xVal in xVals
					set xOut to xOut & "    选中项：" & my xDescribe(contents of xVal) & linefeed
				end repeat
			end if
		on error xErr
			set xOut to xOut & (xAttrName as text) & "：读不到（" & xErr & "）" & linefeed
		end try
	end repeat
	set xKids to {}
	try
		set xKids to UI elements of xList
	end try
end tell
set xCount to 0
repeat with xKid in xKids
	set xCount to xCount + 1
	if xCount > 14 then exit repeat
	set xOut to xOut & "  子元素 " & (xCount as text) & "：" & my xDescribe(contents of xKid) & " | 属性=" & my xAttrNames(contents of xKid) & linefeed
end repeat
return xOut
"""

KEY_SCRIPT = r"""
-- 按一下方向键 / Esc（key code 125=下，126=上，53=Esc）。先确认语音备忘录在最前面，不在就不按。
tell application id "com.apple.VoiceMemos" to activate
delay 0.5
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	if frontmost of xProc is false then return "中止：语音备忘录不在最前面，没有按键"
	key code KEYCODE
end tell
delay 0.7
return "已按键"
"""

RENAME_OPEN_SCRIPT = r"""
-- 点「文件 → 重新命名…」，看能不能读到选中录音的标题（之后由另一步按 Esc 取消）。没有选中录音时它是灰色的，就不点。
tell application id "com.apple.VoiceMemos" to activate
delay 0.4
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	if frontmost of xProc is false then return "中止：语音备忘录不在最前面，没有点"
	set xItem to menu item "重新命名…" of menu 1 of menu bar item "文件" of menu bar 1 of xProc
	if (enabled of xItem) is false then return "「重新命名…」现在是灰色的（没有选中录音），没有点它"
	click xItem
end tell
delay 0.8
return "已点「重新命名…」"
"""


def key_script(code):
    assert code in (125, 126, 53)   # 下、上、Esc；别的键一律不按
    return KEY_SCRIPT.replace("KEYCODE", str(code))


def _mask_titles(text):
    if not SHOW:
        for t in sorted(TITLES, key=len, reverse=True):
            text = text.replace(t, mask(t))
    return text


def _step(title, script, timeout=60):
    out = _run_applescript(title, script, timeout)
    print(f"\n【{title}】")
    print(_mask_titles(out.strip()) if out is not None else "（没有结果）")
    return out


def _state(label):
    _step(f"{label}：菜单项是否可用", MENU_STATE_SCRIPT)
    _step(f"{label}：焦点元素", FOCUS_SCRIPT)
    _step(f"{label}：列表里选中的元素", LIST_SCRIPT, 120)


def interactive():
    section("交互探测（会按几次方向键，不会删除、不会改名）")
    if platform.system() != "Darwin":
        print("不是 macOS，跳过")
        return
    print("会做的事：用方向键 上 / 下 在录音列表里选中录音；点一次「文件 → 重新命名…」读出标题，然后按 Esc 取消。", file=sys.stderr)
    print("不会做的事：点「删除」、真的改名、输入文字。运行时请不要碰键盘和鼠标，约 1 分钟。", file=sys.stderr)
    if "--yes" not in sys.argv:
        if input("输入 yes 继续（其他任何输入都会退出）：").strip().lower() != "yes":
            print("已取消，什么都没有做。")
            return
    print("语音备忘录会被调到最前面。每次按键前都会确认它在最前面，不在就不按。")
    _state("0 基线（还没按任何键）")
    _step("1 列表的属性", LIST_SCRIPT, 120)
    for n, (code, what) in enumerate([(125, "下"), (125, "下"), (126, "上")], 1):
        _step(f"按键 {n}：方向键 {what}", key_script(code))
        _state(f"{n} 按 {what} 之后")
    _step("2 点「重新命名…」", RENAME_OPEN_SCRIPT)
    _step("2 重命名状态下的焦点元素（应该是标题输入框，值就是选中录音的标题）", FOCUS_SCRIPT)
    _step("2 按 Esc 取消", key_script(53))
    _state("3 取消之后")
    print("\n已恢复原状：没有删除、没有改名。请在语音备忘录里看一眼，确认录音的名字都没变。")


def _run_applescript(label, script, timeout):
    code, out, err = run(["osascript", "-e", script], timeout=timeout)
    if code != 0:
        print(f"{label}：读取失败：{err}")
        if "1002" in err or "assistive" in err.lower() or "辅助" in err:
            print("→ 需要给“终端”开「辅助功能」权限：系统设置 → 隐私与安全性 → 辅助功能，打开“终端”后再运行一次")
        return None
    return out


def ui():
    section("界面结构（只读，不点击）")
    if platform.system() != "Darwin":
        print("不是 macOS，跳过")
        return
    print("--- 菜单（「文件」「编辑」，灰色 = 现在不可用）---")
    out = _run_applescript("菜单", MENU_SCRIPT, 90)
    if out is not None:
        print(out)
    print("\n--- 窗口里的元素（数字是层级；selected=true 的是被选中的）---")
    out = _run_applescript("窗口结构", TREE_SCRIPT, 200)
    if out is None:
        return
    if not SHOW:   # 界面里会出现录音标题：只把录音标题打码，菜单、按钮名照实输出
        for t in sorted(TITLES, key=len, reverse=True):
            out = out.replace(t, mask(t))
    lines = out.splitlines()
    if len(lines) > 2500:
        out = "\n".join(lines[:2500]) + f"\n……（太长，只显示前 2500 行，共 {len(lines)} 行）"
    print(out)


if __name__ == "__main__":
    print(f"VoiceNote：语音备忘录探测（第 {PROBE_VERSION} 版）。" + ("交互模式：会按方向键选中录音，" if INTERACTIVE else "只读模式：") + "不会删除、不会改名、不会修改任何录音或数据库。")
    system_info()
    if INTERACTIVE:
        database_titles_only()
        interactive()
    else:
        print("提示：运行前请先在「语音备忘录」里点选一条录音（只是选中，不要删除或改名）。")
        database()   # 先读数据库：拿到录音标题，界面输出里才能把它们打码
        ui()
    print("\n完成。请把以上全部内容发给开发者。")
