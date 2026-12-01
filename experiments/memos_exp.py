"""阶段 0 实验（E2/E3）的小工具。只对名称以 VN测试 开头的测试录音动手；别的录音一律拒绝。
所有写操作都通过「语音备忘录」自己的菜单；数据库只读（复制到临时目录再读）。"""
import glob, hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, time

DB_DIR = os.path.expanduser("~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings")
FOCUS = r'''
tell application id "com.apple.VoiceMemos" to activate
delay 0.4
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	if frontmost of xProc is false then return "ABORT|不在最前面"
	set xF to missing value
	try
		set xF to value of attribute "AXFocusedUIElement" of xProc
	end try
	if xF is missing value then return "NOFOCUS"
	set xD to ""
	set xV to ""
	set xS to ""
	set xR to ""
	try
		set xR to (role of xF) as text
	end try
	try
		set xD to (description of xF) as text
	end try
	try
		set xV to (value of xF) as text
	end try
	try
		set xS to (value of attribute "AXSelected" of xF) as text
	end try
	return xR & "|" & xD & "|" & xV & "|" & xS
end tell
'''
KEY = r'''
on run xArgv
	set xCode to (item 1 of xArgv) as integer
	tell application id "com.apple.VoiceMemos" to activate
	delay 0.4
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		if frontmost of xProc is false then return "ABORT|不在最前面"
		key code xCode
	end tell
	delay 0.6
	return "OK"
end run
'''
MENU = r'''
on run xArgv
	set xMenuName to item 1 of xArgv
	set xPrefix to item 2 of xArgv
	set xDo to item 3 of xArgv
	tell application id "com.apple.VoiceMemos" to activate
	delay 0.4
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		if frontmost of xProc is false then return "ABORT|不在最前面"
		set xItems to menu items of menu 1 of menu bar item xMenuName of menu bar 1 of xProc
		set xAll to ""
		repeat with xItem in xItems
			set xN to ""
			try
				set xN to (name of xItem) as text
			end try
			set xAll to xAll & xN & ";"
			if xN starts with xPrefix then
				set xEn to true
				try
					set xEn to enabled of xItem
				end try
				if xEn is false then return "DISABLED|" & xN
				if xDo is "yes" then click xItem
				return "OK|" & xN
			end if
		end repeat
		return "NOTFOUND|" & xAll
	end tell
end run
'''
WINDOWS = r'''
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	set xOut to "windows=" & ((count of windows of xProc) as text)
	try
		set xOut to xOut & " sheets=" & ((count of sheets of window 1 of xProc) as text)
	end try
	return xOut
end tell
'''

