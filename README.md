# yt2bili

> **当前状态（2026-11-29）：冻结中。**
> 标题汉化用的 LLM 月度额度耗尽（11-18），按用户要求无限期暂停搬运。
> 暂停原因与恢复步骤见 [docs/PAUSED-2026-11-18.md](docs/PAUSED-2026-11-18.md)；
> 这一个月的运维经验沉淀在 [docs/OPERATIONS.md](docs/OPERATIONS.md) 与
> [docs/LESSONS.md](docs/LESSONS.md)。

**YouTube → 本地化 → B站投稿 → 清除本地文件**，一条命令跑完。

```
订阅频道 ──RSS发现──▶ 下载 ──转码──▶ 转写+翻译 ──▶ 标题汉化+简介+标签 ──▶ 投稿+字幕轨 ──▶ 清理
   ▲                                                                                 │
   └──────────────────── state.db 断点续跑 ←───────────────────────────────────────────┘
```

三种用法，按你的习惯挑：

| 方式 | 入口 | 适合 |
|---|---|---|
| **Web 控制台** | 双击 `dist\yt2bili-ui\yt2bili-ui.exe` | 日常用，可视化配频道、看进度、点按钮触发 |
| **命令行** | `yt2bili.cmd <命令>` | 脚本化、排查问题 |
| **守护进程** | `yt2bili daemon` / 计划任务 | **24 小时无人值守**，自动发现热点并投稿 |

---

## 它到底做了什么

| 阶段 | 干什么 | 关键点 |
|---|---|---|
| **发现** | 轮询订阅频道的 YouTube RSS，捞新视频 | 按 `channel_id` 去重，已处理的不会重复 |
| **下载** | yt-dlp 拉视频+封面+元信息 | 自动规避 YouTube 机器人验证（换节点） |
| **转码** | AV1/VP9/Opus → **H.264 + AAC** | B站硬性要求；源已经是 H.264+AAC 就只换容器不重编 |
| **转写** | Whisper large-v3-turbo，GPU 本地跑 | 带时间戳，切段对齐 |
| **翻译** | 英文 → 简体中文 | 本地 MarianMT（零配置）或 LLM（配置 Key 自动启用） |
| **字幕清洗** | 去重复幻觉、按词切分、约束时长 | 中文用 jieba 分词，不会把词切烂 |
| **标题汉化** | 英文标题改写成中文标题 | 有 LLM 用 LLM；没有就退回本地 MarianMT 直译 |
| **智能简介** | 拿**已经翻好的中文字幕**当素材写中文简介 | 一句话概括 + 3~5 条要点，不编造字幕里没有的信息 |
| **智能标签** | 按中文标题 + 字幕 + 频道名推荐具体标签 | 作品名翻成通行中文译名，去掉互相包含的重复标签 |
| **投稿** | bilibili-api 上传 + 提交稿件 + 传字幕轨 | 封面优先用 YouTube 官方缩略图；失败自动重试 |
| **清理** | 投稿成功后删掉本地视频/音频/字幕/封面 | 只留一份 `published.jsonl` 记录 |

> ⚠️ **一个反直觉的事实**：Whisper 自带的 `task=translate` **只能译成英文**，产不出中文。
> 所以「本地英译中」不是靠 Whisper，而是外挂了 MarianMT（`opus-mt-en-zh`）。
> 配了 LLM Key 时，LLM 直接吃英文原文出中文，质量比 Marian 直译好得多。

### 容错设计

| 场景 | 行为 |
|---|---|
| 下载/上传/转写失败 | 标 `failed`，下次 `run` **自动重试**（默认最多 3 次，超了才放弃） |
| 上传中断 | 分片失败时服务端不会生成稿件，所以整体重试是安全的（默认重试 3 次，带退避） |
| 服务端已收到稿件但响应丢了 | 投稿前查已投稿列表，命中同源链接就跳过，不重复投稿 |
| 源视频已经是 H.264+AAC | 只 remux 不重编（20 分钟 1080p 能省 10 分钟以上） |
| 缩略图做封面失败 | 自动退回抽帧，不影响投稿 |
| Whisper 吐出重复幻觉 | 字幕清洗阶段丢掉与前一条相同的段 |
| LLM 返回 529「集群负载高」 | 属于临时过载，自动退避重试（10s / 20s），仍失败才放弃 |
| 进度中枢并发更新 | 用可重入锁，**不会**因为自己调自己而死锁 |
| 字幕时间戳超出视频长度 | Whisper 会漂移（150 秒的片子可能产出 180 秒的字幕），B站会**整条拒收**（79014）—— 生成时和上传前各裁一次 |
| 单条字幕过长（Whisper 幻觉死循环） | 实测 B站**单条**上限在 200~500 字之间，超了也是整份拒收 —— 超长的硬截断到 100 字 |
| 视频处理到一半进程被杀 | 启动时自动把卡在 downloading/uploading 的放回队列（工作目录里的文件还在，能接着做） |
| 同一个视频被投了两次 | 三道防线：① 本地记过 bvid 就直接跳过；② 查 B 站同源稿件（用创作中心接口，**不要用 `x/space/arc/search`，它一直返回 -799 限流**）；③ 源链接必须放在简介**前 255 字**内（B 站只给这么多，链接在后面会被切掉） |
| 某个视频失败 | 守护进程会自动重试（上限 `retry.max_attempts`），不用人工再点一遍 |

---

## 快速开始

```powershell
# 1. 自检（检查 ffmpeg / yt-dlp / 代理 / 模型 / 登录态）
D:\yt2bili\yt2bili.cmd doctor

# 2. B站扫码登录（只需要一次）
D:\yt2bili\yt2bili.cmd login

# 3. 配好订阅频道（或者直接用 Web 控制台配）
notepad D:\yt2bili\config.yaml

# 4. 跑！
D:\yt2bili\yt2bili.cmd run
```

