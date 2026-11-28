' yt2bili selfcheck - hidden launcher for the scheduled task.
'
' Same trick as run-watchdog.vbs: wscript.exe is a GUI process, so the task
' engine does not flash a console window. ASCII-only on purpose (VBScript is
' read as ANSI/GBK here; UTF-8 Chinese comments break the line breaks).

Option Explicit

Dim sh, cmd
Set sh = CreateObject("WScript.Shell")

sh.CurrentDirectory = "F:\yt2bili"

cmd = """F:\yt2bili\.venv\Scripts\python.exe"" ""F:\yt2bili\scripts\selfcheck.py"" --days 2"

' 0 = hidden window, True = wait for it to exit
sh.Run cmd, 0, True
