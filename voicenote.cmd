@echo off
rem VoiceNote launcher (Windows): runs from the repo's .venv, no PATH changes needed.
rem   voicenote.cmd           open the web UI
rem   voicenote.cmd doctor    check the environment
rem   voicenote.cmd migrate "D:\VoiceNotes-mac"   import data copied from a Mac
rem (Messages here are ASCII on purpose: cmd.exe reads this file with the console code page, not UTF-8.)
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%.venv\Scripts\voicenote.exe" (
  "%ROOT%.venv\Scripts\voicenote.exe" %*
) else (
  echo Not installed yet. Run:  powershell -ExecutionPolicy Bypass -File "%ROOT%install-windows.ps1"
  exit /b 1
)
