@echo off
rem VoiceNote 启动器（Windows）：用仓库里的 .venv 跑，不用改 PATH
rem   voicenote.cmd           打开网页界面
rem   voicenote.cmd doctor    检查环境
rem   voicenote.cmd migrate "D:\VoiceNotes-mac"   把 Mac 上拷过来的数据搬进来
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%.venv\Scripts\voicenote.exe" (
  "%ROOT%.venv\Scripts\voicenote.exe" %*
) else (
  echo 还没有安装：先运行  powershell -ExecutionPolicy Bypass -File "%ROOT%install-windows.ps1"
  exit /b 1
)
