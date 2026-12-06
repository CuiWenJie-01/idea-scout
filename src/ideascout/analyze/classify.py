import logging
from time import sleep
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from ..keywords import COMMENT_PAIN_WORDS
from ..llm import DeepSeekClient, LLMError, render_prompt
from .taxonomy import (
    AI_FORMS,
    ALGORITHM_SUBTYPES,
    OPPORTUNITY_TYPES,
    PRIMARY_DOMAINS,
    THEMES,
    normalize_choice,
    normalize_domain_fields,
)

LOG = logging.getLogger(__name__)
AD_WORDS = ("加微信", "私信", "领资料", "扫码", "优惠")


class ClassifyResult(BaseModel):
    relevant: bool = Field(strict=False)
    opportunity_type: Literal["pain_point", "white_space", ""] = ""
    secondary_types: list[Literal["pain_point", "white_space"]] = Field(
        default_factory=list
    )
    primary_domain: Literal["algorithm", "ai", "other"] = "other"
    secondary_domains: list[Literal["algorithm", "ai", "other"]] = Field(
        default_factory=list
    )
    algorithm_subtype: Literal[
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
        "",
    ] = ""
    ai_form: Literal[
        "agent", "copilot", "content_gen", "vertical", "infra", "other", ""
    ] = ""
    theme: Literal[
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
    ] = "other"
    problem: str = ""
    target_user: str = ""
    job: str = ""
    scenario: str = ""
    need_statement: str = ""
    current_solutions: list[str] = Field(default_factory=list)
    pain_evidence: str = ""
    severity: int = Field(ge=1, le=5, default=1)
    tags: list[str] = Field(default_factory=list)
    is_major_app_complaint: bool = False
    major_app: str | None = None
    category_reason: str = ""


# 这些常量从 taxonomy 引入，保留在模块层便于测试/提示词检查。
_TAXONOMY = {
    "opportunity_types": OPPORTUNITY_TYPES,
    "primary_domains": PRIMARY_DOMAINS,
    "algorithm_subtypes": ALGORITHM_SUBTYPES,
    "ai_forms": AI_FORMS,
    "themes": THEMES,
}


def prefilter(item: dict) -> bool:
    text = (item.get("title") or "") + (item.get("content") or "")
    return (
        len(text.strip()) >= 10
        and not any(word in text for word in AD_WORDS)
        and (
            item["item_type"] != "comment"
            or any(word in text for word in COMMENT_PAIN_WORDS)
        )
    )


def _clean_payload(payload: dict, *, item_id: int | None = None) -> dict:
    cleaned = {}
    for key, value in payload.items():
        if value is None:
            continue
        cleaned[key] = value
    for key in (
        "secondary_types",
        "secondary_domains",
        "current_solutions",
        "tags",
    ):
        if key in cleaned and not isinstance(cleaned[key], list):
            cleaned[key] = []
    if isinstance(cleaned.get("severity"), str) and cleaned["severity"].isdigit():
        cleaned["severity"] = int(cleaned["severity"])
    normalized = normalize_domain_fields(cleaned)
    normalized["opportunity_type"] = normalize_choice(
        cleaned.get("opportunity_type"), OPPORTUNITY_TYPES, ""
    )
    normalized["secondary_types"] = [
        choice
        for value in cleaned.get("secondary_types", [])
        if (choice := normalize_choice(value, OPPORTUNITY_TYPES, ""))
    ]
    changed = [
        name
        for name, value in normalized.items()
        if payload.get(name) is not None and payload[name] != value
    ]
    if changed:
        LOG.warning("条目 %s 分类枚举已降级或规范化：%s", item_id, ", ".join(changed))
    cleaned.update(normalized)
    return cleaned


def classify_item(llm: DeepSeekClient, item: dict) -> dict:
    metrics = item.get("metrics") or {}
    prompt = render_prompt(
        "01-classify",
        platform=item["platform"],
        item_type_cn="评论" if item["item_type"] == "comment" else "帖子",
        title=item.get("title") or "",
        content=item.get("content") or "",
        likes=metrics.get("likes") or 0,
        comments=metrics.get("comments") or 0,
    )
    for attempt in range(2):
        payload = _clean_payload(
            llm.chat_json(prompt, max_tokens=1000), item_id=item.get("id")
        )
        try:
            result = ClassifyResult.model_validate(payload).model_dump()
        except ValidationError as exc:
            if attempt:
                fields = ", ".join(
                    sorted(
                        {str(error["loc"][0]) for error in exc.errors(include_input=False)}
                    )
                )
                raise LLMError(f"分类结果未通过字段校验（{fields}）") from exc
            sleep(0.3)
            continue

        if not result["opportunity_type"] and result["secondary_types"]:
            result["opportunity_type"] = result["secondary_types"][0]
        categories = []
        if result["opportunity_type"]:
            categories.append(result["opportunity_type"])
        if result["primary_domain"]:
            categories.append(result["primary_domain"])
        categories.extend(
            domain
            for domain in result["secondary_domains"]
            if domain not in categories
        )
        result["categories"] = list(dict.fromkeys(categories))
        return result
    raise AssertionError("分类重试循环已结束")
