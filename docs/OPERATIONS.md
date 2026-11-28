# 运维手册（OPERATIONS）

> 本文记录 yt2bili「跑起来之后」的全部运作逻辑：每日节奏、各道闸门、故障自愈、
> 告警与巡检、暂停/恢复。代码怎么读看 README，为什么这么设计看 `LESSONS.md`。

## 1. 系统形态

```
YouTube（源）
   │  yt-dlp（走本项目自有的 mihomo 实例，7890）
   ▼
下载 → 转码（h264_nvenc，源已是 H.264 则直接 copy 视频流）
   ▼
元数据：标题汉化 / 简介 / 标签
   │  LLM（opencode zen 网关，OpenAI 兼容）→ 失败回退本地 MarianMT
   │  → 译文再过「垃圾闸」，不合格就保留原文
   ▼
投稿（bilibili-api，dtime 定时发布）
   ▼
合集归档（season/section/episodes）→ 字幕补挂（18:05）→ 清理
```

旁路系统：

| 系统 | 作用 | 失效表现 |
|---|---|---|
| 代理（自有 mihomo, 7890） | YouTube 下载 / HF 下载 | 全流程停摆（投稿本身不需要代理） |
| LLM（zen 网关） | 标题/简介/标签 | 退化成本地直译，垃圾闸兜底 |
| 告警（alerts.jsonl） | 出事留痕 | —— |

## 2. 部署形态：6 个计划任务

全部经 `scripts\install_task.ps1` 安装，启动都走 `.vbs` 包装避免控制台闪窗。

| 任务 | 时刻 | 干什么 |
|---|---|---|
| `yt2bili-daemon` | 每小时 + 手动 | 守护进程主体（见下） |
| `yt2bili-restart` | 03:55 | 新的一天前拉起 daemon |
| `yt2bili-watchdog` | 每 5 分钟 | 进程死了/僵尸了就重启 |
| `yt2bili-selfcheck` | 18:10 | 对账 + 稿件可见性检查 |
| `yt2bili-fixsubs` | 18:05 | 给「已放出但字幕没挂上」的稿件补字幕 |
| `yt2bili-ramp-window` | 03:00 | 投稿窗口渐进前移（日常已空转） |

### 守护进程的每一轮（5 分钟一轮）

```
体检（磁盘/代理/登录）
  ├─ 代理：check_proxy → 端口通还要真跑 yt-dlp 探针
  │         失败 → 换节点 → 重新生成配置 → 再探 → 都不行才放弃本轮
  ├─ 中断恢复 recover_stale（uploading 对账 / 语言过滤）
  ├─ 名单 ensure_plan（04:00 换日生成，配额满为止）
  ├─ 处理队列（并行工作线程，逐条走完流水线）
  ├─ 名单投完 → 为次日备货（发现新候选）
  └─ 退出条件：当天名单投完 + 备货完 → 退出释放显存
```

心跳 `logs/heartbeat.json`：主循环每轮更新 `state/detail/cycles`。
**看门狗判僵尸靠 `cycles` 不靠 `updated_at`** —— 心跳线程活着不代表主循环活着
（2026-11-07 主循环死了 11 小时、心跳一直绿的教训，见 LESSONS #8）。

## 3. 每日时间线

```
03:55  restart 任务拉起 daemon
04:00  换日：生成当天名单（从候选池按配额选）
05:00  开投（每 30 分钟一条，30 分钟间隔是投稿闸硬性要求）
07:30  第一条上线（dtime = 投稿时刻 + 2h，网格对齐 30 分钟档）
09:40  左右投完当天名单 → 备货次日 → daemon 退出
18:05  fixsubs 给刚放出的稿件补字幕
18:10  selfcheck 对账 + 可见性检查
```

投稿配额（config `plan.size` / `sections.rules[].daily_limit`）：

```
plan.size = 10 = 二次元游戏 5 + 二次元动漫 5
（战锤/暴雪/高达三档 enabled: false）
```

- `fill_gap: false`：某档候选不够就当天少排，不借别档的额度
- 候选保质期 `candidate_max_age_days: 3`：隔了 3 天的热度就不值得投了
- 候选池上限 `backlog_per_section: 16`，**当天配额投满后仍按次日量备货**
  （曾经「投满即停发现」导致池子饿死，见 LESSONS #11）

## 4. 频控体系（B 站 137022）

B 站对投稿频率非常敏感。这套防线从宽到严：

1. **投稿闸**：两次投稿间隔 ≥ `upload.min_interval_minutes`（30 分钟），
   进程内全局锁 + 时间戳；**重启后从账本补回上次投稿时间**
   （`pipeline.seed_last_submit`，否则重启后立刻连投必撞）
2. **dtime 网格**：定时发布按 30 分钟网格排，提前量 = 2 小时 + 3 分钟缓冲
   （B 站要求 ≥2h，卡边会被 21173 拒）
3. **滚动上限**：`rolling_24h_limit` 48 条
4. **撞墙退避**：撞 137022 → 惩罚文件 `logs/rate_limit.penalty`（指数退避，
   1800s×2^(n-1)，封顶 8h），且窗口外不重试
5. **两撞收工**：同一天撞两次 → 当天弃稿收工（`rate_limit_stop` 告警）
6. **惩罚落账在投稿锁内**：否则几毫秒空窗会让惩罚跳两级（LESSONS #2）

## 5. 告警体系

所有告警落 `logs/alerts.jsonl`（一行一条 JSON），不依赖 webhook。

| 事件 | 含义 | 冷却 |
|---|---|---|
| `publish_fail` | 投稿失败（含原因） | 30 分钟 |
| `proxy_fail` / `login_fail` | 代理/登录不可用 | **2 小时**（同因持续类） |
| `rate_limit` / `rate_limit_stop` | 撞频控 / 当天收工 | **2 小时** |
| `selfcheck` | 自检发现的问题 | 按内容去重 |

