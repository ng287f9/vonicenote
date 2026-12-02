#!/bin/bash
# 真机测试 vn-syscapture（需要「终端」有“屏幕与系统录音”权限）。结果写到 /tmp/vn_syscapture_test.txt
OUT=/tmp/vn_syscapture_test.txt
BIN=${1:-/tmp/vn-syscapture}
TTS=/tmp/vn_sc_test.aiff
rm -f "$OUT"
caffeinate -u -t 3 &   # 唤醒显示器（无人时显示器休眠，ScreenCaptureKit 看不到显示器）
sleep 1
{
echo "== $(date '+%F %T') 测试 $BIN"
say -v Tingting "这是一段测试，用来检查系统声音录音程序。" -o "$TTS" 2>/dev/null || say "This is a test of the system audio capture program." -o "$TTS"
echo "-- 1. 参数错误应该退出码 2"
"$BIN" ; echo "无参数 exit=$?"
"$BIN" /nonexistent-dir/x.pcm ; echo "写不了的路径 exit=$?"
echo "-- 2. 正常录音 6 秒，第 1.5 秒起播放测试语音，第 5 秒发 SIGTERM"
rm -f /tmp/vn_sc_test.pcm
"$BIN" /tmp/vn_sc_test.pcm & PID=$!
sleep 1.5; afplay "$TTS" &
sleep 3.5
echo "录音中文件大小 $(stat -f %z /tmp/vn_sc_test.pcm) 字节（应该在增长）"
kill -TERM $PID; wait $PID; echo "SIGTERM 后 exit=$?"
python3 - <<'PY'
import array, os
p="/tmp/vn_sc_test.pcm"; n=os.path.getsize(p)
a=array.array("h"); a.frombytes(open(p,"rb").read()[:n//2*2])
peak=max(abs(x) for x in a)/32768; sec=len(a)/16000
loud=sum(1 for i in range(0,len(a),8000) if max(abs(x) for x in a[i:i+8000])>600)
print(f"PCM：{sec:.2f} 秒，峰值 {peak:.3f}，有声音的半秒数 {loud}/{len(a)//8000} →", "✅" if peak>0.02 and 3.0<sec<6.0 else "❌")
PY
echo "-- 3. SIGINT 同样干净退出"
"$BIN" /tmp/vn_sc_test2.pcm & PID=$!; sleep 2; kill -INT $PID; wait $PID; echo "SIGINT 后 exit=$?"
echo "-- 4. 退出后没有遗留进程"
pgrep -x vn-syscapture || echo "（没有遗留）"
echo "== 完成"
} > "$OUT" 2>&1
