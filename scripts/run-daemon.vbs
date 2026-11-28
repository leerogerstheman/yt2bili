' yt2bili daemon - hidden launcher for the scheduled task.
'
' WHY THIS FILE EXISTS
'   The scheduled task action used to be:
'     cmd.exe /c "...\yt2bili.exe" daemon --interval 5 >> taskdaemon.log 2>&1
'   The task logs on interactively (LogonType=Interactive), so Task Scheduler
'   allocates a real console in the signed-in session. The default console host
'   on this machine is Windows Terminal, so EVERY task trigger popped up an
'   empty Terminal window - empty because all output is redirected into the log.
'
'   The cmd.exe wrapper must stay: install_task.ps1 documents that launching the
'   exe directly makes Task Scheduler collect the whole process tree right
'   after the exe hands its handle to python (re-exec). The daemon then
'   "starts for 1 second and silently vanishes", with nothing in the log.
'   wscript only hides cmd; it does not change the lifetime relationship.
'
'   bWaitOnReturn = True keeps wscript alive until cmd.exe exits, so the task
'   root still lives as long as the daemon does and the tree is not collected.
'
' NOTE: kept ASCII-only on purpose. VBScript reads .vbs as ANSI (GBK here);
' UTF-8 Chinese comments in this file get mis-decoded and the stray bytes
' swallow the line breaks, which merges the real code into a comment.

' NOTE: the command string below MUST stay byte-identical to the original
' task Arguments ("/c ""..yt2bili.exe"" daemon --interval 5 >> taskdaemon.log 2>&1").
' cmd.exe /c has its own quote-stripping rules: extra quotes around the log
' path change how argv is split and the whole command silently fails.
' Keep the log path UNQUOTED, exactly as the original task had it.

Option Explicit

Dim sh, cmd
Set sh = CreateObject("WScript.Shell")

sh.CurrentDirectory = "F:\yt2bili"

cmd = "cmd.exe /c ""F:\yt2bili\dist\yt2bili\yt2bili.exe"" daemon --interval 5 >> F:\yt2bili\logs\taskdaemon.log 2>&1"

' 0 = hidden window, True = wait for cmd to exit
sh.Run cmd, 0, True
