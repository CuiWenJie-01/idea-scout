# TASKS · 开发任务清单(M0 + v2 重构)

> 按 T0 → T9 顺序执行，每项自测通过后再开始下一项。完成后按第 10 节模板汇报。

## 0. 前置阅读(必读)

1. `docs/技术方案.md`(总纲:定位/架构/决策)
2. `docs/01-数据采集与关键词库.md`(API 契约与关键词)
3. `docs/02-AI分析层.md`(提示词全文与评分规则)
4. `docs/03-数据模型与存储.md`(DDL 与 DAO)
5. `docs/04-Telegram推送与反馈.md`(消息格式与轮询)
6. `docs/05-调度与部署.md`(运行命令与 launchd)
7. `docs/06-工程规范与验收.md`(目录/接口/测试/验收)

---

## T0 · 脚手架

**文件**:`pyproject.toml`、`.gitignore`、`.env.example`、`src/ideascout/{__init__,__main__,config}.py`

**要求**:
- uv 项目,Python ≥3.11;依赖:`httpx`、`pydantic`、`pydantic-settings`;
- `config.py` 完全按 06 文档 2.1;
- `__main__.py` 先实现 argparse 骨架(`run/plan/bot/health` 四个子命令,未实现的部分 `planner` 占位);
- `.gitignore`:`data/`、`logs/`、`.env`、`__pycache__/`、`*.pyc`、`.venv/`;
- `.env.example` 按 05 文档 2.1 模板。

**验收**:`uv sync` 成功;`uv run python -m ideascout health` 能运行(输出"未实现"也可,但参数解析正确)。

## T1 · 存储层(store.py)

**文件**:`src/ideascout/store.py`、`tests/test_store.py`

**要求**:
- 完整实现 03 文档的 DDL 与 DAO(函数式,传 `sqlite3.Connection`);
- `init_db` 幂等(IF NOT EXISTS + `meta.schema_version`);
- 去重:`INSERT OR IGNORE`;`digest_sent` 幂等;
- **定期清理**:`strip_old_raw_texts`、`cleanup`(含按周期 VACUUM)、`db_size_mb`
  (规则见 03 文档第 4 节:原文重字段按 `RETENTION_RAW_DAYS` 清空,行与指纹永久保留);
- 单测覆盖:初始化、去重、upsert、幂等、清理(重字段清空但指纹/行保留)、VACUUM 周期判断。

**验收**:`pytest tests/test_store.py` 全绿。

## T2 · GateCrawler 客户端

**文件**:`src/ideascout/gatecrawler.py`、`tests/test_gatecrawler.py`

**要求**(按 01 文档 1.1~1.4):
- `scrape()`:POST 提交 → 202 解析 job_id → 轮询(3s 起,每次 +2s,上限 20 分钟);
- 终态处理:`success` 返回 result;`failed` 抛 `GateCrawlerError`;`need_login` 抛 `NeedLoginError(platform)`;
- 提交 429 → `RateLimitedError`(附 `blocked_until`,从 `/platforms` 取);422 → `GateCrawlerError`;
- 网络错误指数退避重试 ≤3 次;
- 单测用 `httpx.MockTransport` 模拟上述所有分支。

**验收**:`pytest tests/test_gatecrawler.py` 全绿。

## T3 · 关键词引擎

**文件**:`src/ideascout/keywords.py`、`tests/test_keywords.py`

**要求**(按 01 文档 2.1~2.2):
- 四类关键词库 + `COMMENT_PAIN_WORDS`;
- `build_daily_plan(budget, platforms, history, today)`:
  - 类别轮换、7 天内词频 ≤2，启用的平台均分总预算。默认抖音、微博、知乎、百度贴吧各 4 条；
  - `history` 来自 `runs.stats` 或 kv(实现选择,需可测试);
- `plan_params(platform)` 返回 count 和 max_comments。抖音 30 条，微博、知乎和贴吧各 15 条，小红书显式启用时为 20 条。
- 单测:预算/配比/轮换/词频边界。

**验收**:`pytest tests/test_keywords.py` 全绿。

## T4 · LLM 客户端 + 提示词

**文件**:`src/ideascout/llm.py`、`prompts/01-classify.md`、`02-normalize-tags.md`、`03-score.md`、`tests/test_llm.py`

**要求**:
- 提示词文件**逐字使用 02 文档中的全文**(含 `---` 分隔与 JSON schema),文件头加 `<!-- v1 · 2026-12-06 -->`;
- `DeepSeekClient.chat_json()`:`POST /chat/completions`,`response_format={"type":"json_object"}`,temperature 0.2,重试 3 次,超日限抛 `LLMError`;记录 calls/tokens;
- `load_prompt(name)` 从项目根 `prompts/` 读取;
- 单测:成功解析、JSON 坏掉重试、日限、token 累计。