冷却时长可配：`notify.dedupe_minutes` / `dedupe_minutes_persistent`。
原则：**同因持续类**（一次故障每轮都触发）放长冷却，第一条必记、后续不刷屏。

## 6. 自检（每天 18:10）

`scripts/selfcheck.py --days 2` 做两件事：

1. **对账**：当天名单投出数 vs 账本行数，人工投稿也要对上
2. **可见性**：最近 2 天的稿件逐个查 view API
   - `62003`（审核过待发布）跳过
   - `62002` + 投稿不到 2 小时跳过（审核中）
   - **档位还没到的根本不查**（刚投稿时查必报"不可见"）
   - 真被删的（-404 持续 / 62002 持续）→ 报问题 + 写告警
   - 处置：账本标 `deleted` 是允许的小修；申诉/删稿要人来

## 7. 代理自愈链

`daemon.check_proxy()` 的完整阶梯（每级失败才降级）：

```
1. 端口通吗？（7890 有监听）
2. 真跑一次 yt-dlp 探针（端口通 ≠ 能用：出口 IP 可能被 YouTube 判机器人）
3. 不通 → 换节点（上次的 → 全量延迟扫描 → 逐个 yt-dlp 探针）
4. 全灭 → refresh_config：从 Clash Verge 的合并配置重新抽取节点，
   重新生成自有配置（hosts 留空、节点域名走 UDP DNS）→ 热加载 → 再扫
5. 还不行 → 本轮放弃（degraded），下一轮再来
```

配置生成规则（`proxy_conf.py`，两个血泪教训固化在这里）：
- **不把入口域名钉成 IP**（服务商换入口 = 全体超时）
- **不把节点域名指向 DoH**（DoH 要过代理，鸡生蛋）

## 8. LLM 编排（标题/简介/标签）

主力：opencode zen（`https://opencode.ai/zen/go/v1`，OpenAI 兼容）。
两个非标准点：
- 必须**走代理**（国内直连被墙）
- 必须带 `x-opencode-session` 头（任意值），否则 400 MissingSessionID

失败链路：

```
LLM 挂（429 额度 / 402 余额 / 网络）
  → 本地 MarianMT（en→zh；带假名的日文直接跳过——本地模型翻日文会瞎翻）
  → 译文过「垃圾闸」_bad_translation（单字重复/标点堆砌/问号过多/中文占比过低）
  → 不合格就保留原文标题；简介退模板；标签退固定 2 个
```

切换供应商只需改 `localize.llm` 四行（base_url/api_key/model/proxies），
旧配置备份见 `config.yaml.bak-*`（本仓库不含，见 .gitignore）。

## 9. 字幕链路（当前停用）

2026-11-07 起字幕链路整体停用（`localize.transcribe: false`）：
B 站有自己的 AI 字幕（含翻译），自产字幕的边际收益抵不过
每天 20 条视频 ×几千段的转写+翻译开销。

停用≠删除：整条链路（Whisper → 翻译 → 上传字幕轨）代码都在，
改回 `true` 即恢复。补挂机制仍活着：投稿时字幕失败会暂存到
`subtitles/<bvid>.json`，18:05 的 `fix_subtitles.py` 在稿件放出后补挂。

## 10. 内容安全（版权）

被版权方删稿是常态，防护分三层（`filters.py` / `official.py`）：

1. **官方频道黑名单**：内置名单（mihoyo/胡桃/东宝等）+ 用户附加名单
2. **官方物料标题识别**：`官方+预告/PV`、`预告片`、`WEB予告`、`予告編`、
   `本編映像`、`ノンクレジット`、`期間限定配信` 等；
   但带「解析/解说/反应/reaction」的二次创作放行
3. **测试服/BETA 过滤**：`测试服/内测/beta/ベータ/テストサーバー` 等
   （米哈游对测试服泄露查得最紧，5 天被删 4 条全是它，2026-11-17 启用）

被删稿件处置：view API `code=-404` 持续 / `62002` 超过 2 小时 →
账本标 `deleted` + `deleted_note`，自检不再报。

## 11. 暂停 / 恢复 runbook

暂停（长期停运）：

1. daemon 自然收工后（或写 `logs/daemon.stop` 等它退）
2. 6 个计划任务全部 `Disable-ScheduledTask`
3. 删每日巡检提醒
4. 写暂停记录（模板见 `docs/PAUSED-2026-11-18.md`）

恢复：

1. 先验证外部依赖（LLM 额度/代理/登录态）
2. 6 个任务 `Enable-ScheduledTask`
3. 重建巡检提醒
4. **手动跑一条验证标题质量**再放开日常
5. 注意：候选池里的旧候选大概率已过期（3 天保质期），恢复后靠正常备货补

## 12. 日常巡检清单（每天 08:10，AI 代办版）

```
1. alerts.jsonl 近 24h（有告警优先讲）
2. health_status.json（对账 + 可见性，昨天的算新）
3. heartbeat state/cycles + 有无 yt2bili 进程
4. rate_limit.penalty level、daily_plan 待投数
5. 候选池 ≥10（游戏 5 + 动漫 5）？不够就报（可手动补发现）
6. 日志尾部：137022 / 登录失败 / 代理失败 / 异常堆栈
可直接修：A 拉起 daemon；B 清历史 stop；C 僵尸重启；D 告警文件轮转；
E 清残留 work；F 补跑自检；G 手动补候选池
绝不碰：137022 惩罚/配置、登录与代理（贴现象让人来）、配置取舍、删稿申诉
正常时只回一行。
```
