# 04 · Telegram 推送与反馈

> 版本:v2 · 2026-12-06
> 模块:`src/ideascout/telegram/{notifier,poller,format}.py`、`src/ideascout/digest/{dedupe,select}.py`
> 依赖:Bot API（`https://api.telegram.org/bot<TOKEN>/...`）；无公网回调（长轮询）

---

## 1. Bot 配置(一次性)

1. 在 Telegram 找 **@BotFather** → `/newbot` → 起名 → 拿到 **token**；
2. **拿 chat_id**（二选一）：
   - 私聊：自己先给 bot 发一条消息 → `GET /getUpdates` 里看 `message.chat.id`（如 `123456789`）；
   - 频道（推荐，便于归档）：建频道 → 把 bot 加为管理员，chat_id 为 `-100xxxxxxxxxx`；
3. 写入 `.env`：

```
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_CHAT_ID=-100xxxxxxxxxx
```

---

## 2. 日报格式(HTML parse_mode)

> 统一用 **HTML** 而不是 MarkdownV2——HTML 无需转义 `*_[]()` 等字符，链接用 `<a href>`。

### 2.1 发送结构(汇总 + 完整卡 + 进展)

**A. 汇总消息(1 条)**

```html
━━━━━━━━━━━━━━
<b>📡 idea-scout 日报</b>
2026-12-06

信号 <b>86</b> 条 · 新机会 <b>8</b> 张
🧮 算法 2 · 🤖 AI 2 · 🧰 其他 4
来源 · dy 5 · tieba 2 · zhihu 4

<b>本期速览</b>
1. AI 生图精准数量控制 · 82 分
2. 多账户记账同步 · 80 分
3. 抖音内容复盘助手 · 75 分
4. 新号起号流量诊断助手 · 74 分
5. 自媒体入门工具 · 72 分
6. AI 客服知识库评估 · 69 分
7. 图片批量整理工具 · 68 分
8. 购物清单管理工具 · 65 分

📈 旧机会进展 <b>2</b> 条
```

- 类别分布必须来自实际选中的卡，不是候选池；
- 如果没有新机会，写“本期没有符合门槛的新机会”，不要用旧证据凑；
- 速览按发送顺序列出机会卡，每张单独起一行。汇总底部显示进展数量。

**B. 机会卡(每张 1 条，最多 `DIGEST_TOP_N` 张，默认 8)**

```html
1 · 🧮 算法·CV <b>「AI 生图精准数量控制」</b> <b>82 分</b>

让 AI 生图精确控制物体数量，解决计数不准反复修改的痛点。

👤 <b>目标用户</b> 电商设计与内容创作者
✅ 可做 4/5 · 🕳 空白 4/5 · 💰 商业 3/5

📊 核心证据 4 条 · dy 2 · zhihu 2（相关背景 6 条）
🏷 创作者增长
🔗 <a href="https://...">原帖1</a> · <a href="https://...">原帖2</a>

💡 <b>商业化</b> 按次付费或订阅，面向电商设计与内容团队
```

- 类别标签：`🧮 算法·<subtype>` / `🤖 AI·<form>` / `🧰 其他`；
- 完整机会卡的标题行依次显示编号、类别、带「」的名称和评分。
- “核心证据”只显示 core；背景证据只显示数量，不参与评分；
- 算法卡必须显示子类（recommendation/search/matching/scheduling/routing/pricing/risk/cv/speech/nlp/llm/optimization/other）；
- AI 卡显示形态（agent/copilot/content_gen/vertical/infra/other）；
- 旧机会进展如果发完整卡，标题前加 `📈`，并写“上次 X 条 → 现在 Y 条”；默认只发汇总短行，不占完整卡位。

**C. 进展/细分短消息(可选，最多 1 条)**

```html
<b>📈 旧机会进展</b>

📈 进展 <b>抖音新号冷启动</b>
新增 3 条证据 · 评分 67 → 72

🔀 细分 <b>AI Agent 平台</b>
新增 1 条证据
拆出「落地交付」方向。
```

- 进展/细分短消息不带 inline keyboard；
- 发送后写入 `published_updates`，证据写入 `published_evidence`，下期不再重复。

