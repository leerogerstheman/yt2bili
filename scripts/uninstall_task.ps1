<#
    卸载 yt2bili 的计划任务（守护进程 + 看门狗）。

    用法:
        powershell -ExecutionPolicy Bypass -File scripts\uninstall_task.ps1
#>
param(
    [string]$DaemonTask = "yt2bili-daemon",
    [string]$WatchdogTask = "yt2bili-watchdog"
)

$ErrorActionPreference = 'Stop'

foreach ($name in @($DaemonTask, $WatchdogTask)) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "已卸载: $name" -ForegroundColor Green
    } else {
        Write-Host "不存在: $name"
    }
}
