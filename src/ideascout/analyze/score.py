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


def _score_prompt(cluster: dict, signals: list[dict]) -> str:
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
    return render_prompt(
        "03-score",
        cluster_title=cluster.get("topic")
        or cluster.get("title")
        or cluster["cluster_key"],
        categories="、".join(cluster["categories"]),
        signal_count=cluster["signal_count"],
        platforms="、".join(sorted({signal["platform"] for signal in signals})),
        first_seen=cluster["first_seen"],
        last_seen=cluster["last_seen"],
        evidence_list=evidence,
    )


def score_input_hash(
    cluster: dict, signals: list[dict], weights: dict[str, float]
) -> str:
    # 评分生成的标题不影响输入指纹，也不反馈到下一次评分。
    inputs = _score_prompt({**cluster, "title": ""}, signals)
    members = [
        (signal.get("id"), bool(signal.get("is_major_app_complaint")))
        for signal in signals
    ]
    serialized = json.dumps(
        [inputs, weights, members], ensure_ascii=False, sort_keys=True
    )
    return sha256(serialized.encode()).hexdigest()


def score_cluster(
    llm: DeepSeekClient,
    cluster: dict,
    signals: list[dict],
    weights: dict[str, float],
) -> dict:
    prompt = _score_prompt({**cluster, "title": ""}, signals)
    try:
        scores = ScoreResult.model_validate(
            llm.chat_json(prompt, max_tokens=1500)
        ).model_dump()
    except ValidationError as exc:
        raise LLMError("评分结果未通过字段校验") from exc
    if signals and all(signal.get("is_major_app_complaint") for signal in signals):
        scores["solo_feasibility"] = 1
    if scores["solo_feasibility"] == 1:
        scores["verdict"] = "drop"
    elif scores["verdict"] == "promising" and (
        cluster["signal_count"] < 3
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
    return {
        **scores,
        "total_score": compute_total_score(scores, weights),
        "cluster_id": cluster["id"],
        "category": cluster["categories"],
        "signal_count": cluster["signal_count"],
        "platforms": sorted({signal["platform"] for signal in signals}),
    }
