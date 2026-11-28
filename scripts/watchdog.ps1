<#
    yt2bili 看门狗：守护进程心跳过期就把它拉起来。

    由计划任务每 5 分钟调一次。判定逻辑：
      · 心跳文件不存在            → 启动守护进程
      · 心跳过期且今日名单已投完  → 正常收工，不重启
      · 心跳超过 2 个周期没更新   → 守护进程卡死，重启
      · 心跳正常                  → 什么都不做

    为什么有「不重启」这一条：守护进程把当天名单投完就自己 break 退出
    （daemon.py 的「今日名单已投完，已退出」，为的是释放显存），心跳随之
    停在 stopped。只看心跳年龄的话，跑完的守护进程和卡死的守护进程长得
    一模一样，于是每 15 分钟被拉起一次、起来发现 plan.done 又立刻退出，
    空转刷日志。这里用 daemon 自己写的 logs\plan.done（内容是当天的
    day_key）来区分这两种情况。
#>
param(
    [string]$DaemonTask = "yt2bili-daemon",
    [string]$WorkDir = "F:\yt2bili",
    [int]$StaleMultiplier = 2
)

$ErrorActionPreference = 'Stop'

$hbPath = Join-Path $WorkDir 'logs\heartbeat.json'
$logPath = Join-Path $WorkDir 'logs\watchdog.log'
$planDonePath = Join-Path $WorkDir 'logs\plan.done'

function Get-PlanHour {
    <# 每天的切日时间点，对应 config.yaml 的 plan.hour（默认 04:00）。
       读不到就按 4 点算 —— 猜错最多是半夜多重启一次，不影响白天的判定。 #>
    $h = 4.0
    try {
        $cfgPath = Join-Path $WorkDir 'config.yaml'
        if (Test-Path $cfgPath) {
            $txt = Get-Content $cfgPath -Raw -Encoding UTF8
            # 只看顶层 plan: 段里的 hour:，别误匹配别的段落
            $m = [regex]::Match($txt, '(?ms)^plan:[ \t]*\r?\n(.*?)(?=^\S)')
            if ($m.Success) {
                $hm = [regex]::Match($m.Groups[1].Value,
                                     '(?m)^[ \t]+hour:[ \t]*([0-9]+(?:\.[0-9]+)?)')
                if ($hm.Success) { $h = [double]$hm.Groups[1].Value }
            }
        }
    } catch {}
    return $h
}

function Get-TodayPlanKey {
    <# 复刻 plan.day_key()：切日点之前算前一天。 #>
    $now = Get-Date
    $frac = $now.Hour + $now.Minute / 60.0 + $now.Second / 3600.0
    if ($frac -lt (Get-PlanHour)) { $now = $now.AddDays(-1) }
    return $now.ToString('yyyy-MM-dd')
}

function Test-PlanDoneToday {
    <# plan.done 里存的是「哪一天的名单已经投完」。和今天对得上 = 今天收工了。 #>
    try {
        if (-not (Test-Path $planDonePath)) { return $false }
        $flag = (Get-Content $planDonePath -Raw -Encoding UTF8).Trim()
        if (-not $flag) { return $false }
        return ($flag -eq (Get-TodayPlanKey))
    } catch {
        return $false
    }
}

function Write-WatchdogLog($msg) {
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -Path $logPath -Value $line -Encoding UTF8
}

try {
    $task = Get-ScheduledTask -TaskName $DaemonTask -ErrorAction Stop
} catch {
    Write-WatchdogLog "任务 $DaemonTask 不存在，跳过"
    exit 0
}

$needStart = $false
$reason = ""

