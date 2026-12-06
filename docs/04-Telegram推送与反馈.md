# 04 · Telegram 推送与反馈

> 模块:`src/ideascout/telegram/{notifier,poller,format}.py`
> 依赖:Bot API(`https://api.telegram.org/bot<TOKEN>/...`);无公网回调(长轮询)

## 1. Bot 配置(一次性)

1. 在 Telegram 找 **@BotFather** → `/newbot` → 起名 → 拿到 **token**;
2. **拿 chat_id**(二选一):
   - 私聊:自己先给 bot 发一条消息 → `GET /getUpdates` 里看 `message.chat.id`(如 `123456789`);
   - 频道(推荐,便于归档):建频道 → 把 bot 加为管理员 → chat_id 为 `-100xxxxxxxxxx`;
3. 写入 `.env`:
   ```
   TELEGRAM_BOT_TOKEN=123456:ABC...
   TELEGRAM_CHAT_ID=-100xxxxxxxxxx
   ```

## 2. 日报格式(HTML parse_mode)

> 统一用 **HTML** 而不是 MarkdownV2——HTML 无需转义 `*_[]()` 等字符,链接用 `<a href>`。

### 2.1 发送结构(两类消息)

**A. 汇总消息(1 条)**

```html
<b>📡 idea-scout 日报</b> · 2026-12-06
信号 <b>42</b> 条 · 机会卡 <b>6</b> 张 (dy 3 · xhs 3)
Top: 多账户记账同步 (82) · 简历排版助手 (78) · …
点击下方卡片按钮反馈:👍 感兴趣 / 👎 跳过 / ⏰ 稍后
```

**B. 机会卡(每张 1 条,Top N 张,N=`DIGEST_TOP_N` 默认 8)**

```html
<b>#1 · 需求痛点</b>  「多账户记账同步」  <b>82 分</b>
多账户用户抱怨手动对账,现有 App 不支持自动同步。
👤 多卡多账户的打工人   ✅ 可做 4/5   🕳 空白 3/5   💰 商业 3/5
📊 证据:5 条 · dy 2 · xhs 3
🔗 <a href="https://www.xiaohongshu.com/...">原帖1</a> <a href="https://www.douyin.com/video/...">原帖2</a>
💡 商业化:订阅制,月费 ¥18,面向个人财务用户
```

卡片消息附带 **inline keyboard**:

```json
{
  "inline_keyboard": [[
    {"text": "👍 感兴趣", "callback_data": "fb:12:like"},
    {"text": "👎 跳过",   "callback_data": "fb:12:skip"},
    {"text": "⏰ 稍后看", "callback_data": "fb:12:later"}
  ]]
}
```

- `callback_data` 格式:`fb:<cluster_id>:<action>`,总长 ≤64 字节(满足 Telegram 限制);
- action 取值:`like | skip | later`。

### 2.2 发送实现要点(format.py / notifier.py)

```python
def render_summary(run_stats, top_cards) -> str: ...
def render_card(card, rank) -> str: ...
def build_keyboard(cluster_id: int) -> dict: ...
```

- 发送间隔:每条消息间 `sleep(0.3s)`(Telegram 单聊约 1 条/秒);
- 发送失败:重试 3 次(间隔 2/4/8s),仍失败记录 `runs.stats` 并继续;
- 消息长度:单条 ≤4096 字符(卡片本身很短,无需拆分);
- **幂等**:推送前检查 `digests.digest_sent(run_id)`,推送后写入 message_ids。
- **跨日报去重**。先用长期机会身份与已确认发送的卡比较，再按分数取 Top N。补证据、重评分或换标题时延续该身份。拆分后目标人群或诉求冲突的新机会可单独进入日报。旧记录缺少身份时，使用簇号、主要证据和文本相似度补充判断。每张卡收到 Telegram 发送确认后立即记入历史。

## 3. 反馈接收(bot 长轮询)

### 3.1 运行方式

- 独立进程:`uv run python -m ideascout bot`;
- 循环:`GET /getUpdates?timeout=30&offset=<offset>&allowed_updates=["callback_query"]`;
- offset 存 `kv["telegram_offset"]`(持久化,避免重复处理/重启丢失);
- 收到 `callback_query` 后:
  1. `answerCallbackQuery(callback_query_id, text="已记录 👍")`(必须,否则按钮一直转圈);
  2. 解析 `callback_data` → `cluster_id, action`;
  3. 写 `feedback` 表;
  4. `editMessageReplyMarkup` 移除按钮,或 `editMessageText` 在末尾追加 `\n\n✅ 已标记:感兴趣`;
  5. 更新 offset。

### 3.2 错误处理

| 情况 | 处理 |
|---|---|
| 409 Conflict(webhook 已设置) | 日志报错并退出;提示用户先 `deleteWebhook`(本项目不用 webhook) |
| 网络错误 | 指数退避重试,持续错误则不退出循环 |
| 未知 callback_data | 仅 `answerCallbackQuery(text="已忽略")`,不写库 |

## 4. 提醒类消息(非日报)

| 场景 | 消息 | 触发 |
|---|---|---|
| need_login | `⚠️ 平台 xhs 登录态失效，请在爬虫 Chrome 重新登录后运行 ideascout run` | 采集时检测到 |
| 熔断 429 | `⏸ 平台 dy 风控熔断中,恢复时间 <iso>,本轮跳过` | 提交 429 |
| run 失败 | `❌ 本轮运行失败:<error 摘要>` | run 异常退出 |

## 5. 置顶面板(M1,先设计)

- 每天发送日报后,用 `editMessageText` 更新一条 pin 住的「最新机会」消息:
  - 标题:`📌 最新机会面板 · 更新于 <date>`
  - 内容:Top 10 机会(标题 + 分数 + 状态)
- 保存面板 message_id 到 `kv["panel_message_id"]`;首次用 `sendMessage` + `pinChatMessage`。

## 6. 测试

- 单测:卡片渲染 HTML 正确性(含特殊字符转义)、keyboard 结构、callback_data 解析;
- 集成(木块):用 `httpx.MockTransport` 模拟 Bot API,验证发送/编辑/轮询流程;
- 手工验收:真实 bot 收到日报,点击按钮后 `feedback` 表新增记录、消息按钮消失。

## 7. 常见问题(配置期)

### 7.1 `getUpdates` 返回 `{"ok":true,"result":[]}`

含义:bot 没有收到任何新消息。逐一排查:

1. **私聊场景**:是否真正打开过与 bot 的对话并点了 Start(或发过消息)?bot 不能主动给"没开始过对话"的用户发消息;
2. **频道场景**:① bot 是否已加入频道并设为管理员(管理员列表里能看到它);② 测试消息是否在**添加 bot 之后**发的(bot 看不到加入前的历史);③ 消息是否为普通文本(服务消息不产生更新);
3. 是否设置过 webhook:`GET /getWebhookInfo`,有 url 则 `deleteWebhook` 清除(本项目用长轮询);
4. 之前是否调用过带 offset 的 `getUpdates`(确认过的更新不会再出现)。

> **推荐路径**:先私聊拿 chat_id(最稳),频道仅作为归档增强;chat_id 在 `.env` 里可随时替换。

### 7.2 其他

- 409 Conflict → 说明有 webhook 在用,`deleteWebhook` 后再长轮询;
- 401 → token 错误(检查是否复制完整);
- 发送到频道失败 → bot 缺少"Post Messages"权限。