def osa(script, *args, timeout=60):
    p = subprocess.run(["osascript", "-e", script, *map(str, args)], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError("osascript: " + p.stderr.strip())
    return p.stdout.strip()

def focus(): return osa(FOCUS)
def key(code):
    assert code in (125, 126)   # 只允许 下 / 上
    r = osa(KEY, code)
    if r != "OK": raise RuntimeError(r)
def menu(m, prefix, do): return osa(MENU, m, prefix, "yes" if do else "no")

def snapshot():
    with tempfile.TemporaryDirectory() as td:
        for f in glob.glob(DB_DIR + "/CloudRecordings.db*"):
            shutil.copy2(f, td)
        con = sqlite3.connect(f"file:{td}/CloudRecordings.db?mode=ro", uri=True)
        cur = con.execute("SELECT * FROM ZCLOUDRECORDING ORDER BY ZDATE DESC")
        cols = [c[0] for c in cur.description]
        rows = {}
        for r in cur:
            d = {c: (("blob:" + hashlib.sha1(v).hexdigest()[:10]) if isinstance(v, bytes) else v) for c, v in zip(cols, r)}
            rows[d["ZUNIQUEID"]] = d
        counts = {}
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            counts[t] = con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
        return {"rows": rows, "counts": counts}

def diff(a, b):
    out = []
    for u in sorted(set(a["rows"]) | set(b["rows"])):
        ra, rb = a["rows"].get(u), b["rows"].get(u)
        name = (ra or rb).get("ZENCRYPTEDTITLE")
        if ra is None: out.append(f"+ 新增行 {u[:8]} {name}")
        elif rb is None: out.append(f"- 行消失 {u[:8]} {name}")
        else:
            ch = {c: (ra[c], rb[c]) for c in ra if ra[c] != rb[c]}
            if ch: out.append(f"~ {u[:8]} {name}: {ch}")
    ct = {t: (a['counts'][t], b['counts'].get(t)) for t in a['counts'] if a['counts'][t] != b['counts'].get(t)}
    if ct: out.append(f"表行数变化: {ct}")
    return out or ["（没有变化）"]

def select_test(row):
    """把列表选中到 row（只允许测试录音）。证据：焦点行的 desc 以「名称, 」开头、时长一致。"""
    title = row["ZENCRYPTEDTITLE"]
    assert title.startswith("VN测试"), "拒绝：不是测试录音"
    want_dur = int(round(row["ZDURATION"]))
    def ok(f):
        parts = f.split("|")
        return len(parts) >= 4 and parts[1].startswith(title + ", ") and parts[3] == "true"
    for _ in range(10): key(126)   # 回到顶（到顶后再按 ↑ 不会跑到别处，下面会核对）
    for _ in range(12):
        f = focus()
        if ok(f) and f"{want_dur}秒钟" in f.split("|")[2].replace(" ", "") :
            return f
        key(125)
    raise RuntimeError("没找到目标行：" + focus())

def poll(uid, before, seconds=15, step=0.5, marks=(3, 10)):
    t0 = time.time(); last = before; shots = {}; first = None
    while time.time() - t0 < seconds:
        time.sleep(step)
        s = snapshot(); t = time.time() - t0
        if s != last and first is None: first = round(t, 1)
        last = s
        for m in marks:
            if t >= m and m not in shots: shots[m] = s
    return first, shots, last

FIND_FIELDS = r'''
on xWalk(xElem, xDepth, xOut)
	if xDepth > 24 then return xOut
	tell application "System Events"
		set xR to ""
		try
			set xR to (role of xElem) as text
		end try
		if xR is "AXTextField" or xR is "AXTextArea" or xR is "AXComboBox" then
			set xV to ""
			set xD to ""
			set xF to ""
			try
				set xV to (value of xElem) as text
			end try
			try
				set xD to (description of xElem) as text
			end try
			try
				set xF to (value of attribute "AXFocused" of xElem) as text
			end try
			set xOut to xOut & xR & " desc=" & xD & " value=" & xV & " focused=" & xF & linefeed
		end if
		set xKids to {}
		try
			set xKids to UI elements of xElem
		end try
	end tell
	repeat with xK in xKids
		set xOut to my xWalk(contents of xK, xDepth + 1, xOut)
	end repeat
	return xOut
end xWalk
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	set xWin to window 1 of xProc
end tell
return my xWalk(xWin, 0, "")
'''
def fields(): return osa(FIND_FIELDS, timeout=120)

SET_FOCUSED = r'''
on run xArgv
	set xNew to item 1 of xArgv
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		if frontmost of xProc is false then return "ABORT|不在最前面"
		set xF to value of attribute "AXFocusedUIElement" of xProc
		set xRole to (role of xF) as text
		if xRole is not "AXTextField" then return "ABORT|焦点不是输入框:" & xRole
		set xOld to (value of xF) as text
		set value of xF to xNew
		return "OK|旧值=" & xOld & "|新值=" & ((value of xF) as text)
	end tell
end run
'''
RETURN = r'''
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	if frontmost of xProc is false then return "ABORT|不在最前面"
	key code 36
end tell
delay 0.6
return "OK"
'''
def set_focused(text): return osa(SET_FOCUSED, text)
def press_return(): return osa(RETURN)

SET_FIELD = r'''
on xFind(xElem, xDepth, xNew)
	if xDepth > 24 then return ""
	tell application "System Events"
		set xR to ""
		try
			set xR to (role of xElem) as text
		end try
		if xR is "AXTextField" then
			set xF to ""
			try
				set xF to (value of attribute "AXFocused" of xElem) as text
			end try
			if xF is "true" then
				set xOld to (value of xElem) as text
				set value of xElem to xNew
				return "OK|旧值=" & xOld & "|新值=" & ((value of xElem) as text)
			end if
		end if
		set xKids to {}
		try
			set xKids to UI elements of xElem
		end try
	end tell
	repeat with xK in xKids
		set xHit to my xFind(contents of xK, xDepth + 1, xNew)
		if xHit is not "" then return xHit
	end repeat
	return ""
end xFind
on run xArgv
	tell application "System Events"
		set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
		if frontmost of xProc is false then return "ABORT|不在最前面"
		set xWin to window 1 of xProc
	end tell
	set xRes to my xFind(xWin, 0, item 1 of xArgv)
	if xRes is "" then return "ABORT|没有找到获得焦点的输入框"
	return xRes
end run
'''
def set_field(text): return osa(SET_FIELD, text, timeout=120)

ESC = r'''
tell application "System Events"
	set xProc to item 1 of (every process whose bundle identifier is "com.apple.VoiceMemos")
	if frontmost of xProc is false then return "ABORT|不在最前面"
	key code 53
end tell
delay 0.6
return "OK"
'''
def press_esc(): return osa(ESC)

def rename_selected(new, commit=True, tries=6):
    """已选中目标行后：点重命名 → 找到获得焦点的输入框并写入 → 回车（或 Esc）。返回写入结果。"""
    assert menu("文件", "重新命名", True).startswith("OK")
    last = ""
    for _ in range(tries):
        time.sleep(0.6)
        last = set_field(new)
        if last.startswith("OK"): break
    else:
        press_esc(); raise RuntimeError("没找到输入框：" + last)
    (press_return if commit else press_esc)()
    return last
