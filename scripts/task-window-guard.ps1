<#
    task-window-guard.ps1

    WHY
    Every scheduled task on this machine that logs on as the interactive user
    (LogonType=Interactive / InteractiveToken) and whose action is cmd.exe,
    powershell.exe, a .bat or a .cmd gets a REAL console allocated by Task
    Scheduler before the program can hide it. With Windows Terminal as the
    default console host that shows up as a window flashing on screen.

    This script finds tasks in that shape and rewrites their action to
    "wscript.exe run-hidden.vbs <target> [args]" - wscript is a GUI host and
    allocates no console at all, so nothing can appear.

    SAFETY
      * \\Microsoft\\* tasks are never touched (system own tasks).
      * Tasks already using wscript are skipped.
      * Tasks with more than one action are skipped (not auto-parsed).
      * Exclusion list for tasks that may want a visible window.
      * Every changed task is exported to an XML backup first.
      * Tasks whose target file cannot be resolved are logged and skipped.
      * -DryRun only reports what it would do.

    USAGE
      powershell -NoProfile -ExecutionPolicy Bypass -File task-window-guard.ps1
      powershell ... -File task-window-guard.ps1 -DryRun
#>
param(
    [switch]$DryRun,
    [string]$Wrapper = 'F:\PixivCrawler\scripts\run-hidden.vbs',
    [string]$LogDir = 'F:\yt2bili\logs\task-guard',
    [string[]]$Exclude = @('hs-control')
)

$ErrorActionPreference = 'Continue'

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogPath = Join-Path $LogDir 'task-guard.log'
$Stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$BackupDir = Join-Path $LogDir ("backups\" + $Stamp)

function Write-Log([string]$msg) {
    $line = '{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -Path $LogPath -Value $line -Encoding UTF8
    Write-Host $line
}

function Get-WrapTarget($task) {
    # Returns @{Path=...; Extra=...} for a task whose action would allocate a
    # console, or $null when the action is not in that shape.
    $act = $task.Actions[0]
    $exe = [string]$act.Execute
    $arg = [string]$act.Arguments

    if ($exe -match '(?i)\.(bat|cmd)$') {
        return @{ Path = $exe; Extra = $arg.Trim() }
    }

    if ($exe -match '(?i)(^|\\)powershell(\.exe)?$') {
        $m = [regex]::Match($arg, '(?is)-File\s+(?:"([^"]+)"|(''[^'']+''|\S+))(.*)$')
        if ($m.Success) {
            $p = if ($m.Groups[1].Success) { $m.Groups[1].Value } else { $m.Groups[2].Value.Trim("'") }
            return @{ Path = $p; Extra = $m.Groups[3].Value.Trim() }
        }
        return $null
    }

    if ($exe -match '(?i)(^|\\)cmd(\.exe)?$') {
        $m = [regex]::Match($arg, '(?is)^\s*/c\s+(?:"([^"]+)"|(\S+))(.*)$')
        if ($m.Success) {
            $p = if ($m.Groups[1].Success) { $m.Groups[1].Value } else { $m.Groups[2].Value }
            return @{ Path = $p; Extra = $m.Groups[3].Value.Trim() }
        }
        return $null
    }

    return $null
}

$changed = 0
$scanned = 0

foreach ($t in Get-ScheduledTask) {
    if ($t.TaskPath -match '^\\Microsoft\\') { continue }
    if ($t.Actions.Count -ne 1) { continue }
    $act = $t.Actions[0]
    $exe = [string]$act.Execute
    if (-not $exe) { continue }
    if ($exe -match '(?i)wscript') { continue }
    if ($Exclude -contains $t.TaskName) { continue }
    $scanned++

    $wrap = Get-WrapTarget $t
    if (-not $wrap) { continue }

    $target = $wrap.Path
    if (-not (Test-Path -LiteralPath $target)) {
        Write-Log ("SKIP (target missing) {0}{1} -> {2}" -f $t.TaskPath, $t.TaskName, $target)
        continue
    }

    $extra = $wrap.Extra
    $newArg = '"{0}" "{1}"' -f $Wrapper, $target
    if ($extra) { $newArg = $newArg + ' ' + $extra }

    $wd = [string]$act.WorkingDirectory
    if (-not $wd) { $wd = Split-Path -Parent $target }

    $full = $t.TaskPath + $t.TaskName
    if ($DryRun) {
        Write-Log ("DRYRUN would wrap {0}  ({1} {2})" -f $full, $exe, $act.Arguments)
        continue
    }

    try {
        New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
        $safe = ($full -replace '[\\/:*?"<>|]', '_')
        schtasks /query /tn $full /xml | Set-Content -LiteralPath (Join-Path $BackupDir "$safe.xml") -Encoding UTF8

        $newAct = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument $newArg -WorkingDirectory $wd
        Set-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -Action $newAct -ErrorAction Stop | Out-Null

        $changed++
        Write-Log ("WRAPPED {0}  ({1}) -> wscript {2}" -f $full, $exe, $newArg)
    } catch {
        Write-Log ("FAILED  {0} : {1}" -f $full, $_.Exception.Message)
    }
}

Write-Log ("done: scanned {0} task(s), wrapped {1}, dryrun={2}" -f $scanned, $changed, [bool]$DryRun)
