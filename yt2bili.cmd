@echo off
REM yt2bili launcher - keep this file ASCII only.
REM cmd.exe decodes .cmd with the OEM codepage; non-ASCII bytes here break parsing.
setlocal
chcp 65001 >nul
set "PYUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "PY=F:\yt2bili\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=D:\Python312\python.exe"
"%PY%" "F:\yt2bili\yt2bili.py" %*
endlocal
