<#
    恢复无人值守运行。

    跟「暂停」正好相反，三步一起做：
      1. 删掉暂停标记（daemon.pause）
      2. 重新启用两个计划任务（yt2bili-daemon / yt2bili-watchdog）
      3. 立刻拉起守护进程，不用等 5 分钟的触发器

    用法（普通 PowerShell 即可，不需要管理员）：
        powershell -ExecutionPolicy Bypass -File F:\yt2bili\scripts\resume.ps1

    也可以不点恢复、只让计划任务自己带起来（最多等 5 分钟）：
        Enable-ScheduledTask -TaskName yt2bili-daemon
#>
param(
    [string]$WorkDir = "F:\yt2bili",
    [int]$Interval = 5
)

$ErrorActionPreference = 'Stop'

# 1) 解除暂停
$pauseFile = Join-Path $WorkDir 'logs\daemon.pause'
if (Test-Path $pauseFile) {
    Remove-Item $pauseFile -Force
    Write-Host "已解除暂停标记: $pauseFile" -ForegroundColor Green
} else {
    Write-Host "本来就没在暂停" -ForegroundColor DarkGray
}

# 2) 重新启用计划任务
foreach ($name in @('yt2bili-daemon', 'yt2bili-watchdog')) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Enable-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue | Out-Null
        Write-Host "已启用计划任务: $name" -ForegroundColor Green
    }
}

# 3) 立刻拉起守护进程
Start-ScheduledTask -TaskName 'yt2bili-daemon'
Start-Sleep -Seconds 3
Write-Host "守护进程已拉起，约 20 秒后可用" -ForegroundColor Green
Write-Host "看状态: http://127.0.0.1:8765/" -ForegroundColor Cyan
Write-Host ""
Write-Host "提醒：B 站有日配额。config.yaml 里的 upload.daily_limit /"
Write-Host "min_interval_minutes 控制节奏，被限流了就在 Web 控制台的"
Write-Host "「通知与限频」卡片里改。" -ForegroundColor DarkGray
