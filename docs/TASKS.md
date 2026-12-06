# TASKS · Codex 开发任务清单(M0)

> 说明:按 T0 → T9 顺序执行;每个任务先自测再进入下一个;所有代码/文档在 `idea-scout/` 内,
> **不要修改 `gatecrawler/` 仓库**。任务全部完成后,按第 10 节模板汇报。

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
  - 类别轮换、7 天内词频 ≤2、平台配比(dy 40% / xhs 60%);
  - `history` 来自 `runs.stats` 或 kv(实现选择,需可测试);
- `plan_params(platform)` 返回 count/max_comments(dy count=30;xhs count=20);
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
- `normalize_tags`:批量 LLM(每日一次),写 `tag_map`;失败则跳过(用原始标签);
- `assign_clusters`:cluster_key 规则(≥2 个规范化标签;排序拼接),upsert clusters 并更新统计;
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
2. 启动 GateCrawler(真实模式)+ 爬虫 Chrome(登录 dy、xhs);
3. 跑 `python -m ideascout run`(或先 `--limit 2` 小跑);
4. 按 06 文档第 5 节验收清单逐项检查;
5. 汇报结果与偏差(若文档与实现不一致,更新文档)。

**验收**:06 文档第 5 节全部勾选。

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

- **不要改 gatecrawler 仓库**;
- **不要实现 M1/M2 功能**(5 平台全量、趋势追踪、反馈校准、置顶面板)——M0 只做文档定义的范围;
- 依赖最小化:httpx / pydantic / pydantic-settings(测试可加 pytest);
- 同步实现,不用 asyncio 框架;
- 提示词**逐字**来自 `docs/02-AI分析层.md`,不要自行改写;
- 遇到文档冲突:以 02(分析)/01(采集)/03(存储)为细节准绳,总纲为方向。
