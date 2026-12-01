#!/usr/bin/env python3
"""只读探测：看清你 Mac 上「语音备忘录」的界面结构和数据库字段，用来实现“在 VoiceNote 里删除 / 改名 iCloud 录音”。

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
on describe(e, depth)
    set ind to ""
    repeat depth times
        set ind to ind & "  "
    end repeat
    set r to "?"
    set n to ""
    set d to ""
    set v to ""
    set act to ""
    try
        set r to role of e as text
    end try
    try
        set n to name of e as text
    end try
    try
        set d to description of e as text
    end try
    try
        set v to value of e as text
    end try
    try
        set act to name of every action of e
        set AppleScript's text item delimiters to ","
        set act to act as text
        set AppleScript's text item delimiters to ""
    end try
    return ind & r & " | name=" & n & " | desc=" & d & " | value=" & v & " | actions=" & act & linefeed
end describe

on walk(e, depth, maxDepth)
    set out to my describe(e, depth)
    if depth < maxDepth then
        try
            set kids to UI elements of e
            set k to 0
            repeat with c in kids
                set k to k + 1
                if k > 40 then
                    set out to out & "  ...（只列前 40 个）" & linefeed
                    exit repeat
                end if
                set out to out & my walk(c, depth + 1, maxDepth)
            end repeat
        end try
    end if
    return out
end walk

tell application "VoiceMemos" to activate
delay 2
tell application "System Events"
    set procName to ""
    repeat with nm in {"VoiceMemos", "Voice Memos", "语音备忘录"}
        if exists process nm then
            set procName to nm as text
            exit repeat
        end if
    end repeat
    if procName is "" then return "找不到语音备忘录的进程"
    tell process procName
        set out to "进程：" & procName & linefeed & "窗口数：" & (count of windows) & linefeed
        try
            set out to out & "菜单栏：" & linefeed
            repeat with m in menu bar items of menu bar 1
                set out to out & "  " & (name of m as text) & linefeed
            end repeat
            try
                set out to out & "  编辑菜单：" & linefeed
                repeat with mi in menu items of menu 1 of menu bar item 4 of menu bar 1
                    try
                        set out to out & "    " & (name of mi as text) & linefeed
                    end try
                end repeat
            end try
        end try
        if (count of windows) > 0 then
            set out to out & "窗口结构：" & linefeed & my walk(window 1, 0, 9)
        end if
        return out
    end tell
end tell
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
    print(out)


if __name__ == "__main__":
    print("VoiceNote：语音备忘录只读探测。不会修改任何录音或数据库。")
    system_info()
    database()   # 先读数据库：拿到录音标题，界面输出里才能把它们打码
    ui()
    print("\n完成。请把以上全部内容发给开发者。")
