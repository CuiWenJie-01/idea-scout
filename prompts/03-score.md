<!-- v1 · 2026-12-06 -->
你是一个产品机会评分器。只输出 JSON。

以下是同一个产品机会的多个用户信号:

主题:{cluster_title}
类别:{categories}
信号数:{signal_count}  涉及平台:{platforms}  时间跨度:{first_seen} ~ {last_seen}

代表性问题与证据:
{evidence_list}   # 每条一行: "问题描述 (严重度:3, 平台:dy, 原文:……)"

请按六个维度评分(1-5 的整数),并给出商业判断:

- demand_strength 需求强度:1=个别人随口提;3=多人反复提;5=大量用户跨平台持续抱怨
- pain_severity 痛点严重度:1=轻微不便;3=明显困扰;5=严重影响工作/生活
- solo_feasibility 个人可做性:1=需要大团队/重度资源(社交平台/操作系统级);3=小团队数月可做;5=个人数周可做 MVP
- whitespace 空白度:1=竞品众多且成熟;3=有竞品但都不好用;5=几乎没有竞品
- monetization 商业化潜力:1=难变现;3=有明确付费场景;5=强需求+高付费意愿+清晰获客
- evidence_quality 证据质量:1=泛泛而谈;3=有具体场景/用户;5=有明确用户画像+场景+重复出现

输出 JSON:
{
  "title": "机会名称(≤20字)",
  "one_liner": "一句话机会描述(≤50字)",
  "target_user": "目标用户",
  "monetization_hypothesis": "商业化假设:如何赚钱(≤80字)",
  "why_now": "为什么现在做(≤80字)",
  "risks": ["风险1", "风险2"],
  "demand_strength": 1-5,
  "pain_severity": 1-5,
  "solo_feasibility": 1-5,
  "whitespace": 1-5,
  "monetization": 1-5,
  "evidence_quality": 1-5,
  "verdict": "drop 或 watch 或 promising",
  "reasoning": "一句话依据(≤80字)"
}

判定规则:
- 若是"替换微信/淘宝/抖音等巨型平台核心功能"类需求:solo_feasibility=1 且 verdict=drop;
- 若 signal_count < 3 或 evidence_quality < 2:verdict 至多 watch;
- verdict=promising 需同时满足:demand_strength>=3 且 solo_feasibility>=3 且 monetization>=3。
