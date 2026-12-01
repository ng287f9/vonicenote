"""后台实验 2：AXPress 选中 → 点菜单「重新命名…」→ 写输入框 → AXConfirm。全程 Finder 在前台，不按键。只改 VN测试B（改名后改回）。"""
import subprocess, sys, time
sys.path.insert(0, ".")
sys.path.insert(0, "experiments")
from bg_probe import osa, front, to_finder, row_script, titles, cfg, mc, library

def menu_state(menu, prefix):
    return osa(r'''on run xArgv
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	repeat with xI in menu items of menu 1 of menu bar item (item 1 of xArgv) of menu bar 1 of xProc
		try
			set xN to (name of xI) as text
			if xN starts with (item 2 of xArgv) then return xN & " enabled=" & ((enabled of xI) as text)
		end try
	end repeat
	return "没找到"
end tell
end run''', menu, prefix)
def menu_click(menu, prefix):
    return osa(r'''on run xArgv
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	repeat with xI in menu items of menu 1 of menu bar item (item 1 of xArgv) of menu bar 1 of xProc
		try
			set xN to (name of xI) as text
			if xN starts with (item 2 of xArgv) then
				if enabled of xI is false then return "灰色：" & xN
				click xI
				return "已点 " & xN
			end if
		end try
	end repeat
	return "没找到"
end tell
end run''', menu, prefix)
FIELD = r'''
on xFindField(xElem, xDepth)
	if xDepth > 6 then return missing value
	tell application "System Events"
		set xRole to ""
		try
			set xRole to (role of xElem) as text
		end try
		if xRole is "AXTextField" then
			set xF to ""
			try
				set xF to (value of attribute "AXFocused" of xElem) as text
			end try
			if xF is "true" then return xElem
		end if
		set xKids to {}
		try
			set xKids to UI elements of xElem
		end try
	end tell
	repeat with xK in xKids
		set xHit to my xFindField(contents of xK, xDepth + 1)
		if xHit is not missing value then return xHit
	end repeat
	return missing value
end xFindField
'''
def field_action(mode, new=""):
    body = FIELD + r'''
on run xArgv
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		set xRoot to value of attribute "AXFocusedUIElement" of xProc
	end tell
	set xF to my xFindField(xRoot, 0)
	if xF is missing value then return "没找到获得焦点的输入框"
	tell application "System Events"
		set xOld to (value of xF) as text
		if (item 1 of xArgv) is "read" then return "旧值=" & xOld
		set value of xF to (item 2 of xArgv)
		try
			perform action "AXConfirm" of xF
			return "已写入并 AXConfirm；旧值=" & xOld
		on error xE
			return "已写入，但 AXConfirm 失败：" & xE
		end try
	end tell
end run
'''
    return osa(body, mode, new)

print("开始:", titles())
to_finder(); print("Finder 在前台：", front())
print("AXPress 选中 VN测试B：", osa(row_script('tell application "System Events"\n perform action "AXPress" of xRow\n return "selected=" & ((value of attribute "AXSelected" of xRow) as text)\n end tell'), "VN测试B, "))
time.sleep(0.5)
print("「重新命名…」：", menu_state("文件", "重新命名"), "| 「删除」：", menu_state("编辑", "删除"))
print("最前面：", front())
print("点「重新命名…」：", menu_click("文件", "重新命名")); time.sleep(0.8)
print("最前面：", front())
print("读输入框（找焦点输入框）：", field_action("read"))
print("写入 VN测试B2 + AXConfirm：", field_action("write", "VN测试B2")); time.sleep(1.5)
print("语音备忘录里：", titles(), "| 最前面：", front())
