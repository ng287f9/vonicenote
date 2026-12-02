#!/bin/bash
# 实时转录 · 阶段 0 探测：能不能录到系统声音（ScreenCaptureKit）和麦克风。只读，不改任何东西。
# 用法：在「终端」里运行，或在访达里双击（会用「终端」打开）。权限算在「终端」头上。
# 结果同时写到 /tmp/vn_probe_audio.txt
set -u
cd "$(dirname "$0")"
OUT=/tmp/vn_probe_audio.txt
BIN=/tmp/vn_probe_system_audio
TTS=/tmp/vn_probe_tts.aiff
exec > >(tee "$OUT") 2>&1
echo "== $(date '+%F %T')  macOS $(sw_vers -productVersion)"
if [ ! -x "$BIN" ] || [ probe_system_audio.swift -nt "$BIN" ]; then
  swiftc -O -o "$BIN" probe_system_audio.swift || { echo "编译失败（需要 Xcode 命令行工具：xcode-select --install）"; exit 1; }
fi
say -v Tingting "这是一段测试，用来检查能不能录到系统声音。" -o "$TTS" 2>/dev/null || say "This is a system audio test." -o "$TTS"
echo "== 1. 系统声音：录 7 秒，第 2 秒起播放一句测试语音"
( sleep 2; afplay "$TTS" ) &
"$BIN" /tmp/vn_probe_sys.f32 7
wait
python3 - <<'PY'
import array, os
p = "/tmp/vn_probe_sys.f32"
n = os.path.getsize(p) // 4 if os.path.exists(p) else 0
if not n:
    print("结果：没有数据（多半是没有「屏幕与系统录音」权限：系统设置 → 隐私与安全性 → 屏幕与系统录音，打开「终端」后重新运行）")
else:
    a = array.array("f"); a.frombytes(open(p, "rb").read())
    peak = max(abs(x) for x in a)
    print(f"结果：{n / 16000:.1f} 秒，峰值 {peak:.3f} →", "✅ 录到了系统声音" if peak > 0.02 else "⚠ 几乎是静音")
PY
echo "== 2. 麦克风：用 ffmpeg 录 4 秒默认麦克风（请说几句话）"
ffmpeg -hide_banner -loglevel error -y -f avfoundation -i ":default" -t 4 -ac 1 -ar 16000 -f s16le /tmp/vn_probe_mic.pcm
python3 - <<'PY'
import array, os
p = "/tmp/vn_probe_mic.pcm"
n = os.path.getsize(p) // 2 if os.path.exists(p) else 0
if not n:
    print("结果：没有数据（检查「麦克风」权限：系统设置 → 隐私与安全性 → 麦克风，打开「终端」）")
else:
    a = array.array("h"); a.frombytes(open(p, "rb").read())
    peak = max(abs(x) for x in a) / 32768
    print(f"结果：{n / 16000:.1f} 秒，峰值 {peak:.3f} →", "✅ 录到了麦克风" if peak > 0.02 else "⚠ 几乎是静音（权限或设备问题）")
PY
echo "== 3. 输入设备列表"
ffmpeg -hide_banner -f avfoundation -list_devices true -i "" 2>&1 | grep -A30 "audio devices" | sed 's/^\[[^]]*\] //'
echo "== 完成。结果在 $OUT"
