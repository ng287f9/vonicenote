#!/usr/bin/env bash
# VoiceNote 安装脚本（macOS, Apple Silicon 推荐）
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "❌ 需要 ffmpeg，请先运行：brew install ffmpeg"
  exit 1
fi

PY="$(command -v python3.12 || command -v python3.11 || command -v python3.10 || command -v python3)"
echo "使用 Python: $PY ($($PY --version))"

"$PY" -m venv .venv
.venv/bin/pip install -U pip wheel
# av==14.2.0：faster-whisper 1.2.1 依赖的 metadata_errors 参数在 av>=19 中被移除
.venv/bin/pip install "av==14.2.0"
if [ "$(uname -s)" = "Darwin" ] && [ "$(uname -m)" = "arm64" ]; then
  .venv/bin/pip install -e ".[local,live]"   # live：实时转录用的 mlx-whisper
else
  .venv/bin/pip install -e ".[local]"
fi

mkdir -p "$HOME/.voicenote"
if [ ! -f "$HOME/.voicenote/config.json" ]; then
  cp config.example.json "$HOME/.voicenote/config.json"
  echo "已生成配置文件：~/.voicenote/config.json（请填写 HF token 和大模型 API key，也可以之后在网页界面的“设置”里填）"
fi

echo
echo "✅ 安装完成。建议把下面这行加入 ~/.zshrc："
echo "   alias voicenote=\"$(pwd)/.venv/bin/voicenote\""
echo "然后运行：voicenote doctor   检查环境"
echo "           voicenote          打开网页界面（等同于 voicenote gui）"