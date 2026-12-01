#!/usr/bin/env python3
"""只读探测（第 3 版：读到录音列表的每一行、选中状态、菜单项是否可用）：看清你 Mac 上「语音备忘录」的界面结构和数据库字段，用来实现“在 VoiceNote 里删除 / 改名 iCloud 录音”。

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
PROBE_VERSION = 3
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


UI_SCRIPT = r'''
-- 只读：列出语音备忘录的菜单（含是否可用）和窗口结构（含哪一行被选中），不点击、不输入。
-- 所有读界面元素的语句都放在 tell application "System Events" 里。

on info(e)
	set r to "?"
	set n to ""
	set d to ""
	set v to ""
	set sel to ""
	set ident to ""
	set actText to ""
	tell application "System Events"
		try
			set r to (role of e) as text
		end try
		try
			set n to (name of e) as text
		end try
		try
			set d to (description of e) as text
		end try
		try
			set v to (value of e) as text
		end try
		try
			set sel to (value of attribute "AXSelected" of e) as text
		end try
		try
			set ident to (value of attribute "AXIdentifier" of e) as text
		end try
		try
			set actNames to name of every action of e
			set AppleScript's text item delimiters to ","
			set actText to actNames as text
			set AppleScript's text item delimiters to ""
		end try
	end tell
	return {r, n, d, v, sel, ident, actText}
end info

on walk(e, depth, maxDepth)
	set i to my info(e)
	set r to item 1 of i
	set n to item 2 of i
	set d to item 3 of i
	set v to item 4 of i
	set sel to item 5 of i
	set ident to item 6 of i
	set actText to item 7 of i
	set out to ""
	-- 没有名字、没有说明的普通分组不打印（只占地方），但仍然往里读
	set plain to (r is "AXGroup") and (d is "组" or d is "missing value" or d is "") and (n is "missing value") and (sel is "") and (ident is "")
	if not plain then
		set ind to ""
		repeat depth times
			set ind to ind & " "
		end repeat
		set out to ind & depth & " " & r & " | name=" & n & " | desc=" & d & " | value=" & v & " | selected=" & sel & " | id=" & ident & " | actions=" & actText & linefeed
	end if
	if depth < maxDepth then
		set kids to {}
		tell application "System Events"
			try
				set kids to UI elements of e
			end try
		end tell
		set k to 0
		repeat with c in kids
			set k to k + 1
			if k > 80 then
				set out to out & "  ...（这一层只列前 80 个）" & linefeed
				exit repeat
			end if
			set out to out & my walk(contents of c, depth + 1, maxDepth)
		end repeat
	end if
	return out
end walk

with timeout of 170 seconds
	tell application id "com.apple.VoiceMemos" to activate
	delay 2
	set out to ""
	set w to missing value
	tell application "System Events"
		set procs to (every process whose bundle identifier is "com.apple.VoiceMemos")
		if (count of procs) is 0 then return "找不到语音备忘录的进程"
		set p to item 1 of procs
		set out to "进程：" & ((name of p) as text) & linefeed & "窗口数：" & ((count of windows of p) as text) & linefeed
		set out to out & "菜单（只列 文件 / 编辑，并标出灰色不可用的项）：" & linefeed
		repeat with m in (menu bar items of menu bar 1 of p)
			set mName to ""
			try
				set mName to (name of m) as text
			end try
			if mName is "文件" or mName is "编辑" or mName is "File" or mName is "Edit" then
				set out to out & "  [" & mName & "]" & linefeed
				try
					repeat with mi in (menu items of menu 1 of m)
						try
							set miName to name of mi
							set en to true
							try
								set en to enabled of mi
							end try
							if miName is not missing value then
								set flag to ""
								if en is false then set flag to "   （灰色，不可用）"
								set out to out & "    " & (miName as text) & flag & linefeed
							end if
						end try
					end repeat
				end try
			end if
		end repeat
		if (count of windows of p) > 0 then set w to window 1 of p
	end tell
	if w is not missing value then set out to out & "窗口结构（只列有名字 / 说明 / 选中状态的元素，数字是层级）：" & linefeed & my walk(w, 0, 22)
end timeout
return out
'''


def ui():
    section("界面结构（只读，不点击）")
    if platform.system() != "Darwin":
        print("不是 macOS，跳过")
        return
    code, out, err = run(["osascript", "-e", UI_SCRIPT], timeout=180)
    if code != 0:
        print("读取失败：", err)
        if "1002" in err or "assistive" in err.lower() or "辅助" in err:
            print("→ 需要给“终端”开「辅助功能」权限：系统设置 → 隐私与安全性 → 辅助功能，打开“终端”后再运行一次")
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