**验收**:`pytest tests/test_llm.py` 全绿;`uv run python -m ideascout health` 能报告 DeepSeek 连通性(可选实现)。

## T5 · 分析流水线

**文件**:`src/ideascout/analyze/{classify,cluster,score}.py`、`tests/test_analyze.py`

**要求**(按 02 文档 4~6):
- `classify_item`:渲染提示词 → LLM → pydantic 校验 → 返回 dict;`is_major_app_complaint` 保留;
- `normalize_tags`：每轮增量处理未缓存的标签，分批写入 `tag_map`，失败时暂用原始标签；
- `assign_clusters`：用至少 2 个共享有效标签找候选，再验证目标人群、诉求及簇内核心标签，重算活跃簇与机会身份。
- `score_cluster` + `compute_total_score`(权重默认 0.25/0.20/0.20/0.15/0.15/0.05,可配置);
- 单测:mock LLM,验证 key 规则、总分计算、drop 规则。

**验收**:`pytest tests/test_analyze.py` 全绿。

## T6 · Telegram 推送与反馈

**文件**:`src/ideascout/telegram/{format,notifier,poller}.py`、`tests/test_telegram_format.py`、`tests/test_telegram_poller.py`

**要求**(按 04 文档):
- `format.py`:汇总消息、卡片消息(HTML)、`build_keyboard`、`parse_callback`;
- `notifier.py`:send/edit/answer 封装,重试 3 次,0.3s 间隔;
- `poller.py`:长轮询 `getUpdates`(timeout 30),offset 存 kv;处理 `callback_query`,写 feedback、编辑消息、answer;
- 单测:MockTransport 覆盖发送/编辑/轮询/未知 callback。

**验收**:`pytest tests/test_telegram_format.py tests/test_telegram_poller.py` 全绿。

## T7 · 编排 + CLI

**文件**:`src/ideascout/pipeline.py`、`src/ideascout/__main__.py`、`tests/test_pipeline.py`

**要求**:
- `run_pipeline`:按总纲三流程;CLI `run/plan/bot/health/cleanup`、`--dry-run`、`--limit`;
- 采集:按计划逐 query;need_login → 停止该平台后续 query 并记录;429 → 跳过该平台;其余继续;
- 入库:raw_items → (预筛) → classify → signals → 聚类 → 评分 → opportunities;
- 推送:Top N 卡片 + 汇总;`--dry-run` 打印到 stdout;digest 幂等;
- **收尾**:run 结束自动执行 `cleanup`(03 文档第 4 节)与 DB 备份(仅保留最近 3 份),
  `db_size_mb` 写入 run 统计;`cleanup` 子命令可手动执行(打印清理前后体积);
- 单测:`test_pipeline.py` 用假 GateCrawler/LLM/Notifier 跑通 dry-run 全链路(含 cleanup 调用)。

**验收**:`pytest tests/test_pipeline.py` 全绿;`python -m ideascout run --dry-run --limit 1` 在无真实 key 的环境下报错清晰(或可用假数据模式,自定);`python -m ideascout cleanup` 可独立运行。

## T8 · 部署与文档

**文件**:`scripts/com.ideascout.daily.plist.example`、`scripts/com.ideascout.bot.plist.example`、README 更新

**要求**:
- plist 按 05 文档;
- README 补充"快速开始"与"文档索引"(已存在,校对与实现一致);
- `.env.example` 校对。

**验收**:文件存在,plist 可 `plutil -lint` 通过。

## T9 · 端到端验收(需要用户参与)

**要求**:
1. 用户配置真实 `.env`(DeepSeek key / Telegram token / chat_id);
2. 启动真实模式的 GateCrawler，并在爬虫 Chrome 登录 `PLATFORMS` 中启用的平台；
3. 跑 `python -m ideascout run`(或先 `--limit 2` 小跑);
4. 按 06 文档第 5 节验收清单逐项检查;
5. 汇报结果与偏差(若文档与实现不一致,更新文档)。

**验收**:06 文档第 5 节全部勾选。

---

## v2 重构任务(替代 v1 的“四类+卡片级判重”)

> 背景：v1 把机会类型和技术领域混在 `categories`，用信号锚点做机会身份，用卡片 ID/标题做跨期判重；
> 结果是一张旧卡拆成多张 2 条证据的小卡，100% 旧证据也能进日报，且 AI 类占满。
> v2 的目标：**需求层身份 + 证据血统 + 类别组合**。先改文档，再按文档实现。

