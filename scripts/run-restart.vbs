' yt2bili restart - hidden launcher for the yt2bili-restart scheduled task.
'
' WHY THIS FILE EXISTS
'   The task action used to be F:\yt2bili\restart_daemon.bat directly.
'   Task Scheduler runs it with LogonType=Interactive, so a real console is
'   allocated in the signed-in session before anything can hide it - the bat
'   itself flashed, and its "start ... yt2bili.cmd daemon" opened a second,
'   permanent console (cmd /K keeps it after python exits).
'
'   wscript.exe is a GUI app and allocates NO console at all, so nothing can
'   appear on screen. bWaitOnReturn = True keeps wscript alive until the bat
'   exits, so the task root still lives as long as the work does.
'
' NOTE: kept ASCII-only on purpose. VBScript reads .vbs as ANSI (GBK here);
' UTF-8 Chinese comments get mis-decoded and swallow the line breaks.

Option Explicit

Dim sh
Set sh = CreateObject("WScript.Shell")

sh.CurrentDirectory = "F:\yt2bili"

' 0 = hidden window, True = wait for cmd to exit
sh.Run "cmd.exe /c ""F:\yt2bili\restart_daemon.bat""", 0, True
