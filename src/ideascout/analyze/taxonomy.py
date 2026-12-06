"""机会分类体系与需求画像工具。

v2 把“机会类型”和“技术领域”拆成两条轴：
- opportunity_type: pain_point | white_space
- primary_domain: algorithm | ai | other
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

OPPORTUNITY_TYPES = ("pain_point", "white_space")
PRIMARY_DOMAINS = ("algorithm", "ai", "other")
ALGORITHM_SUBTYPES = (
    "recommendation",
    "search",
    "matching",
    "scheduling",
    "routing",
    "pricing",
    "risk",
    "cv",
    "speech",
    "nlp",
    "llm",
    "optimization",
    "other",
)
AI_FORMS = ("agent", "copilot", "content_gen", "vertical", "infra", "other")
THEMES = (
    "creator_growth",
    "content_creation",
    "ai_agent",
    "ai_office",
    "ai_customer_service",
    "ai_education",
    "ai_commerce",
    "developer_tools",
    "productivity",
    "data",
    "security_privacy",
    "recommendation_search",
    "matching_scheduling",
    "optimization_pricing",
    "vertical_industry",
    "other",
)

DOMAIN_LABELS = {"algorithm": "🧮 算法", "ai": "🤖 AI", "other": "🧰 其他"}
ALGORITHM_LABELS = {
    "recommendation": "推荐",
    "search": "搜索",
    "matching": "匹配",
    "scheduling": "调度",
    "routing": "路径",
    "pricing": "定价",
    "risk": "风控",
    "cv": "CV",
    "speech": "语音",
    "nlp": "NLP",
    "llm": "LLM",
    "optimization": "优化",
    "other": "其他",
}
AI_FORM_LABELS = {
    "agent": "Agent",
    "copilot": "Copilot",
    "content_gen": "内容生成",
    "vertical": "垂直 AI",
    "infra": "AI Infra",
    "other": "其他",
}
THEME_LABELS = {
    "creator_growth": "创作者增长",
    "content_creation": "内容创作",
    "ai_agent": "AI Agent",
    "ai_office": "AI 办公",
    "ai_customer_service": "AI 客服",
    "ai_education": "AI 教育",
    "ai_commerce": "AI 电商",
    "developer_tools": "开发工具",
    "productivity": "效率工具",
    "data": "数据",
    "security_privacy": "安全隐私",
    "recommendation_search": "推荐搜索",
    "matching_scheduling": "匹配调度",
    "optimization_pricing": "优化定价",
    "vertical_industry": "垂直行业",
    "other": "其他",
}

# 这些标签不参与任何聚类相似度。
STOP_TAGS = frozenset(
    {
        "抖音",
        "小红书",
        "微博",
        "知乎",
        "贴吧",
        "快手",
        "短视频",
        "短视频平台",
        "短视频运营",
        "平台",
        "软件",
        "工具",
        "用户体验",
        "内容创作",
        "职业焦虑",
        "ai",
        "ai工具",
        "ai应用",
        "人工智能",
        "大模型",
    }
)

# 这些标签可参与召回，但不能单独作为核心标签。
CONTEXT_TAGS = frozenset(
    {
        "抖音运营",
        "自媒体运营",
        "新媒体运营",
        "账号运营",
        "推荐算法",
        "内容分发",
        "流量推荐",
        "流量增长",
        "信息流",
    }
)


def normalize_text(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    return "".join(char for char in text if char.isalnum())


def text_similarity(left: str, right: str) -> float:
    """短中文文本相似度：字符序列比例 + 二元组 Jaccard，取较大值。"""
    a, b = normalize_text(left), normalize_text(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    if len(a) < 2 or len(b) < 2:
        return ratio
    bigrams_a = {a[index : index + 2] for index in range(len(a) - 1)}
    bigrams_b = {b[index : index + 2] for index in range(len(b) - 1)}
    union = bigrams_a | bigrams_b
    jaccard = len(bigrams_a & bigrams_b) / len(union) if union else 0.0
    return max(ratio, jaccard)


def normalize_choice(value: object, allowed: tuple[str, ...], default: str) -> str:
    if isinstance(value, str) and value.strip() in allowed:
        return value.strip()
    return default


def normalize_domain_fields(payload: dict) -> dict:
    """把 LLM 输出中的领域相关字段降级到合法值。"""
    primary = normalize_choice(payload.get("primary_domain"), PRIMARY_DOMAINS, "other")
    secondary = [
        item
        for item in (payload.get("secondary_domains") or [])
        if isinstance(item, str) and item in PRIMARY_DOMAINS
    ]
    secondary = [item for item in dict.fromkeys(secondary) if item != primary]
    subtype = normalize_choice(
        payload.get("algorithm_subtype"), ALGORITHM_SUBTYPES, ""
    )
    if primary != "algorithm" and "algorithm" not in secondary:
        subtype = ""
    elif primary == "algorithm" and not subtype:
        subtype = "other"
    ai_form = normalize_choice(payload.get("ai_form"), AI_FORMS, "")
    if primary != "ai" and "ai" not in secondary:
        ai_form = ""
    elif primary == "ai" and not ai_form:
        ai_form = "other"
    return {
        "primary_domain": primary,
        "secondary_domains": secondary,
        "algorithm_subtype": subtype,
        "ai_form": ai_form,
        "theme": normalize_choice(payload.get("theme"), THEMES, "other"),
    }


@dataclass
class NeedProfile:
    """结构化需求画像；聚类、去重、选卡都围绕它，而不是标题。"""

    signal_id: int = 0
    audience: str = ""
    job: str = ""
    scenario: str = ""
    need_statement: str = ""
    primary_domain: str = "other"
    secondary_domains: list[str] = field(default_factory=list)
    algorithm_subtype: str = ""
    ai_form: str = ""
    theme: str = "other"
    tags: set[str] = field(default_factory=set)
    theme_reason: str = ""

    def compatible(self, other: NeedProfile) -> bool:
        if self.primary_domain != other.primary_domain:
            return False
        if self.theme != other.theme:
            return False
        audience = (
            text_similarity(self.audience, other.audience)
            if self.audience and other.audience
            else 1.0
        )
        if audience < 0.35:
            return False
        job = text_similarity(self.job, other.job)
        scenario = text_similarity(self.scenario, other.scenario)
        return max(job, scenario) >= 0.40

    def merge_score(self, other: NeedProfile) -> float:
        shared = self.tags & other.tags
        union = self.tags | other.tags
        tag_jaccard = len(shared) / len(union) if union else 0.0
        score = (
            0.40 * tag_jaccard
            + 0.20 * text_similarity(self.job, other.job)
            + 0.15 * text_similarity(self.scenario, other.scenario)
            + 0.10
            * (
                text_similarity(self.audience, other.audience)
                if self.audience and other.audience
                else 1.0
            )
            + 0.10 * (1.0 if self.theme == other.theme else 0.0)
            + 0.05 * (1.0 if self.primary_domain == other.primary_domain else 0.0)
        )
        return score

    def should_merge(self, other: NeedProfile) -> bool:
        if not self.compatible(other):
            return False
        shared = self.tags & other.tags
        if len(shared) >= 2:
            return True
        return (
            len(shared) >= 1
            and text_similarity(self.job, other.job) >= 0.70
            and self.merge_score(other) >= 0.50
        )


def profile_from_signal(signal: dict) -> NeedProfile:
    """从 signals 行构造 NeedProfile；兼容 v1 旧行。"""
    primary = normalize_choice(
        signal.get("primary_domain"), PRIMARY_DOMAINS, "other"
    )
    secondary = [
        item
        for item in (signal.get("secondary_domains") or [])
        if isinstance(item, str) and item in PRIMARY_DOMAINS
    ]
    theme = normalize_choice(signal.get("theme"), THEMES, "other")
    job = signal.get("job") or signal.get("problem") or ""
    audience = signal.get("target_user") or ""
    scenario = signal.get("scenario") or ""
    statement = signal.get("need_statement") or ""
    if not statement:
        parts = [part for part in (audience, job, scenario) if part]
        statement = "，".join(parts)[:60]
    tags = {
        str(tag).strip().casefold()
        for tag in (signal.get("tags") or [])
        if str(tag).strip()
        and str(tag).strip().casefold() not in STOP_TAGS
        and str(tag).strip().casefold() not in CONTEXT_TAGS
    }
    return NeedProfile(
        signal_id=int(signal.get("id") or 0),
        audience=audience,
        job=job,
        scenario=scenario,
        need_statement=statement,
        primary_domain=primary,
        secondary_domains=secondary,
        algorithm_subtype=signal.get("algorithm_subtype") or "",
        ai_form=signal.get("ai_form") or "",
        theme=theme,
        tags=tags,
        theme_reason=signal.get("category_reason") or "",
    )


def merge_profiles(profiles: list[NeedProfile]) -> NeedProfile:
    """合并一组画像，取最主要/最长的代表值。"""
    if not profiles:
        return NeedProfile()

    def mode(values: list[str], default: str = "") -> str:
        counts: dict[str, int] = {}
        for value in values:
            if value:
                counts[value] = counts.get(value, 0) + 1
        if not counts:
            return default
        return max(counts, key=lambda key: (counts[key], key))

    def longest(values: list[str]) -> str:
        return max(values, key=len) if values else ""

    tags = set().union(*(profile.tags for profile in profiles))
    return NeedProfile(
        signal_id=min(profile.signal_id for profile in profiles),
        audience=longest([profile.audience for profile in profiles]),
        job=longest([profile.job for profile in profiles]),
        scenario=longest([profile.scenario for profile in profiles]),
        need_statement=longest([profile.need_statement for profile in profiles]),
        primary_domain=mode([profile.primary_domain for profile in profiles], "other"),
        secondary_domains=sorted(
            {
                domain
                for profile in profiles
                for domain in profile.secondary_domains
            }
        ),
        algorithm_subtype=mode(
            [profile.algorithm_subtype for profile in profiles], ""
        ),
        ai_form=mode([profile.ai_form for profile in profiles], ""),
        theme=mode([profile.theme for profile in profiles], "other"),
        tags=tags,
    )


def category_badge(primary_domain: str, algorithm_subtype: str, ai_form: str) -> str:
    label = DOMAIN_LABELS.get(primary_domain, "🧰 其他")
    if primary_domain == "algorithm" and algorithm_subtype:
        return f"{label}·{ALGORITHM_LABELS.get(algorithm_subtype, algorithm_subtype)}"
    if primary_domain == "ai" and ai_form:
        return f"{label}·{AI_FORM_LABELS.get(ai_form, ai_form)}"
    return label
