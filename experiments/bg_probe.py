"""后台操作可行性实验：不激活语音备忘录、不按键，只用辅助功能接口。只对 VN测试B 动手（改名后改回）。"""
import subprocess, sys, time
sys.path.insert(0, ".")
from voicenote import config as C, library, memos_control as mc

FRONT = 'tell application "System Events" to return name of first process whose frontmost is true'
def osa(script, *args, timeout=120):
    p = subprocess.run(["osascript", "-e", script, *map(str, args)], capture_output=True, text=True, timeout=timeout)
    return (p.stdout.strip() or "") + (("  [ERR] " + p.stderr.strip()[:300]) if p.returncode else "")
def front(): return osa(FRONT)
def to_finder(): osa('tell application "Finder" to activate'); time.sleep(0.6)

# 找到名称为 VN测试B 的那一行按钮，返回它所在的路径无法跨调用保存，所以每次都在脚本里重新找
FIND = r'''
on xFindRow(xElem, xDepth, xPrefix)
	if xDepth > 24 then return missing value
	tell application "System Events"
		set xRole to ""
		try
			set xRole to (role of xElem) as text
		end try
		if xRole is "AXButton" then
			set xDesc to ""
			try
				set xDesc to (description of xElem) as text
			end try
			if xDesc starts with xPrefix then return xElem
		end if
		set xKids to {}
		try
			set xKids to UI elements of xElem
		end try
	end tell
	repeat with xK in xKids
		set xHit to my xFindRow(contents of xK, xDepth + 1, xPrefix)
		if xHit is not missing value then return xHit
	end repeat
	return missing value
end xFindRow
'''
def row_script(body):
    return FIND + r'''
on run xArgv
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		set xWin to window 1 of xProc
	end tell
	set xRow to my xFindRow(xWin, 0, item 1 of xArgv)
	if xRow is missing value then return "没找到行"
''' + body + "\nend run\n"

cfg = dict(C.load_config(), memos_control_enabled=True)
def titles(): return sorted(mc._title(r) for r in mc.read_rows(library.find_memo_dir(cfg)) if mc._title(r).startswith("VN测试"))
print("开始:", titles())

print("\n[1] 把 Finder 调到前台。最前面：", end=" "); to_finder(); print(front())
print("[2] 读行（不激活）：")
print("   ", osa(row_script('tell application "System Events" to return (description of xRow) & " | selected=" & ((value of attribute "AXSelected" of xRow) as text)'), "VN测试B, "))
print("    最前面：", front())

print("[3] 用 AX 设置 AXSelected=true（不激活）：")
print("   ", osa(row_script('tell application "System Events"\n try\n set value of attribute "AXSelected" of xRow to true\n return "设置成功 selected=" & ((value of attribute "AXSelected" of xRow) as text)\n on error xE\n return "失败：" & xE\n end try\n end tell'), "VN测试B, "))
print("    最前面：", front())

print("[4] 读「重新命名…」菜单是否可用（不激活）：")
print("   ", osa(r'''tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	set xItem to menu item 1 of menu 1 of menu bar item "文件" of menu bar 1 of xProc
	set xOut to ""
	repeat with xI in menu items of menu 1 of menu bar item "文件" of menu bar 1 of xProc
		try
			set xN to (name of xI) as text
			if xN starts with "重新命名" then set xOut to xN & " enabled=" & ((enabled of xI) as text)
		end try
	end repeat
	return xOut
end tell'''))
print("    最前面：", front())

print("[5] 若没选上：试 AXPress（可能触发播放，之后会暂停）：")
print("   ", osa(row_script('tell application "System Events"\n try\n perform action "AXPress" of xRow\n return "AXPress 已执行 selected=" & ((value of attribute "AXSelected" of xRow) as text)\n on error xE\n return "失败：" & xE\n end try\n end tell'), "VN测试B, "))
print("    最前面：", front())
print("\n结束:", titles())
