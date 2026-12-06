# idea-scout

> 每日产品机会雷达通过 GateCrawler API 采集抖音、微博、知乎和百度贴吧中与软件产品相关的吐槽与空白信号，
> 用 DeepSeek 提炼、聚类并按商业化潜力评分,产出可独立开发的产品机会卡片,推送到 Telegram。

## 项目状态

- ✅ v2 核心重构已实现（需求层身份 + 证据血统 + 类别组合），待真实数据验收
- 🔗 数据源为 [GateCrawler](../gatecrawler) 统一爬虫 API。默认每天 16 条查询，抖音、微博、知乎和百度贴吧各 4 条。
- 🤖 分析使用 DeepSeek API 和 `deepseek-flash`。
- 📬 推送:Telegram Bot(日报 + inline 键盘反馈)

## 它是做什么的

从社交平台真实用户反馈中，系统化发现两类机会，并按三个领域组合选卡：

**机会类型**

1. **需求/痛点**：大量用户在吐槽某类软件难用、缺失某功能（过滤“重做微信”式不可行需求）；
2. **空白/未爆**：几乎没人做、或技术已存在但尚未爆发的方向。

**主领域**

1. **算法**：以算法/模型为核心壁垒的机会，包括推荐、搜索、匹配、调度、路径、定价、风控、OCR、语音、CV、NLP、LLM 算法、运筹优化等；
2. **AI**：AI 应用、Agent、Copilot、垂直 AI 产品；Agent 属于 AI，但每期有数量上限；
3. **其他**：工作流、效率、协作、内容、社区、电商、服务、垂直行业工具等。

每天自动：关键词采集 → 去重入库 → AI 分类 → 需求聚类（稳定 need）→ 核心证据评分 → 同需求×新信息判重 → 2/2/4 类别组合选卡 → Telegram 日报。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/技术方案.md](docs/技术方案.md) | **总纲**:定位、架构、核心决策、阶段计划、风险 |
| [docs/01-数据采集与关键词库.md](docs/01-数据采集与关键词库.md) | GateCrawler 调用契约、领域关键词库、采集计划、去重 |
| [docs/02-AI分析层.md](docs/02-AI分析层.md) | 三步分析流水线、提示词全文、DeepSeek 调用、成本控制 |
| [docs/03-数据模型与存储.md](docs/03-数据模型与存储.md) | SQLite 表结构(DDL)、去重规则 |
| [docs/04-Telegram推送与反馈.md](docs/04-Telegram推送与反馈.md) | Bot 配置、日报卡片、inline 键盘、长轮询反馈 |
| [docs/05-调度与部署.md](docs/05-调度与部署.md) | 本机部署、launchd 定时、前置条件、日志 |
| [docs/06-工程规范与验收.md](docs/06-工程规范与验收.md) | 目录结构、模块接口、编码规范、测试、M0 验收 |
| [docs/TASKS.md](docs/TASKS.md) | **开发任务清单**（T0～T9 + v2 重构 T10～T14，含验收） |

## 快速开始

在项目根目录安装依赖并试跑。离线演示使用合成数据和临时数据库，输出日报 HTML。

```bash
uv sync
uv run python -m ideascout plan
uv run python -m ideascout run --fixture --limit 2
```

联调时，在爬虫 Chrome 登录 `PLATFORMS` 启用的平台，再按 GateCrawler README 启动真实模式的网关。复制 `.env.example` 为 `.env` 并填写 `DEEPSEEK_API_KEY`、`TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`。Telegram 需要代理时填写 `TELEGRAM_PROXY`。 [GateCrawler README](../gatecrawler/README.md)

```bash
uv run python -m ideascout health
uv run python -m ideascout run --dry-run --limit 2
uv run python -m ideascout run
uv run python -m ideascout bot
uv run python -m ideascout rebuild-needs
uv run python -m ideascout digest-preview
```

`--limit` 取计划前 N 条，默认计划先跑抖音。配置 DeepSeek key 后，`--dry-run` 会实际采集、分析、入库和备份，日报只输出到控制台。未配置 key 时，`--dry-run` 自动使用离线演示。正式运行会更新 SQLite、执行保留期清理，并在数据库目录下的 `backup/` 保留最近 3 份按日备份。可随时运行 `uv run python -m ideascout cleanup` 清理并执行 VACUUM。

`DEEPSEEK_THINKING` 控制 DeepSeek 思考模式。`true` 开启，`false` 关闭，默认关闭。

`DAILY_QUERY_BUDGET` 控制每日查询计划的总量，启用的平台均分配额，余数按天轮转。`MAX_LLM_CALLS_PER_DAY` 默认每天 500 次，分类、标签归一、评分和重试共同使用这一配额。

本地开发测试时，可在 `.env` 加入 `DEV_UNLIMITED_LLM_CALLS=true`，临时解除 IdeaScout 的本地 LLM 日调用上限。调用次数和 token 仍按日累计。删掉该行后，下次运行按 `MAX_LLM_CALLS_PER_DAY` 和当天已用次数执行。DeepSeek 自身的计费和限制照常生效。

Telegram 日报不再按“卡片 ID/标题”判重，而是按“同一需求 × 新证据”决策：同一需求没有新证据不重推；有新证据只发“旧机会进展”；不同需求且达到新证据门槛才进新卡候选。新卡按算法 2 / AI 2 / 其他 4 的组合配额选卡，单主题最多 2 张、单个算法子类最多 1 张、Agent 最多 1 张；8 是上限，不是每天必须凑满。可用 `digest-preview` 离线查看当期类别分布、每卡新证据比例和判重结果。

`uv run python -m ideascout score-existing` 使用数据库里现有的聚类重新选取待评分簇，按每日预算请求 DeepSeek，并将结果写入 SQLite。命令在控制台报告结果，适合重聚类后的验收。

在另一终端运行 `bot`，点击收到的卡片按钮，检查按钮是否移除以及 SQLite 的 `feedback` 表是否新增记录。真实验收还包括每日 16 条查询和连续三天的信号量、卡片量及运行时长。 [M0 验收清单](docs/06-工程规范与验收.md#5-m0-验收清单definition-of-done)

### macOS 定时运行

两个示例分别用于每天 09:00 的日报和常驻反馈 bot。配置并完成联调后，将模板复制到 `~/Library/LaunchAgents`，校对工作目录和 `uv` 路径，再加载。 [部署步骤](docs/05-调度与部署.md#4-定时launchd每天-0900)

```bash
mkdir -p logs ~/Library/LaunchAgents
cp scripts/com.ideascout.daily.plist.example ~/Library/LaunchAgents/com.ideascout.daily.plist
cp scripts/com.ideascout.bot.plist.example ~/Library/LaunchAgents/com.ideascout.bot.plist
plutil -lint ~/Library/LaunchAgents/com.ideascout.daily.plist ~/Library/LaunchAgents/com.ideascout.bot.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.ideascout.daily.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.ideascout.bot.plist
```

## 仓库结构

```
idea-scout/
├── README.md
├── pyproject.toml
├── .env.example
├── prompts/                 # 提示词模板(运行时加载,调参不改代码)
├── src/ideascout/           # 源码
├── tests/                   # 测试
├── scripts/                 # launchd 等部署脚本
└── docs/                    # 本文档集
```

## 合规边界

- 数据仅用于个人产品研究,低频抓取、只取公开数据;
- 不转卖数据,不对外提供爬取能力;
- 账号登录态仅限本人账号(经 GateCrawler 的 CDP 复用);
- 本项目不做任何自动化运营/刷量行为,仅做信息聚合分析。
