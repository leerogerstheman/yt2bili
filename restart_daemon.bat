@echo off
REM yt2bili daemon restart - triggered daily by the yt2bili-restart task.
REM Keep this file ASCII-only (cmd.exe decodes .cmd with the OEM codepage).
REM
REM Do NOT use "start" here. start runs .cmd files through cmd.exe /K, which
REM leaves a visible console window open for the whole session even after the
REM python daemon exits - that is what used to sit on screen from 03:55 until
REM the end of the day. Relaunch through the hidden scheduled task instead
REM (wscript wrapper: no console is ever allocated).
REM
REM "timeout" needs a real console on stdin; under a hidden wscript cmd there
REM is none ("Input redirection is not supported"), so ping is the 5s delay.
taskkill /IM yt2bili.exe /F >nul 2>&1
ping -n 6 127.0.0.1 >nul
schtasks /run /tn yt2bili-daemon >nul 2>&1