卡片消息附带 **inline keyboard**：

```json
{
  "inline_keyboard": [[
    {"text": "👍 感兴趣", "callback_data": "fb:12:like"},
    {"text": "👎 跳过",   "callback_data": "fb:12:skip"},
    {"text": "⏰ 稍后看", "callback_data": "fb:12:later"}
  ]]
}
```

- `callback_data` 格式：`fb:<cluster_id>:<action>`，总长 ≤64 字节；
- action 取值：`like | skip | later`；
- 反馈表同时写 `cluster_id` 和 `need_id`，长期统计按 need 聚合，短期按钮仍按 cluster 工作。

### 2.2 format.py / notifier.py 要点

```python
def render_summary(stats: dict, cards: list[dict],
                   progress: list[dict] | None = None) -> str: ...
def render_card(card: dict, rank: int) -> str: ...
def render_progress(progress: list[dict]) -> str: ...
def build_keyboard(cluster_id: int) -> dict: ...
```

- 发送间隔：每条消息间 `sleep(0.3s)`（Telegram 单聊约 1 条/秒）；
- 发送失败：重试 3 次（间隔 2/4/8s），仍失败记录 `runs.stats` 并继续；
- 消息长度：单条 ≤4096 字符；
- **幂等**：推送前检查 `digests.digest_sent(run_id)`，推送后写入 `message_ids`；
- 每张完整卡收到 Telegram 发送确认后立即写 `published_cards` 和 `published_evidence`；短消息写 `published_updates` 和 `published_evidence`。

---

## 3. 跨期判重与发布决策

### 3.1 二维决策

判重不是“同一张卡”，而是两个问题：**是不是同一个需求？这一期有没有新信息？**

| | 有新信息 | 无新信息 |
|---|---|---|
| **同一需求** | 旧机会进展（compact，不占新卡位） | 仅内部记录，不推送 |
| **不同需求** | 新机会（可占卡位） | 细分/重构：内部；至多一张带标签的细分卡，需满足严格条件 |

新证据是候选核心证据中尚未出现在 `published_evidence` 的信号。
同文案原帖只计一次。已推送原帖的文案指纹写入原始条目并随条目保留。清理原文后，换平台或换 ID 的同文案副本仍计为已推送。升级前已清空且没有文案指纹的原帖仍依据信号 ID 判重。
保留原文期间，同一平台账号的原帖在忽略标点、空白后只差一个字符，也视为一份证据。若其中一条已推送，其近重复副本计为已推送。原文清理后仍可用持久化指纹匹配完全相同的文案。

- 同一需求的进展至少要有 1 条新证据，并满足任一门槛。数量门槛是 `DIGEST_MIN_NEW_SIGNALS`（默认 2），比例门槛是 `DIGEST_MIN_NEW_RATIO`（默认 50%）。
- 不同需求的完整新卡至少要有 2 条新证据。`DIGEST_MIN_NEW_SIGNALS` 可以提高这一数量门槛。

“同一需求”：

- 优先 `need_id` 相同；
- 迁移期/旧卡使用 `need_statement + audience/job/scenario` 相似度 + 证据重叠兜底；
- 标题/一句话相似度只作为旧卡兜底，不再作为主判据。

### 3.2 新卡门槛

一张卡要进入“新机会”候选，必须同时满足：

1. `verdict != drop`；
2. 核心证据 ≥ `MIN_CORE_SIGNALS_TO_SCORE`（默认 2）；
3. 新证据数 ≥ `max(2, DIGEST_MIN_NEW_SIGNALS)`；
4. 不是历史已推送 need（若相同 need，走进展）；
5. 通过主题/子类/类别配额与相似度约束。

### 3.3 细分卡

- 默认把“同主题、不同任务、0 条新证据”的拆分视为内部记录；
- 只有旧卡确实过宽、新 need 画像清晰、且满足“至少 1 条新证据”时，才允许一张 `🔀 细分自旧卡` 的卡；
- 每个旧卡每 30 天最多 1 张细分卡；
- 细分卡必须带 `parent_card_id`，并写 `need_lineage`；
- 没有新证据的细分，不推送，只在进展短消息中说明。

