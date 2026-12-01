#!/usr/bin/env python3
"""只读探测（第 4 版：修正第 3 版里 AppleScript 变量名 plain 是保留字的编译错误；菜单和窗口结构分开读）：看清你 Mac 上「语音备忘录」的界面结构和数据库字段，用来实现“在 VoiceNote 里删除 / 改名 iCloud 录音”。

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
PROBE_VERSION = 4
SHOW = "--show-titles" in sys.argv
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
    print(f"VoiceNote：语音备忘录只读探测（第 {PROBE_VERSION} 版）。不会修改任何录音或数据库。")
    print("提示：运行前请先在「语音备忘录」里点选一条录音（只是选中，不要删除或改名），这样能看到“选中”在界面里是什么样。")
    system_info()
    database()   # 先读数据库：拿到录音标题，界面输出里才能把它们打码
    ui()
    print("\n完成。请把以上全部内容发给开发者。")
