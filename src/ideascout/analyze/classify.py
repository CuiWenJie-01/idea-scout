from time import sleep
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from ..keywords import COMMENT_PAIN_WORDS
from ..llm import DeepSeekClient, LLMError, render_prompt

AD_WORDS = ("加微信", "私信", "领资料", "扫码", "优惠")


class ClassifyResult(BaseModel):
    relevant: bool = Field(strict=True)
    categories: list[Literal["pain_point", "white_space", "algorithm", "ai"]] = Field(
        default_factory=list,
    )
    problem: str = ""
    scenario: str = ""
    target_user: str = ""
    current_solutions: list[str] = Field(default_factory=list)
    pain_evidence: str = ""
    severity: int = Field(ge=1, le=5, strict=True, default=1)
    tags: list[str] = Field(default_factory=list)
    is_major_app_complaint: bool = False
    major_app: str | None = None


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
        payload = llm.chat_json(prompt, max_tokens=800)
        if payload.get("relevant") is False:
            payload = {
                key: value for key, value in payload.items() if value is not None
            }
        try:
            return ClassifyResult.model_validate(payload).model_dump()
        except ValidationError as exc:
            if attempt:
                raise LLMError("分类结果未通过字段校验") from exc
            sleep(0.3)
    raise AssertionError("分类重试循环已结束")
