@echo off
rem Rebuilds dist\LiveTranscriber\LiveTranscriber.exe from the source files.
rem Close Live Transcriber first. Needs the .venv folder (see requirements.txt).
cd /d "%~dp0"
.venv\Scripts\python.exe make_icon.py
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean LiveTranscriber.spec
rmdir /s /q build
rem Transparent NTFS compression: the app folder takes about a third less disk space.
compact /c /s:"dist\LiveTranscriber" /a /i /exe:lzx /q
