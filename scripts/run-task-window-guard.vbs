' task-window-guard - hidden launcher for the task-window-guard scheduled task.
'
' WHY: the task runs every 30 minutes. Running powershell.exe directly from
' Task Scheduler (Interactive logon) allocates a console every time, so the
' guard itself would flash a window - which is exactly what it exists to stop.
' wscript.exe is a GUI host and allocates no console.
'
' NOTE: kept ASCII-only on purpose (VBScript reads .vbs as ANSI/GBK here).

Option Explicit

Dim sh
Set sh = CreateObject("WScript.Shell")

sh.CurrentDirectory = "F:\yt2bili"

' 0 = hidden window, True = wait for powershell to exit
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""F:\yt2bili\scripts\task-window-guard.ps1""", 0, True