### 3.4 旧卡迁移

- v3 旧卡没有 `need_id` 时，用 `published_cards.cluster_id + signal_ids_json` 回填；
- 回填不完整的旧卡，证据检查仍执行，不能因为双方都有 ID 就跳过；
- 旧卡标题/一句话相似度只作为兜底，阈值可保留，但优先级低于 need 和证据。

---

## 4. 组合选卡：类别、主题、子类配额

> `DIGEST_TOP_N` 默认 8，是**上限不是配额**。实际发 `min(8, 合格新卡数)`；不够就少发，不用旧证据凑。

### 4.1 默认配额

| 类别 | 目标 | 最少 | 最多 |
|---|---|---|---|
| 🧮 算法 `algorithm` | 2 | 1（有合格卡时） | 3 |
| 🤖 AI `ai` | 2 | 1（有合格卡时） | 3 |
| 🧰 其他 `other` | 4 | 1（有合格卡时） | 5 |
| 合计 | 8 | — | `DIGEST_TOP_N` |

- 某类不足时，名额转给其他类，但单类不超过 3（其他类可到 5）；
- 如果总合格卡 < 8，发实际数量，不补旧卡；
- 8 张里优先保证“每类至少 1 张”，再按配额补足；
- 类别只按 `primary_domain` 计一次；`secondary_domains` 不重复占配额。

### 4.2 子类与主题上限

- 算法子类：每期每个 `algorithm_subtype` 最多 1 张；优先保证至少 1 张非 recommendation/search 的算法卡（有合格卡时）；
- AI 形态：每期 `ai_form=agent` 最多 1–2 张（默认 1），避免 AI 配额被 Agent 占满；
- 主题：每期每个 `theme` 最多 `DIGEST_THEME_MAX`（默认 2）张；
- 同主题超过 2 张时，合并为一张“主题卡 + 场景变体”或只保留最高分的一张，其余进进展/观察列表。

### 4.3 类内排序与多样性

1. 先按 `primary_domain` 分组；
2. 类别内按 `rank_score = total_score + min(5, 2*new_signal_count) + (3 if verdict=="promising" else 0)` 排序；
3. 跨类别按配额做“每类先取 1 张 → 再取第 2 张 → 补其他类”的轮转；
4. 选每一张时做 MMR/相似度惩罚：与已选卡的 `theme`、`need_statement`、核心证据重叠越高，越靠后；
5. 同一 `theme` 连续排列不超过 2 张；超过时与后面的不同主题卡交换位置；
6. 展示顺序不直接按总分横排，避免 AI 高分卡连续占满前几位。

同一 need 在一期只占一个完整卡位。跨主领域的两张卡即使证据 ID 不同，主题相同且需求描述、人群和标题高度一致时仍做同一期判重。

### 4.4 配置项(05 文档有完整表)

```
DIGEST_TOP_N=8
DIGEST_CATEGORY_QUOTAS=algorithm:2,ai:2,other:4
DIGEST_CATEGORY_MAX=3
DIGEST_THEME_MAX=2
DIGEST_ALGO_SUBTYPE_MAX=1
DIGEST_AGENT_MAX=1
DIGEST_PROGRESS_MAX=3
DIGEST_MIN_NEW_SIGNALS=2
DIGEST_MIN_NEW_RATIO=0.5
```

- 配额/上限都可调；M0 先用默认值，观察 2 周反馈后再调；
- 如果某类长期没有合格卡，优先检查采集关键词和分类，不要靠降低质量硬凑。

---

## 5. 反馈接收(bot 长轮询)

### 5.1 运行方式

- 独立进程：`uv run python -m ideascout bot`；
- 循环：`GET /getUpdates?timeout=30&offset=<offset>&allowed_updates=["callback_query"]`；
- offset 存 `kv["telegram_offset"]`（持久化，避免重复处理/重启丢失）；
- 收到 `callback_query` 后：
  1. `answerCallbackQuery(callback_query_id, text="已记录 👍")`；
  2. 解析 `callback_data` → `cluster_id, action`；
  3. 查 cluster 对应 need_id，写 `feedback(cluster_id, need_id, action, message_id)`；
  4. `editMessageReplyMarkup` 移除按钮，或 `editMessageText` 在末尾追加 `\n\n✅ 已标记:感兴趣`；
  5. 更新 offset。

