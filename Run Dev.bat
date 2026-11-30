@echo off
rem Runs the app straight from the source code (no exe build) - for trying changes.
rem Closes the finished exe and any earlier dev copy first, so only one runs.
taskkill /f /im LiveTranscriber.exe >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | Where-Object { $_.CommandLine -like '*LiveTranscriber*app.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0app.py"