### T10 · 分类体系 v2

**文件**：`src/ideascout/analyze/taxonomy.py`、`classify.py`、`prompts/01-classify.md`、`tests/test_analyze.py`

**要求**：
- 新增 `opportunity_type / secondary_types / primary_domain / secondary_domains / algorithm_subtype / ai_form / theme / job / need_statement / category_reason`；
- 领域定义按“核心壁垒”，不是“提到什么技术”；Agent 归 AI，LLM 算法可主领域 algorithm、副标签 ai；
- 非法字段降级并记录，不得让单条校验失败中断整轮；
- 提示词逐字来自 02 文档 v2。

**验收**：`pytest tests/test_analyze.py` 全绿；fixture 分类能覆盖 algorithm/ai/other 三类。

### T11 · 需求聚类与稳定身份

**文件**：`src/ideascout/analyze/cluster.py`、`src/ideascout/store.py`、`tests/test_need_identity.py`

**要求**：
- 标签重叠只做召回，合并必须满足领域/主题/人群/任务/场景兼容；
- 最佳优先合并，禁止按信号顺序贪心决定簇边界；
- `needs` 稳定身份：证据血统优先，画像匹配兜底；拆分/合并写 `need_lineage`；
- 核心/背景证据分开；只有 core ≥2 才评分；
- `rebuild-needs` 可单独运行，重建前备份、事务内更新。

**验收**：同一份数据重跑两次，need 数量和 ID 稳定；拆簇后旧 need 仍可追溯；核心/背景计数正确。

### T12 · 评分 v2

**文件**：`src/ideascout/analyze/score.py`、`prompts/03-score.md`、`tests/test_analyze.py`

**要求**：
- 输入 need 画像 + 核心证据；背景证据只显示数量，不参与评分；
- 输出 `solution_form`、六维分、总分、verdict；标题描述需求，不写空话；
- `score_hash` 包含 need 画像、核心证据 ID、权重、提示词版本；
- 核心证据 <2 不评分；<3 时 verdict 至多 watch。

**验收**：mock LLM 跑通评分；背景证据变化不改变评分；核心证据变化触发重评。

### T13 · 跨期判重 + 组合选卡

**文件**：`src/ideascout/digest/{dedupe,select}.py`、`src/ideascout/pipeline.py`、`tests/test_telegram_dedupe.py`、`tests/test_digest_select.py`

**要求**：
- 用 `published_evidence` 算新证据；同需求×新信息四象限；
- 同 need 0 新证据不出卡；≥2 条或 ≥50% 新证据只出进展；
- 不同 need 且 ≥2 条新证据才进新卡；
- 类别配额 2/2/4，类别不足重分配；主题 ≤2；算法子类 ≤1；Agent ≤1；总数 ≤8；
- 少于 8 张不补旧卡；所有卡必须能解释“新在哪”。

**验收**：当前库重放 `digest-preview`，5 张 100% 旧证据的卡被拦下；类别分布接近 2/2/4；同主题 ≤2。

### T14 · 迁移、格式与验收

**文件**：`src/ideascout/store.py`、`telegram/format.py`、`config.py`、`.env.example`、`README.md`、`tests/*`

**要求**：
- schema v4 迁移/回填；旧 `published_cards` 证据写入 `published_evidence`；
- 汇总消息展示类别分布；卡片展示类别/子类/状态/核心证据数；进展短消息；
- CLI 增加 `rebuild-needs`、`digest-preview`；
- 更新 README、.env.example、launchd 配置说明。

**验收**：`pytest -q` 全绿；`ruff check` 无告警；`digest-preview` 输出符合 06 文档第 5 节新增验收项。

---

## 10. 汇报模板(任务完成后)

```
已完成:T0~T9(或注明未完成项)
测试:uv run pytest -q → X passed;uv run ruff check → 无告警
运行:python -m ideascout run --dry-run --limit 2 → 输出摘要
偏差与说明:<与文档不一致之处、做出的取舍>
待用户验收:<需要真实 key/账号的环节>
```

## 11. 全局约束(重要)

- **不要实现 M1/M2 功能**(5 平台全量、趋势追踪、反馈校准、置顶面板)——M0 只做文档定义的范围;
- 依赖最小化:httpx / pydantic / pydantic-settings(测试可加 pytest);
- 同步实现,不用 asyncio 框架;
- 提示词**逐字**来自 `docs/02-AI分析层.md`,不要自行改写;
- 遇到文档冲突:以 02(分析)/01(采集)/03(存储)为细节准绳,总纲为方向。