首次 `run` 会自动完成：拉起代理 → 挑可用节点 → 发现新视频 → 下载 → 转码 →
转写 → 翻译 → 上传 → 投字幕 → 清理。

---

## 方式一：Web 控制台（推荐日常使用）

```powershell
D:\yt2bili\yt2bili.cmd ui --open     # 启动并自动开浏览器
```

或直接双击 `D:\yt2bili\dist\yt2bili-ui\yt2bili-ui.exe`（无黑框窗口）。

控制台只监听 `127.0.0.1`，不对外网开放。页面提供：

- **状态卡** —— B站登录状态、代理节点、本地化依赖是否就绪、待处理数量、运行中任务数
- **实时进度** —— 每个任务一条进度条：当前阶段、百分比、阶段链（下载→转码→转写→翻译→标题简介→封面→投稿→字幕→合集→清理）、
  详情文字、已耗时。有任务在跑时标题旁有绿色呼吸灯
- **智能采集（自然语言）** —— 用一句话描述你想要什么视频，自动解析出时间窗、播放量、
  数量上限，检索出列表给你看，确认后才进队列
- **快捷操作** —— 立即运行一轮 / 只发现新视频 / 清理本地文件 / 扫描可用节点 / 扫码登录
- **单链接处理** —— 填个 YouTube 链接直接处理，带「仅本地处理」开关
  （跑完整的下载/转码/转写/翻译/字幕流程，但**不投稿**、本地文件也保留，适合先看效果）
- **订阅频道** —— 可视化增删改，改完直接写回 `config.yaml`（保留注释，改前自动备份 `.bak`）
- **规避规则** —— 不想碰的创作者（频道 ID / @handle / 名字）和特别话题（标题 / 简介 / 正则），
  在页面上填逗号分隔的列表即可，同样直接写回 `config.yaml`
- **标题汉化 / 智能简介 / 智能标签** —— 投稿前自动把英文标题改成中文，按中文字幕写简介，
  并推荐几个具体的中文标签
- **合集（自动归档）** —— 投稿后按内容自动归类：炉石进「炉石」合集、高达进「拼装模型」合集、
  关键词源抓来的热点进「热点」合集
- **投稿设置** —— 启用投稿、分区、字幕语言与署名、版权类型、来源、标签、标题/简介模板、
  动态文案、封面比例与抽帧秒数、上传重试次数、关闭弹幕/评论
- **本地化设置** —— 源语言、翻译模式、LLM 的 key / base_url / 模型
- **处理进度** —— 每条视频的状态、字幕条数、翻译链路、BVID 链接（5 秒自动刷新）
- **投稿记录** —— 历史投稿，可点开 B 站链接和源链接
- **运行日志** —— 实时看后端在干什么

扫码登录直接在页面上完成：点「B站扫码登录」→ 页面显示二维码 → App 扫完点确认 → 自动落盘凭据。

---

## 方式二：命令行

一共有 17 个命令，按用途分四组：

| 用途 | 命令 |
|---|---|
| **跑流程** | `run`（发现 + 处理投稿）、`discover`（只发现）、`process <id>`、`process-url <url>`、`subtitle <id>`（只补字幕） |
| **无人值守** | `daemon`（常驻守护）、`watch`（前台定时循环）、`health`（体检）、`sources`（预览各源） |
| **诊断** | `doctor`（环境自检）、`status`（处理状态）、`tids`（B站分区表）、`proxy --sweep`（扫描可用节点） |
| **配置与清理** | `login`（扫码登录）、`ui`（Web 控制台）、`clean`（清理本地文件） |

