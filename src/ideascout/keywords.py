from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta

PLATFORM_COUNTS = {
    "dy": 30,
    "wb": 15,
    "zhihu": 15,
    "tieba": 15,
    "xhs": 20,
}

KEYWORD_LIBRARY: dict[str, list[str]] = {
    "pain_point": [
        "太难用了",
        "为什么没有",
        "求替代",
        "体验太差",
        "崩溃了",
        "没有这个功能",
        "能不能改进",
        "受不了了",
        "怎么还不行",
        "太不人性化",
        "没有替代品",
        "找个好用的",
        "操作太麻烦",
        "数据导不出来",
        "同步总失败",
        "功能找不到",
    ],
    "white_space": [
        "居然没有",
        "为什么国内没有",
        "没人做吗",
        "小众但好用",
        "怎么没人做",
        "这个领域没人",
        "还没有人做",
        "冷门但有用",
        "为什么做不起来",
        "没火的好产品",
        "曾经很火现在没人用",
        "没人知道",
        "有没有轻量版",
        "找不到合适工具",
        "找不到开源替代",
        "缺一款这样的",
    ],
    "algorithm": [
        "算法太差",
        "推荐不准",
        "算法是核心",
        "推荐系统",
        "搜索太烂",
        "智能推荐",
        "匹配算法",
        "算法歧视",
        "排序不合理",
        "推荐太无聊",
        "信息茧房",
        "算法工程师",
        "搜索结果不相关",
        "老是推荐同样的",
        "匹配不到合适的",
        "排序怎么这么乱",
        "排班太麻烦",
        "路径规划",
        "调度算法",
        "定价不合理",
        "风控模型",
        "反欺诈",
        "OCR 识别",
        "语音识别不准",
        "图像识别",
        "文本分类不准",
        "翻译术语不一致",
        "模型压缩",
        "推理太慢",
        "LLM 推理成本",
        "Agent 规划",
        "多智能体协作",
        "运筹优化",
        "库存预测",
    ],
    "ai": [
        "AI 太智障",
        "AI 没有用",
        "ai 工具",
        "大模型",
        "智能体",
        "agent",
        "AI 编程",
        "AI 写作",
        "AI 画图",
        "AI 客服",
        "AI 替代",
        "AI 落地",
        "AI 总是瞎编",
        "AI 回答不准",
        "AI 工作流",
        "AI 忘了上下文",
        "AI 知识库",
        "AI 质检",
        "AI 陪跑",
        "AI 选型",
    ],
    "other": [
        "项目管理",
        "团队协作",
        "文档管理",
        "表格处理",
        "财务报销",
        "招聘管理",
        "客户管理",
        "供应链",
        "库存管理",
        "电商运营",
        "教育工具",
        "医疗工具",
        "法律工具",
        "内容创作",
        "社群运营",
        "数据可视化",
        "自动化流程",
        "轻量工具",
        "开源替代",
        "小众软件",
    ],
}
COMMENT_PAIN_WORDS: tuple[str, ...] = (
    "太难用",
    "太难",
    "烦死",
    "崩溃",
    "差评",
    "垃圾",
    "无语",
    "受不了",
    "没有",
    "缺",
    "求",
    "希望",
    "建议",
    "为什么",
)


@dataclass
class Query:
    platform: str
    keyword: str
    category: str


def _allocate_platforms(size: int, platforms: list[str], today: date) -> list[str]:
    ordered = sorted(platforms, key=lambda platform: platform != "dy")
    share, remainder = divmod(size, len(ordered))
    offset = today.toordinal() % len(ordered)
    extra = set((ordered[offset:] + ordered[:offset])[:remainder])
    return [
        platform for platform in ordered for _ in range(share + (platform in extra))
    ]


def build_daily_plan(
    budget: int,
    platforms: list[str],
    history: list[dict],
    today: date,
) -> list[Query]:
    """按日期轮换种子词，历史格式为 {"date": "YYYY-MM-DD", "keyword": "..."}。"""
    enabled = list(
        dict.fromkeys(platform for platform in platforms if platform in PLATFORM_COUNTS)
    )
    if budget <= 0 or not enabled:
        return []

    earliest = today - timedelta(days=6)
    counts: Counter[str] = Counter()
    last_used: dict[str, date] = {}
    for entry in history:
        used_on = date.fromisoformat(entry["date"])
        if used_on <= today:
            word = entry["keyword"]
            last_used[word] = max(last_used.get(word, date.min), used_on)
            if used_on >= earliest:
                counts[word] += 1

    candidates = {
        category: iter(
            sorted(
                (word for word in words if counts[word] < 2),
                key=lambda word: last_used.get(word, date.min),
            )
        )
        for category, words in KEYWORD_LIBRARY.items()
    }
    selected = []
    while candidates and len(selected) < budget:
        for category, words in list(candidates.items()):
            word = next(words, None)
            if word is None:
                del candidates[category]
                continue
            selected.append((word, category))
            if len(selected) == budget:
                break

    return [
        Query(platform, word, category)
        for platform, (word, category) in zip(
            _allocate_platforms(len(selected), enabled, today),
            selected,
            strict=True,
        )
    ]


def plan_params(platform: str) -> dict:
    return {"count": PLATFORM_COUNTS[platform], "max_comments": 10}
