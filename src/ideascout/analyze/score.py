import json
import math
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError

from ..llm import DeepSeekClient, LLMError, render_prompt

WEIGHTS = {
    "demand_strength": 0.25,
    "pain_severity": 0.20,
    "solo_feasibility": 0.20,
    "whitespace": 0.15,
    "monetization": 0.15,
    "evidence_quality": 0.05,
}
DimensionScore = Annotated[int, Field(ge=1, le=5, strict=True)]


class ScoreResult(BaseModel):
    title: str
    one_liner: str
    target_user: str
    monetization_hypothesis: str
    why_now: str
    risks: list[str]
    solution_form: Literal[
        "tool", "service", "platform", "content", "hardware", "other"
    ] = "other"
    demand_strength: DimensionScore
    pain_severity: DimensionScore
    solo_feasibility: DimensionScore
    whitespace: DimensionScore
    monetization: DimensionScore
    evidence_quality: DimensionScore
    verdict: Literal["drop", "watch", "promising"]
    reasoning: str


def configured_weights(raw: str) -> dict[str, float]:
    if not raw.strip():
        return WEIGHTS.copy()
    try:
        weights = json.loads(raw)
    except ValueError as exc:
        raise ValueError("SCORE_WEIGHTS 必须是 JSON 对象") from exc
    if (
        not isinstance(weights, dict)
        or weights.keys() != WEIGHTS.keys()
        or any(
            type(value) not in (int, float) or not 0 <= value <= 1
            for value in weights.values()
        )
        or not math.isclose(sum(weights.values()), 1)
    ):
        raise ValueError("SCORE_WEIGHTS 须包含六维权重、每项在 0 到 1 之间且总和为 1")
    return weights


def compute_total_score(scores: dict[str, int], weights: dict[str, float]) -> int:
    return round(sum(scores[key] * weights[key] for key in WEIGHTS) / 5 * 100)


def _score_prompt(need: dict, signals: list[dict]) -> str:
    # 优先取帖子作为代表性证据，并限制每条证据长度。
    ranked = sorted(
        signals,
        key=lambda signal: (
            signal.get("source_kind") == "comment",
            -signal["severity"],
        ),
    )
    evidence = "\n".join(
        f"{signal['problem'][:120]} (严重度:{signal['severity']}, 平台:{signal['platform']}, "
        f"来源:{'评论' if signal.get('source_kind') == 'comment' else '帖子'}, "
        f"原文:{signal.get('pain_evidence', '')[:320]})"
        for signal in ranked[:12]
    )
    platforms = (
        "、".join(sorted({signal["platform"] for signal in signals}))
        if signals
        else need.get("platforms") or ""
    )
    return render_prompt(
        "03-score",
        need_statement=need.get("need_statement")
        or need.get("cluster_key")
        or "",
        audience=need.get("audience") or need.get("target_user") or "",
        job=need.get("job") or need.get("title") or "",
        scenario=need.get("scenario") or "",
        primary_domain=need.get("primary_domain") or "other",
        algorithm_subtype=need.get("algorithm_subtype") or "",
        ai_form=need.get("ai_form") or "",
        theme=need.get("theme") or "other",
        core_signal_count=need.get("core_signal_count")
        or need.get("signal_count")
        or len(signals),
        platforms=platforms,
        first_seen=need.get("first_seen") or "",
        last_seen=need.get("last_seen") or "",
        evidence_list=evidence,
        context_signal_count=need.get("context_signal_count") or 0,
    )


def score_input_hash(
    need: dict, signals: list[dict], weights: dict[str, float]
) -> str:
    # 标题/方案不影响输入指纹，也不反馈到下一次评分。
    inputs = _score_prompt({**need, "title": ""}, signals)
    members = [
        (signal.get("id"), bool(signal.get("is_major_app_complaint")))
        for signal in signals
    ]
    serialized = json.dumps(
        [inputs, weights, members], ensure_ascii=False, sort_keys=True
    )
    return sha256(serialized.encode()).hexdigest()


def score_need(
    llm: DeepSeekClient,
    need: dict,
    signals: list[dict],
    weights: dict[str, float],
) -> dict:
    prompt = _score_prompt({**need, "title": ""}, signals)
    try:
        scores = ScoreResult.model_validate(
            llm.chat_json(prompt, max_tokens=1800)
        ).model_dump()
    except ValidationError as exc:
        raise LLMError("评分结果未通过字段校验") from exc
    signal_count = len(signals)
    if signals and all(signal.get("is_major_app_complaint") for signal in signals):
        scores["solo_feasibility"] = 1
    if scores["solo_feasibility"] == 1:
        scores["verdict"] = "drop"
    elif scores["verdict"] == "promising" and (
        signal_count < 3
        or scores["evidence_quality"] < 2
        or any(
            scores[dimension] < 3
            for dimension in (
                "demand_strength",
                "solo_feasibility",
                "monetization",
            )
        )
    ):
        scores["verdict"] = "watch"
    core_signal_ids = [signal["id"] for signal in signals]
    context_signal_ids = list(need.get("context_signal_ids") or [])
    return {
        **scores,
        "total_score": compute_total_score(scores, weights),
        "need_id": need.get("need_id"),
        "cluster_id": need.get("cluster_id"),
        "category": [
            item
            for item in (
                need.get("primary_domain"),
                *(need.get("secondary_domains") or []),
            )
            if item
        ],
        "primary_domain": need.get("primary_domain") or "other",
        "secondary_domains": need.get("secondary_domains") or [],
        "algorithm_subtype": need.get("algorithm_subtype") or "",
        "ai_form": need.get("ai_form") or "",
        "theme": need.get("theme") or "other",
        "need_statement": need.get("need_statement") or "",
        "signal_count": signal_count,
        "core_signal_count": signal_count,
        "context_signal_count": len(context_signal_ids),
        "core_signal_ids": core_signal_ids,
        "context_signal_ids": context_signal_ids,
        "platforms": sorted({signal["platform"] for signal in signals}),
    }


# v1 兼容名；v2 调用方应使用 score_need。
def score_cluster(
    llm: DeepSeekClient,
    cluster: dict,
    signals: list[dict],
    weights: dict[str, float],
) -> dict:
    need = {
        **cluster,
        "need_id": cluster.get("need_id"),
        "cluster_id": cluster.get("id"),
        "need_statement": cluster.get("need_statement")
        or cluster.get("cluster_key")
        or "",
        "audience": cluster.get("audience") or cluster.get("target_user") or "",
        "job": cluster.get("job") or cluster.get("title") or "",
        "primary_domain": cluster.get("primary_domain") or "other",
        "theme": cluster.get("theme") or "other",
        "core_signal_count": len(signals),
        "context_signal_count": cluster.get("context_signal_count") or 0,
    }
    return score_need(llm, need, signals, weights)
