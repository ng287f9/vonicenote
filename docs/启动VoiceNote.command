#!/bin/bash
# VoiceNote 独立版一键启动（不依赖 DSH）
PORT=8778
if ! pgrep -f "voicenote gui" >/dev/null && ! pgrep -f gui_server.py >/dev/null; then
  nohup "$HOME/Apps/voicenote/.venv/bin/voicenote" gui --port $PORT >/tmp/voicenote_gui.log 2>&1 &
  sleep 3
fi
open "http://127.0.0.1:$PORT" || true
echo "VoiceNote 独立版已启动：http://127.0.0.1:$PORT"
