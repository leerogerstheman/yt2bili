' yt2bili fix-subtitles - hidden launcher for the scheduled task.
' Same trick as run-watchdog.vbs: wscript.exe is a GUI process, no console flash.
' ASCII-only on purpose (VBScript is read as ANSI/GBK on this box).

Option Explicit

Dim sh, cmd
Set sh = CreateObject("WScript.Shell")

sh.CurrentDirectory = "F:\yt2bili"

cmd = """F:\yt2bili\.venv\Scripts\python.exe"" ""F:\yt2bili\scripts\fix_subtitles.py"""

' 0 = hidden window, True = wait for it to exit
sh.Run cmd, 0, True
