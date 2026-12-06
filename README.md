# idea-scout

> 每日产品机会雷达:通过 GateCrawler 爬虫 API 采集小红书/微博/知乎/贴吧/抖音中与软件产品相关的吐槽与空白信号,
> 用 DeepSeek 提炼、聚类并按商业化潜力评分,产出可独立开发的产品机会卡片,推送到 Telegram。

## 项目状态

- 📝 文档设计完成,M0 待开发(由 Codex 实施)
- 🔗 数据源:[GateCrawler](../gatecrawler) 统一爬虫 API(五平台 search)
- 🤖 分析:DeepSeek API(deepseek-chat)
- 📬 推送:Telegram Bot(日报 + inline 键盘反馈)

## 它是做什么的

从社交平台真实用户反馈中,系统化发现四类产品机会:

1. **需求/痛点**:大量用户在吐槽某类软件难用、缺失某功能(过滤"重做微信"式不可行需求);
2. **空白/未爆**:几乎没人做、或技术已存在但尚未爆发的方向;
3. **算法类**:以算法为核心竞争力的机会(如头条的推荐系统);
4. **AI 类**:AI/Agent/大模型相关的产品机会。

每天自动:关键词采集 → 去重入库 → AI 结构化提炼 → 聚类测频 → 可做性过滤 → 商业化评分 → Telegram 日报。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/技术方案.md](docs/技术方案.md) | **总纲**:定位、架构、核心决策、阶段计划、风险 |
| [docs/01-数据采集与关键词库.md](docs/01-数据采集与关键词库.md) | GateCrawler 调用契约、四类关键词库、采集计划、去重 |
| [docs/02-AI分析层.md](docs/02-AI分析层.md) | 三步分析流水线、提示词全文、DeepSeek 调用、成本控制 |
| [docs/03-数据模型与存储.md](docs/03-数据模型与存储.md) | SQLite 表结构(DDL)、去重规则 |
| [docs/04-Telegram推送与反馈.md](docs/04-Telegram推送与反馈.md) | Bot 配置、日报卡片、inline 键盘、长轮询反馈 |
| [docs/05-调度与部署.md](docs/05-调度与部署.md) | 本机部署、launchd 定时、前置条件、日志 |
| [docs/06-工程规范与验收.md](docs/06-工程规范与验收.md) | 目录结构、模块接口、编码规范、测试、M0 验收 |
| [docs/TASKS.md](docs/TASKS.md) | **Codex 开发任务清单**(T1~T9,含验收) |

## 快速开始(开发完成后)

```bash
uv sync
cp .env.example .env   # 填入 DEEPSEEK_API_KEY / TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID
uv run python -m ideascout run        # 跑一轮:采集 → 分析 → 推送
uv run python -m ideascout bot        # 启动反馈接收(长轮询)
```

## 仓库结构(目标形态)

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