### 5.2 错误处理

| 情况 | 处理 |
|---|---|
| 409 Conflict（webhook 已设置） | 日志报错并退出；提示先 `deleteWebhook`（本项目不用 webhook） |
| 网络错误 | 指数退避重试，持续错误则不退出循环 |
| 未知 callback_data | 仅 `answerCallbackQuery(text="已忽略")`，不写库 |

---

## 6. 提醒类消息(非日报)

| 场景 | 消息 | 触发 |
|---|---|---|
| need_login | `⚠️ 平台 xhs 登录态失效，请在爬虫 Chrome 重新登录后运行 ideascout run` | 采集时检测到 |
| 熔断 429 | `⏸ 平台 dy 风控熔断中，恢复时间 <iso>，本轮跳过` | 提交 429 |
| run 失败 | `❌ 本轮运行失败：<error 摘要>` | run 异常退出 |
| 分类字段异常 | `⚠️ 本轮 N 条分类字段非法，已降级/重试` | classify 校验失败 |
| 类别不足 | 仅写入 run stats，不发消息 | 选卡时某类无合格卡 |

---

## 7. 置顶面板(M1，先设计)

- 每天发送日报后，用 `editMessageText` 更新一条 pin 住的「最新机会」消息：
  - 标题：`📌 最新机会面板 · 更新于 <date>`
  - 内容：算法/AI/其他各 1–2 条，标题 + 分数 + 状态；
- 保存面板 message_id 到 `kv["panel_message_id"]`；首次用 `sendMessage` + `pinChatMessage`。

---

## 8. 测试与验收

- 单测：
  - `render_summary/render_card/render_progress` 的 HTML 转义、类别/子类/状态标签；
  - `build_keyboard`、`parse_callback`；
  - 跨期判重覆盖同 need 零新证据留在内部、同 need 达到数量或比例门槛进入进展、不同 need 至少两条新证据才可进入新卡。
  - 选卡：2/2/4 配额、类别不足重分配、主题上限、算法子类上限、Agent 上限、8 上限、少于 8 不补旧卡；
  - 证据账本：发送后 `published_evidence` 增加，下一轮不再算新证据。
- 集成：
  - 用 `httpx.MockTransport` 模拟 Bot API，验证发送/编辑/轮询流程；
  - 真实 bot 收到日报，点击按钮后 `feedback` 新增记录、消息按钮消失。
- 手工验收：
  - 一期日报中算法/AI/其他至少各 1 张（有合格卡时）；
  - 没有一张卡的核心证据 100% 来自旧推送；
  - 同主题不超过 2 张；
  - 旧机会进展不占完整卡位。

---

## 9. 常见问题(配置期)

### 9.1 `getUpdates` 返回 `{"ok":true,"result":[]}`

含义：bot 没有收到任何新消息。逐一排查：

1. **私聊场景**：是否真正打开过与 bot 的对话并点了 Start（或发过消息）？bot 不能主动给“没开始过对话”的用户发消息；
2. **频道场景**：① bot 是否已加入频道并设为管理员（管理员列表里能看到它）；② 测试消息是否在**添加 bot 之后**发的（bot 看不到加入前的历史）；③ 消息是否为普通文本（服务消息不产生更新）；
3. 是否设置过 webhook：`GET /getWebhookInfo`，有 url 则 `deleteWebhook`（本项目用长轮询）；
4. 之前是否调用过带 offset 的 `getUpdates`（确认过的更新不会再出现）。

> **推荐路径**：先私聊拿 chat_id（最稳），频道仅作为归档增强；chat_id 在 `.env` 里可随时替换。

### 9.2 其他

- 409 Conflict → 说明有 webhook 在用，`deleteWebhook` 后再长轮询；
- 401 → token 错误（检查是否复制完整）；
- 发送到频道失败 → bot 缺少“Post Messages”权限。