if (-not (Test-Path $hbPath)) {
    $needStart = $true
    $reason = "没有心跳文件"
} else {
    try {
        $hb = Get-Content $hbPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $age = (Get-Date) - [DateTimeOffset]::FromUnixTimeSeconds([int64]$hb.updated_at).LocalDateTime
        $limitSec = [Math]::Max(300, [int]$hb.interval_sec * 60 * $StaleMultiplier)
        if ($age.TotalSeconds -gt $limitSec) {
            if (Test-PlanDoneToday) {
                # 守护进程是「投完当天名单就退出」的设计，不是卡死
                Write-WatchdogLog ("今日名单已投完（plan.done），心跳停在「{0}」（{1:N0} 秒前），不重启" -f $hb.state, $age.TotalSeconds)
            } else {
                $needStart = $true
                $reason = ("心跳过期 {0:N0} 秒（上限 {1} 秒）" -f $age.TotalSeconds, $limitSec)
            }
        } else {
            Write-WatchdogLog ("心跳正常（{0:N0} 秒前更新，状态 {1}）" -f $age.TotalSeconds, $hb.state)

            # ── 2026-11-07 加：僵尸主循环检测 ──────────────────────────
            # 心跳线程每 20 秒自己刷新 updated_at，所以「心跳一直很新」
            # 不代表主循环活着 —— 11-07 主循环死了 11 个小时，心跳却一直
            # 是绿的。解毒剂是 daemon 早就在心跳里写着的 cycles 计数：
            # 它每轮（哪怕被闸门拦下的空轮）都会 +1，只有主循环真卡死
            # 才会一直不动。同一数值连续 10 分钟 = 卡死（进程活着但原地
            # 踏步），按现有 needStart 路径重启。
            # 0-4 点是待命时段（active_hours 之外），cycles 本来就不动，
            # 那时候不做这项检查。
            $cycles = 0
            [void][long]::TryParse("$($hb.cycles)", [ref]$cycles)
            if ($hb.state -ne 'stopped' -and (Get-Date).Hour -ge 4) {
                $cyPath = Join-Path $WorkDir 'logs\watchdog_cycles.json'
                $prevCycles = -1
                $prevTs = $null
                if (Test-Path $cyPath) {
                    try {
                        $prev = Get-Content $cyPath -Raw -Encoding UTF8 | ConvertFrom-Json
                        $prevCycles = [long]$prev.cycles
                        $prevTs = [DateTime]$prev.ts
                    } catch {}
                }
                if ($prevCycles -ge 0 -and $cycles -eq $prevCycles -and $prevTs `
                        -and ((Get-Date) - $prevTs).TotalMinutes -ge 10) {
                    $needStart = $true
                    $reason = ("主循环疑似卡死：心跳活着但 cycles 已 {0} 分钟没动（{1}）" -f
                               [Math]::Round(((Get-Date) - $prevTs).TotalMinutes, 0), $hb.state)
                }
                @{cycles = $cycles; ts = (Get-Date).ToString('s')} |
                    ConvertTo-Json | Set-Content -Path $cyPath -Encoding UTF8
            } elseif (Test-Path (Join-Path $WorkDir 'logs\watchdog_cycles.json')) {
                Remove-Item (Join-Path $WorkDir 'logs\watchdog_cycles.json') -ErrorAction SilentlyContinue
            }
        }
    } catch {
        $needStart = $true
        $reason = "心跳文件读不出来"
    }
}

if ($needStart) {
    Write-WatchdogLog "启动守护进程：$reason"
    try {
        # 1) 先写停止标记，让还活着的守护进程优雅退出
        $stopFile = Join-Path $WorkDir 'logs\daemon.stop'
        try {
            Set-Content -Path $stopFile -Value 'stop' -Encoding UTF8 -ErrorAction SilentlyContinue
        } catch {}

        # 2) 停掉计划任务。注意：Stop-ScheduledTask 只杀 exe 那一层，
        #    真正干活的 python 是它的孙子进程，会活下来 —— 所以还要按
        #    心跳里的 pid 把残留进程干掉，否则会变成两个守护进程抢队列。
        if ($task.State -eq 'Running') {
            Stop-ScheduledTask -TaskName $DaemonTask -ErrorAction SilentlyContinue
        }
        if (Test-Path $hbPath) {
            try {
                $hb2 = Get-Content $hbPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $oldPid = [int64]$hb2.pid
                if ($oldPid -gt 0) {
                    $proc = Get-Process -Id $oldPid -ErrorAction SilentlyContinue
                    if ($proc) {
                        Stop-Process -Id $oldPid -Force -ErrorAction SilentlyContinue
                        Write-WatchdogLog "已清理残留守护进程 pid=$oldPid"
                    }
                }
            } catch {}
        }
        Start-Sleep -Seconds 3

        # 3) 重新拉起
        Start-ScheduledTask -TaskName $DaemonTask
        Write-WatchdogLog "已触发 $DaemonTask"

        # 4) 等新实例起来后清掉停止标记，别在目录里留垃圾。
        #    （守护进程按「标记有没有被改写过」判断是否该退出，
        #      所以新实例不会把这个旧标记当成停止指令。）
        Start-Sleep -Seconds 8
        try {
            if (Test-Path $stopFile) {
                Remove-Item -Path $stopFile -Force -ErrorAction SilentlyContinue
                Write-WatchdogLog "已清理停止标记"
            }
        } catch {}
    } catch {
        Write-WatchdogLog "启动失败：$($_.Exception.Message)"
    }
}