每条命令的完整参数见 [命令](#命令)。

任何命令都能临时改配置，不用动 `config.yaml`：

```powershell
yt2bili run --set upload.tid=188 --set upload.enabled=false
```

---

## 打包成 exe

### 打包

```powershell
D:\yt2bili\.venv\Scripts\python.exe D:\yt2bili\scripts\build_exe.py
```

产出：

| 文件 | 大小 | 说明 |
|---|---|---|
| `dist\yt2bili\yt2bili.exe` | ~12 MB | 命令行版 |
| `dist\yt2bili-ui\yt2bili-ui.exe` | ~7 MB | 图形版，双击开 Web 控制台 |

**为什么这么小**：torch / transformers 有几个 GB，没打进 exe。exe 启动时会自动
找到带 torch 的外部 Python（`D:\yt2bili\.venv` 或 `D:\Python312`）并转交执行。
找不到就自动降级——除本地化外的功能照常可用。

> ⚠️ 冻结进程里**绝对不能** `import torch`（PyInstaller 打包的 torch 在进程内
> import 会卡死在 nvidia/cudnn DLL 加载上），所以这里一律走「转交执行」。

### 装成计划任务（无人值守）

```powershell
# 默认每 30 分钟一轮
powershell -ExecutionPolicy Bypass -File D:\yt2bili\scripts\install_task.ps1

# 改频率（参数叫 -Interval，不是 -Minutes）
powershell -ExecutionPolicy Bypass -File D:\yt2bili\scripts\install_task.ps1 -Interval 15
```

装的是**常驻守护进程**（`yt2bili.exe daemon --interval 30`）+ 一个看门狗，
不是「跑一轮就退出」的 `run`。细节和故障排查见 [24 小时无人值守](#24-小时无人值守)。

```powershell
# 查看
Get-ScheduledTask -TaskName yt2bili-daemon,yt2bili-watchdog | Get-ScheduledTaskInfo
# 立即试跑
Start-ScheduledTask -TaskName yt2bili-daemon
# 卸载
powershell -ExecutionPolicy Bypass -File D:\yt2bili\scripts\uninstall_task.ps1
```

---

## 配置

全部在 `D:\yt2bili\config.yaml`，改这一个文件就够了。

### 订阅频道

```yaml
channels:
  - name: "频道中文名"
    id: "@handle"        # 或 UC 开头的频道 ID，或频道主页 URL
    enabled: true
    max_items: 3        # 每次最多处理几个新视频
    skip_keywords: []   # 标题命中就跳过
```

`id` 支持三种写法：`@handle`、`UCxxxxxxxxxxxxxxxxxxxxxx`、完整频道 URL——都会自动解析成频道 ID。

### 智能采集（自然语言）

用一句话说清楚你想要什么，程序自动解析成检索条件，先给你一份列表看，
**你确认之后**才进队列，再由流水线下载 → 本地化 → 投稿。

```powershell
yt2bili smart "10天内的所有播放量超过1K的高达相关视频视频，上限20个"
yt2bili smart "最近一周播放量过万的 Python 教程" --dry-run   # 只看不加
yt2bili smart "不要广告的炉石传说实况，最多5条" --yes       # 跳过确认
```

解析分两层：

| 部分 | 怎么解析 | 例子 |
|---|---|---|
| 时间窗 | 规则 | 「10天内」→10 天、「最近一周」→7 天、「最近三个月」→90 天、「last 3 days」→3 天 |
| 播放量 | 规则 | 「超过1K」→1000、「1万以上」→10000、「over 5k views」→5000 |
| 数量上限 | 规则 | 「上限20个」→20、「最多5条」→5、「top 10」→10 |
| 时长 | 规则 | 「十分钟以上」→600 秒、「半小时以内」→1800 秒 |
| 排除词 | 规则 | 「不要广告」→ 跳过含「广告」的 |
| 主题 | **LLM** | 「高达」→ 主题 `高达`，检索词 `Gundam` |

> 数字条件走规则不让模型发挥 —— 「超过1K」必须是 1000，不能是模型拍脑袋的 10000。
> 主题交给 LLM 理解，顺手翻成英文：YouTube 的英文检索结果明显更多更准。

Web 控制台里也有「智能采集」卡片：填一句话 → 「解析并预览」→ 看列表 → 「确认采集」。

#### 抓取是怎么做的（有个 YouTube 的坑）

```
用户描述
  → 规则解析数字条件 + LLM 解析主题
  → YouTube 搜索（服务端只给粗筛）
  → 分批并行拉每个候选的上传日期（客户端精确过滤）
  → 播放量 / 时间窗 / 规避规则逐条过滤
  → 按播放量降序取前 N 条
```

⚠️ **YouTube 搜索的「上传日期」和「按播放量排序」是同一个下拉框，两者互斥**。
`sp=日期+排序` 的组合会让日期条件**直接失效**，实测会混进 2019 年的老视频。
所以：

- **有时间窗** → 只用日期过滤，服务端返回的是**最新的**一批，客户端再精确筛天数
- **没时间窗** → 只用播放量排序

还有一个坑：**YouTube 视频 ID 可能以 `-` 开头**（比如 `-Dm-7u930DI`）。
裸着传给 yt-dlp 会被当成命令行选项，整条命令直接报错退出，
结果这一批的上传日期全丢 —— 日期过滤形同虚设，还不报错。
所以传的时候一律用完整 URL。

### 规避规则（创作者 / 特别话题）

不想碰的创作者、不想碰的话题，列进黑名单就行。**两个阶段都会拦**：

- **发现阶段** —— 命中的视频根本不进队列，标题都不会入库
- **处理阶段** —— 队列里早就躺着的、手动 `process-url` 的，在**下载之前**就拦下来
  （白下 67MB 再扔掉太亏）

```yaml
filters:
  # 创作者黑名单：频道 ID（UC 开头 24 位）或 @handle 精确匹配；
  # 直接写频道名字则按「名字包含」匹配
  blocked_channels:
    - "UCAfjft9lL5fMFf6PEUfksPg"
    - "@zhongwenze"
    - "某个营销号"
  # 创作者名字关键字（包含即命中）
  blocked_creators:
    - "垃圾营销号"
  # 特别话题：标题关键字（包含即命中）
  blocked_topics:
    - "sponsored"
    - "广告"
  # 特别话题：简介关键字（包含即命中）
  blocked_descriptions:
    - "affiliate link"
  # 高级：正则，同时匹配标题和简介
  blocked_patterns:
    - "patreon|赞助"
```

| 规则 | 匹配什么 |
|---|---|
| `blocked_channels` | 写成 `UC...` 或 `@handle` → 精确匹配；写频道名 → 按名字包含匹配 |
| `blocked_creators` | 创作者名字包含即命中 |
| `blocked_topics` | 标题包含即命中 |
| `blocked_descriptions` | 简介包含即命中（需要联网探一次元数据） |
| `blocked_patterns` | 正则，标题和简介一起匹配 |

匹配统一**忽略大小写**，全角半角算一样（`ＡＩ 工具` 能命中 `AI 工具`），
多余的空格和零宽字符也会被归一化。规则写错了（非法正则）只会跳过那条规则，
不会让整个流程崩掉。

命中后这条视频状态记为 `skipped`，写进 `state.db`，以后不会重复处理。
手动处理时想强过规则，加 `--force`：

```powershell
yt2bili process <video_id> --force
yt2bili process-url <url> --force
```

### 合集（投稿后自动归档）

按视频内容自动把稿件放进对应合集 —— 炉石/守望进「暴雪相关」，高达相关进「高达与拼装模型」，
原神星铁进「二次元游戏相关」，动漫进「动漫相关」，战锤进「战锤」。

```yaml
collections:
  enabled: true
  auto_create: false       # 名字对不上时不要自动建（配额已满 + 容易建重复）
  match_desc: false        # 是否也用简介参与匹配
  rules:
    - name: "暴雪相关"
      sections: ["暴雪的炉石和OW"]      # 栏目直通，不看标题
      match: ["炉石", "hearthstone", "守望先锋", "overwatch", "暴雪"]
    - name: "二次元游戏相关"
      sections: ["二次元游戏"]
      match: ["原神", "genshin", "星穹铁道", "arc", "明日方舟"]
```

| 规则字段 | 含义 |
|---|---|
| `name` | 合集名，**必须和 B 站创作中心里的合集标题一字不差**（只忽略大小写/首尾空格） |
| `sections` | 采集栏目名，命中就直通（最强信号，推荐写） |
| `match` | 匹配词，命中**中文标题**或**智能标签**即算（忽略大小写） |
| `source_contains` | 匹配词，命中**来源标记**即算（`关键词:xxx` = 关键词源） |

规则按顺序取**第一条**命中的，所以具体主题要写在前面、宽泛的写在后面。
栏目名是人工策展的分类，比标题关键词可靠 —— 标题里没写「战锤」「高达」的视频
（比如 `I spent 350 hours and painted my best ever miniature`）靠 `sections` 也能正确归档。

合集也会记进投稿记录（`published.jsonl` 的 `collection` 字段）。

**手动管理合集**：

```powershell
yt2bili collections                                   # 列出线上合集（改名前先跑这个对名字）
yt2bili collections --create "暴雪相关" --cover F:\yt2bili\cover.jpg
yt2bili collections --add BV1xxx --to "暴雪相关"        # 把已发的稿件加进合集
```

> ⚠️ `name` 对不上线上标题时，程序会去**新建**合集；而账号的新建配额早就满了
> （`20082 您创建的合集个数太多了`），结果是每条视频白传一张封面再失败一次。
> 所以命名改了之后，务必回来改 `config.yaml`，并且保持 `auto_create: false`。
> 另外**创建合集要过人工审核**（审核中对外不可见），但**往已有合集里加视频不触发审核**，
> 视频立刻可见。合集建议在创作中心手动建好，程序只负责往里加。

> `channels.skip_keywords` 和 `sources.keywords[].skip_keywords` 是**按源**的标题过滤，
> `filters` 是**全局**的黑名单，两者同时生效。

### 标题汉化 / 智能简介 / 智能标签

投稿前自动把英文标题改成中文标题，根据**已经翻好的中文字幕**写一段中文简介，
再按「中文标题 + 字幕 + 频道名」推荐几个**具体**的中文标签。
结果缓存在 `state.db` 的 meta 里，投稿失败重试不会重复调 LLM。

```yaml
metadata:
  enabled: true
  title: true              # 标题汉化
  description: true        # 智能简介（拿中文字幕当素材）
  tags: true               # 智能标签
  tag_count: 8             # 智能标签推荐几个
  max_desc_chars: 500      # 简介最长字数
  local_fallback: true     # 没配 LLM 时，标题退回本地 MarianMT 直译

upload:
  tags: ["科技", "科普", "搬运"]   # 固定标签
  smart_tag_keep_static: true      # true = 固定 + 智能；false = 只用智能
```

实测效果（真实 API）：

```
原：These Are the Best AI Tools in 2026      →  2026年最佳AI工具盘点
原：iPhone Duo Launch Review: The Two Screens →  iPhone Duo 发布评测：双屏体验
```

简介长这样（一句话概括 + 要点，全部来自字幕，不编造）：

```
梳理在个人电脑上本地运行大模型时，显卡、内存、散热与硬盘等关键硬件要求。

- 显存是本地运行大模型的第一道门槛，1080P 显卡更适合运行小模型……
- 内存会在模型加载时先被占用，内存不足可能导致流程直接卡在加载阶段。
- 散热会影响持续性能，笔记本满载运行十几分钟后可能降频……
```

模板变量多了一个 `{summary}`：

| 变量 | 含义 |
|---|---|
| `{title}` | 优先是**汉化后的中文标题**，没生成就退回原标题 |
| `{title_zh}` | 同上 |
| `{title_orig}` | 原标题 |
| `{summary}` | 智能生成的中文简介（没有就留空） |
| `{desc}` | 原视频简介（自动去掉 YouTube 附带的「相关视频链接」行） |

默认简介模板已经接上了 `{summary}`：

```yaml
desc_template: "{title}\n\n{summary}\n\n{channel} {url}\n\n{desc}"
```

> 智能简介**必须有 LLM**（要靠模型总结字幕）。没配 Key 时标题还能用本地模型直译，
> 简介会留空 —— 模板里的 `{summary}` 那段自动消失，不会留空行。

#### 智能标签实测

拿 YouTube 搜索「hearthstone」的前 10 条视频跑一遍（`scripts/live_smart_tags.py`），
标签按「作品名 / 版本 / 职业流派 / 角色卡牌 / 玩法类型 / 主播名」这些维度推荐：

| 视频 | 中文标题 | 智能标签 |
|---|---|---|
| Knights of the Frozen Throne Trailer | Hearthstone：冰封王座骑士预告片 | 炉石传说、冰封王座、死亡骑士、骑士预告片、资料片预告、卡牌对战、骑士卡牌 |
| 2014 World Champ Returns After 5 Year Break | 2014炉石世界冠军时隔5年复出 | 炉石传说、Firebat、世界冠军、2014、复出、卡牌对战、炉石主播、竞技赛 |
| Soundtrack OST - Full Themes | 炉石传说游戏原声带 OST 完整合集 | 炉石传说、游戏原声、原声带合集、纯音乐、电子配乐、奇幻音乐、游戏音乐 |
| Can I Get Legend Being Free 2 Play? | 免费玩家能上传说吗？第一期 | 炉石传说、免费玩家、传说分段、天梯上分、卡组攻略、对战实况、第一期、Rarran |

几个做了的事：

- **英文作品名翻成通行中文译名**（Hearthstone → 炉石传说），不中英混着给
- **不要互相包含的重复标签**（给了「炉石传说」就不再给「炉石传说动画」）
- **数量不够会再要一轮**，并把已有标签告诉模型避免重复
- **超长标签在词边界截断**（`Tolarian Community College` → `Tolarian Community`，
  不会砍成 `TolarianCommunityCol`）
- 和固定标签合并去重，**按 B 站 10 个标签上限截断**，固定标签排在前面保底

### 字幕与本地化

```yaml
localize:
  engine: "transformers"        # transformers | faster-whisper
  model: "openai/whisper-large-v3-turbo"
  device: "cuda"                # cuda | cpu
  language: "en"                # 源语言，null = 自动检测
  local_model: "Helsinki-NLP/opus-mt-en-zh"   # 本地英译中模型

  # 字幕清洗
  subtitle_max_chars: 36        # 单条字幕最多几个字，超了按词边界切
  subtitle_min_duration: 0.8    # 单条字幕最短显示秒数
  subtitle_max_duration: 8.0    # 单条字幕最长显示秒数
  subtitle_min_display: 2.5     # 短于这个秒数就尝试和下一条合并（避免 1 秒一闪）

  llm:
    enabled: true
    base_url: "https://api.minimaxi.com/v1"
    api_key: ""                 # ← 填上就自动切到 LLM 链路
    model: "MiniMax-M3"
    mode: "translate"           # translate = LLM 直接译；refine = 本地先译再让 LLM 润色
    batch_lines: 15             # 实测 M3 关思考时 15 最稳，25 会漏条目
    timeout: 300                # 模型思考+输出，60s 会超时
    max_tokens: 12000           # 思考 token 也算在里面，太小会把 JSON 截断
    retries: 2
```

**没填 `api_key`** → 本地 MarianMT 翻译，零成本零配置，但**不认识专有名词**
（实测把 Warhammer 40K 译成「沃汉默」、Blood Angels 译成「运动会的…」）。
**填了 `api_key`** → 自动切 LLM 链路，专有名词和数字符号都能正确保留。

LLM 接口按 OpenAI 兼容格式实现，MiniMax / OpenAI / DeepSeek / 本地 vLLM 都能接。

### 字幕质量是怎么保证的

Whisper 自带的 `task=translate` **只能译成英文**，所以英译中必须外挂翻译模型。
整条链路上有 6 道处理（实测 33 分钟视频从 857 条碎片字幕优化到 575 条）：

1. **翻译前合并** —— Whisper 在快语速内容上会把句子切碎，先并成完整句子再译，
   LLM 才能给出自然断行（"Christmas Battle Forces" 不会被拆开）
2. **LLM 翻译** —— 批次 15 条，条目数必须严格对齐
3. **批次二分重试** —— 某批对不上就自动拆成两半重来，绝不整批退回英文
4. **去重复幻觉** —— Whisper 在静音/音乐段会复读同一句，丢掉
5. **时长感知切分** —— 时长不够的段落不切，宁可折成两行也不切成两条一闪一闪
6. **英文词组保护** —— 不允许从英文词组中间断开

### 缓存：调字幕不用重跑

| 文件 | 内容 | 重跑时 |
|---|---|---|
| `transcript.json` | Whisper 英文转写 | 直接复用，跳过 GPU 推理 |
| `translated.json` | LLM 译文 | 直接复用，**零 API 调用** |

```powershell
# 只重做字幕（转写+译文都走缓存，1 秒完成）
yt2bili process <video_id> --resub

# 给已投稿的稿件补传字幕（视频不动）
yt2bili subtitle <video_id>
```

### 下载与转码

```yaml
download:
  ffmpeg_dir: "D:\\ffmpeg\\bin"
  format: "bv*[height<=1080]+ba/b[height<=1080]/best"
  max_height: 1080
  transcode:
    enabled: true
    encoder: "h264_nvenc"     # h264_nvenc（GPU，快）| libx264（兼容性最好）
    crf: 20
    preset: "p5"
    audio_bitrate: "192k"
```

**源已经是 H.264 + AAC 且分辨率不超限时，系统会自动跳过重编码只换容器**，
省掉一整遍编码。可以用 `yt2bili doctor` 确认环境。

### 重试

```yaml
retry:
  retry_failed: true     # 之前失败的视频，下次 run 自动重试
  max_attempts: 3        # 最多重试几次，超过就放弃
```

### 投稿

```yaml
upload:
  enabled: true
  tid: 21                 # 分区 id，用 `yt2bili tids` 看全表
  copyright: 2            # 1=自制 2=转载
  source: "转载自 YouTube"
  tags: ["科技", "科普", "搬运"]
  title_template: "{title}"
  desc_template: "{title}\n\n{channel} {url}\n\n{desc}"
  subtitle_lan: "zh"        # B站实测可用：zh 简体 / zh-Hant 繁体 / en 英语
  #                ⚠️ zh-Hans 是非法值，会报 79011「不合法的语言」
  cover_from_second: 3    # 缩略图不可用时的抽帧兜底位置
  cover_ratio: "16:10"    # 封面比例
  upload_retries: 3       # 上传失败重试次数
  # 投稿同时发布的动态文案（留空则不发动态）
  dynamic: ""
  # 禁止他人转载（仅对「自制」有效）
  no_reprint: 0
  # 开启充电面板
  open_elec: 0
```

模板变量：`{title}` `{channel}` `{url}` `{desc}` `{duration}`。

标题会自动清洗：去话题标签 `#`、合并空白、去控制字符、截到 80 字。

以上选项**都能在 Web 控制台里直接改**（投稿设置那一栏），不用动文件。

### 运行时

```yaml
runtime:
  # 指定带 torch 的 Python 环境（打包成 exe 后用来找依赖）
  python_home: "D:\\Python312"
```

### 清理

```yaml
cleanup:
  enabled: true
  delete_video: true
  delete_audio: true
  delete_subtitle: true
  delete_cover: true
  delete_workdir: true
  keep_manifest: true       # 留一份投稿记录
  manifest: "D:\\yt2bili\\published.jsonl"
```

---

## 命令

全部 18 个命令（`yt2bili <命令> --help` 看详细说明）：

| 命令 | 作用 |
|---|---|
| `run [--limit N]` | 全流程：发现新视频并处理投稿（有每日名单时只投名单里的） |
| `plan` | 查看今天的投稿名单和每条的状态（待投 / 已投 / 作废） |
| `discover` | 只从订阅频道发现新视频，不处理 |
| `process <video_id> [--resub]` | 处理指定视频（`--resub` 只重做字幕） |
| `process-url <url> [--channel 名字] [--force] [--resub]` | 直接处理一个 YouTube 链接 |
| `subtitle <video_id>` | 只重做字幕并补传到已投稿的稿件（视频不动） |
| `daemon [--interval 30] [--limit N] [--once] [--min-free-gb 5]` | 常驻守护进程：定时发现 + 处理 + 自愈 |
| `watch [--interval 30] [--limit N]` | 前台定时循环（Ctrl+C 退出） |
| `health` | 体检：代理 / 登录 / 模型 / 磁盘 / 心跳 |
| `sources [--fetch]` | 预览各源会抓到什么（`--fetch` 才真的去抓） |
| `smart "<描述>"` | 智能采集：用自然语言描述需求 → 出视频列表 → 确认后入队 |
| `collections` | 合集管理：列出 / 创建 / 把稿件加进合集 |
| `doctor` | 环境自检（ffmpeg / yt-dlp / 代理 / 模型 / 登录态） |
| `status [--limit 20]` | 查看各视频处理状态 |
| `tids` | 列出 B站全部分区 |
| `proxy [--sweep] [--video URL]` | 代理管理；`--sweep` 扫描能真跑通 yt-dlp 的节点 |
| `login [--force]` | B站扫码登录 |
| `ui [--host 127.0.0.1] [--port 8765] [--open]` | 启动本地 Web 控制台 |
| `clean` | 清理已投稿视频的本地文件 |

全局参数：`--set KEY=VALUE` 临时覆盖配置（可重复），`-c/--config` 指定配置文件。

```powershell
yt2bili run --set upload.tid=188 --set upload.enabled=false
yt2bili daemon --interval 15 --limit 2
```

---

## 代理说明

YouTube 在境内直连不通，必须走代理。本项目**不干扰你正在用的 Clash Verge**，而是自己拉起一个独立实例：

- 端口 `7890`（混合），控制器 `9099`
- 从 Clash Verge 的订阅配置里抽出节点，生成 `proxy/config.yaml`
- 启动时自动测速挑节点

**为什么单独起一个**：你的 Clash Verge 把 `external-controller` 关掉了（`external-controller: ''`），
只剩一条 Windows 命名管道，脚本没法通过 HTTP API 调度节点。

**为什么需要 `sweep`**：能连通 `generate_204` ≠ 能下载。YouTube 会按出口 IP 判定机器人，
44 个节点里通常只有 3~5 个能真正跑通 yt-dlp。`yt2bili proxy --sweep` 会逐个试，
把可用的节点找出来；下载中途被拦也会自动换节点重试。

节点失效时更新订阅：把 Clash Verge 的新配置复制到 `proxy/config.yaml`，
或重跑 `python proxy/build_standalone.py`。

---

## 方式三：24 小时无人值守

### 装上就能跑

```powershell
# 管理员 PowerShell 里执行（要 SYSTEM 账户 + 开机自启）
powershell -ExecutionPolicy Bypass -File D:\yt2bili\scripts\install_task.ps1

# 改频率
powershell -ExecutionPolicy Bypass -File D:\yt2bili\scripts\install_task.ps1 -Interval 15
```

会装两个计划任务：

| 任务 | 作用 |
|---|---|
| `yt2bili-daemon` | 常驻守护进程，**开机自启**，每 Interval 分钟跑一轮 |
| `yt2bili-watchdog` | 看门狗，每 5 分钟检查一次心跳，守护进程卡死就拉起来 |

> 非管理员运行会自动降级（只保留重复触发器，登录状态下每轮都跑），
> 并提示你用管理员重装。**「开机启动」触发器必须管理员权限**，这是 Windows 的限制。

### 守护进程每轮做什么

```
1. 体检    磁盘空间 → 代理（不通就重启 mihomo）→ B站登录态
2. 发现    频道源 + 关键词源（热点），命中规避规则的直接丢掉
3. 名单    每天 04:00 把当天要投的 45 条一次定下来（之后只投这份名单）
4. 处理    名单里的视频：下载 → 转码 → 转写 → 翻译 → 封面 → 投稿 → 字幕 → 合集 → 清理
5. 写心跳  logs/heartbeat.json（每 20 秒刷新，看门狗据此判断死活）
```

单个源失败不影响其它源；单轮异常不会让进程退出，下一轮继续。
磁盘低于 5 GB 会先清理过期工作目录再跳过本轮。

#### 每日名单（2026-10-27 起）

```yaml
plan:
  enabled: true
  hour: 4        # 每天几点切日、生成名单
  size: 45       # 当天最多投几条（0 = 用 upload.auto_daily_limit）
```

- **04:00 定名单**：先补一次发现，然后从候选池选出 45 条 ——
  **栏目配额优先**（5/5/5/5/10/5/10），某栏目不够就用其它栏目/频道订阅补满。
- **当天只投名单里的**：名单外的候选留在池子里，第二天重新排。
- **投不出去的当场作废**：失败、被规避规则挡掉、当天没轮到的，
  直接标 `skipped`，**不结转到第二天**（只有频控/时段这种账号节奏问题会留着下轮再试）。
- **名单投完就收工**：补跑一次发现给次日备货 → 守护进程退出释放显存。
- 名单文件：`logs/daily_plan.json`；命令行查看：`yt2bili plan`。

> 注意：`daemon.max_pending` 要明显大于 `plan.size`（现在 80 > 45），
> 否则 04:00 一开盘就会「队列已满、不再发现」，当天的名单只能吃旧库存。

#### 并行处理

```yaml
daemon:
  interval: 5         # 每轮间隔分钟数
  workers: 2          # 同时处理几个视频
  max_pending: 80      # 队列超过这个数就暂停发现（0 = 自动 = workers*4）
  max_hours: 4        # 连续跑够几小时就自己退出（0 = 不限）
```

显卡只有 6GB，Whisper 大模型**只装得下一份**，所以并发不是简单开多进程：

- 所有工作线程**共享同一个转写器**，`transcribe()` 那段用锁串行
- 下载 / 转码 / LLM 翻译 / 上传这些网络密集的环节各跑各的，互不等待
- 队列里的视频用一条带条件的 UPDATE **原子抢占**，不会被两个线程重复处理
- 一次只提交一批（每批 workers 条），所以「停止」请求最迟在一个批次之间生效
- **队列有上限**：每轮发现十几条但每轮只处理得掉两条，不设上限队列会越堆越长
  最后把磁盘撑爆

命令行也能临时改：

```powershell
yt2bili daemon --workers 3 --max-hours 2 --interval 5
```

Web 控制台的「实时进度」现在也能看到守护进程在忙什么了 ——
守护进程把进度快照写到 `logs/progress.json`，控制台读它。

「停止」按钮是**异步**的：点一下立即返回，守护进程把手上的视频做完就退
（60 秒后还没走会强制结束，下次启动自动恢复被中断的视频）。

### 常用命令

```powershell
yt2bili daemon --interval 30    # 前台跑守护进程
yt2bili daemon --once          # 只跑一轮就退出
yt2bili health                 # 体检：代理/登录/模型/磁盘/心跳
yt2bili sources --fetch        # 预览各源会抓到什么（不投稿）
```

Web 控制台里也有「守护进程」卡片：显示状态、轮次、错误数、心跳新鲜度，
并能直接启动 / 停止 / 立即跑一轮。

### 热点是怎么抓的（已停用）

⚠️ **「热点」这条路径现在是死的**（2026-10-31 确认）：

- 只要 `sections.enabled: true` 且有栏目规则，`discover()` 走完栏目分支就 `return` 了，
  **关键词源根本不会被调用**（`daemon.py` / `pipeline.py` 两处都一样）。
  日志里最后一次「关键词源发现」停在 **10-24**，10-25 栏目上线后再没跑过。
- 栏目配额里已经没有「热点」这一档（现在是 战锤 5 / 高达 5 / 二次元游戏 10 / 二次元动漫 5 / 暴雪 5），
  所以就算抓进来，`plan.select_items` 也会跳过「无栏目」的候选 —— 抓了也投不出去，还白占队列。
- `config.yaml` 里那 6 个关键词源已经统一标成 `enabled: false`，防止哪天关掉 sections 时它们突然复活。

**要恢复热点**：加一档 `sections.rules`（带 `daily_limit`），而不是打开 `sources.keywords`。

<details>
<summary>老的关键词源是怎么工作的（留档，没有栏目时的兜底路径）</summary>

⚠️ **YouTube 官方 trending 榜已经下线**（`feed/trending` 全部重定向到首页），
所以热点靠「关键词 + 播放量排序 + 时间窗」实现：

```
服务端粗筛（上传时间 sp 参数）
  → flat 抽取拿播放量
  → 取前 N 个候选
  → 一次 yt-dlp 调用补齐真实上传日期
  → 客户端按 max_age_days / min_views / 时长精确过滤
```

```yaml
sources:
  keywords:
    - query: "AI tools"
      enabled: true
      limit: 3               # 每轮取几条
      window: "month"        # today | week | month | year
      min_views: 100000
      min_duration: 60
      max_duration: 7200
      max_age_days: 30
      skip_keywords: []
```

实测「科技评测」这个关键词能稳定抓到最近几天的中文评测视频。
</details>

---

## 目录结构

```
D:\yt2bili\
├── yt2bili.cmd            # 命令行入口（也可用 python yt2bili.py）
├── yt2bili.py             # CLI 入口
├── config.yaml            # 主配置
├── yt2bili\               # 包
│   ├── cli.py             #   命令行
│   ├── config.py          #   配置加载
│   ├── state.py           #   SQLite 状态库（断点续跑）
│   ├── proxy.py           #   代理管理
│   ├── runtime.py         #   打包后依赖转交
│   ├── sources.py         #   频道 RSS + 关键词热点发现
│   ├── filters.py         #   规避规则（创作者 / 特别话题黑名单）
│   ├── intent.py          #   智能采集：自然语言 -> 检索意图
│   ├── collections.py     #   合集（按内容自动归档）
│   ├── daemon.py          #   守护进程（体检/自愈/心跳）
│   ├── daemon_cli.py      #   守护进程独立入口
│   ├── progress.py        #   实时进度中枢
│   ├── download.py        #   下载 / 转码 / 抽音频 / 抽封面
│   ├── localize.py        #   Whisper 转写 + 字幕格式 + 清洗
│   ├── metainfo.py        #   标题汉化 + 智能简介 + 智能标签
│   ├── translator.py      #   翻译层（本地 MarianMT / LLM）
│   ├── llm.py             #   LLM 客户端
│   ├── wbi.py             #   B站 WBI 签名
│   ├── upload.py          #   B站登录 / 上传 / 字幕轨
│   ├── cleanup.py         #   清理
│   ├── pipeline.py        #   编排
│   └── web\               #   Web 控制台
│       ├── server.py      #     HTTP 服务（纯标准库）
│       └── static\        #     前端（原生 JS，无 CDN，离线可用）
├── scripts\
│   ├── build_exe.py       #   打包
│   ├── install_task.ps1   #   装 24 小时计划任务（守护 + 看门狗）
│   ├── watchdog.ps1       #   看门狗
│   ├── uninstall_task.ps1 #   卸载
│   ├── fetch_model.py     #   预下载 Whisper / 翻译模型
│   └── diagnostics\       #   一次性诊断脚本
├── proxy\                 # 独立 mihomo 实例
├── dist\                  # 打包产物
├── .venv\                 # 虚拟环境
├── work\                  # 临时工作区（处理完就清）
├── logs\                  # 日志 + heartbeat.json
├── state.db
└── published.jsonl        # 投稿记录
```

---

## 断点续跑

所有状态写在 `state.db`：

```
discovered → downloading → downloaded → localizing → localized
           → uploading → uploaded → cleaned

命中规避规则 → skipped（记下原因，不再重复处理）
```

任何一步失败落到 `failed`，重跑 `run` 会自动跳过已完成的阶段。
用 `yt2bili status` 看当前进度。

---

## 常见问题

**Q：下载报 "Sign in to confirm you're not a bot"？**
出口 IP 被 YouTube 标记了。跑 `yt2bili proxy --sweep` 换个节点；
管线也会自动尝试换节点重试一次。

**Q：字幕很生硬？**
默认是 MarianMT 直译水平。把 `localize.llm.api_key` 填上，
LLM 直接从英文原文出中文，流畅度差别很大。

**Q：B站说"文件格式不支持"？**
转码步骤被跳过了。检查 `download.transcode.enabled` 是 true，
`download.transcode.encoder` 建议用 `h264_nvenc`（GPU 快）或 `libx264`（兼容最好）。

**Q：投稿被拒 / 稿件审核中？**
`copyright: 2`（转载）必须填 `source` 注明来源。搬运内容注意原站和 B站的双重要求。

**Q：字幕上传报 79011「不合法的语言」？**
B站只认这几个语言码：`zh`（简体）、`zh-Hant` / `zh-TW`（繁体）、`en`。
**`zh-Hans` 是非法值**——这是最容易踩的坑，文档里很多地方写错了。

**Q：字幕断句很怪，把词切碎了？**
已内置 jieba 中文分词，切分按词边界走（"菲律宾"、"客户服务" 不会被切）。
需要更宽松就调大 `localize.subtitle_max_chars`。

**Q：投稿报 412 Precondition Failed？**
B站风控拦截。原因多半是 User-Agent 太裸。bilibili-api 默认发 `Mozilla/5.0`，
本项目在 `upload.py` 里给上传请求注入了完整浏览器 UA + Referer + Origin。

**Q：某个视频失败后再也不动了？**
现在会自动重试（默认 3 次）。超过上限会在日志里明确写「放弃重试」，
可以手动 `yt2bili process <video_id>` 重来。

**Q：字幕传上去了但播放器看不到？**
B站的 player 接口对未登录请求不返回字幕列表，用带 Cookie 的请求才能查到。
另外字幕轨只对「作者 + 已授权」可见，匿名访客在前端不显示属于正常。

**Q：想先试跑不真的投稿？**
`--set upload.enabled=false` —— 会停在投稿前，本地文件保留。

**Q：某条视频状态是 `skipped`？**
被规避规则挡下了，原因写在 `state.db` 的 `error` 字段里。
规则在 `config.yaml` 的 `filters` 段；想放行就 `yt2bili process <video_id> --force`。

**Q：日志说「已经有守护进程在跑，本次退出」？**
正常现象 —— 这是**单实例保护**。计划任务触发、看门狗拉起、Web 手动启动
可能撞在一起，锁保证同一时间只有一个守护进程在处理队列，
避免同一条视频被投两次。真正在跑的那个不受影响。

**Q：按时间筛出来的视频里混着老视频？**
两个坑都已经堵上了：① YouTube 的「上传日期」和「按播放量排序」互斥，
组合起来日期条件会失效 —— 所以有时间窗时只给日期过滤；
② 视频 ID 可能以 `-` 开头，传裸 id 给 yt-dlp 会被当成命令行选项，
整批日期全丢 —— 所以一律传完整 URL。

**Q：智能采集说「没找到符合条件的视频」？**
先放宽条件：把时间窗放宽（10 天 → 30 天）、降低播放量门槛，
或者换检索词。也可以先 `yt2bili sources --fetch` 看各源现在能抓到什么。

**Q：守护进程不干活 / 心跳一直是 stopped？**
先看 `logs\heartbeat.json`（状态、轮次、最后错误）和 `logs\yt2bili.log`。
最常见的原因是 `logs\daemon.stop` 这个停止标记有残留 ——
在 Web 控制台点过「停止守护进程」就会留下它。
删掉它，再 `Start-ScheduledTask -TaskName yt2bili-daemon` 即可。

---

## 依赖

- Python 3.12（`D:\Python312`），venv 在 `.venv`
- ffmpeg（`D:\ffmpeg\bin`，需带 libx264 / aac / libass）
- NVIDIA GPU（RTX 3060，CUDA 12.6）——没显卡也能跑，只是慢
- 磁盘：单个视频峰值约 3~5 倍视频体积
