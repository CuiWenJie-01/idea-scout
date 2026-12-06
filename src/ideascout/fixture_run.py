"""使用合成数据和 MockTransport 试跑日报。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .config import Settings
from .keywords import PLATFORM_COUNTS
from .pipeline import _run_pipeline


def _handle(request: httpx.Request) -> httpx.Response:
    host, path = request.url.host, request.url.path
    if host == "crawler.invalid":
        if path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/api/v1/scrape":
            body = json.loads(request.content)
            return httpx.Response(202, json={"job_id": body["platform"]})
        if (
            path.startswith("/api/v1/jobs/")
            and (platform := path.removeprefix("/api/v1/jobs/")) in PLATFORM_COUNTS
        ):
            items = [
                {
                    "id": str(index),
                    "platform": platform,
                    "item_type": kind,
                    "content": content,
                    "parent_id": "1" if kind == "comment" else None,
                    "url": ""
                    if kind == "comment"
                    else f"https://evidence.invalid/{platform}/{index}",
                }
                for index, (kind, content) in enumerate(
                    [
                        (
                            "post",
                            "多张银行卡手动对账太难用了，希望记账工具能自动同步。",
                        ),
                        ("post", "换了几个记账工具都没有多账户同步，月底要逐笔对。"),
                        ("comment", "希望多账户流水能自动导入，手动对账太费时间。"),
                        ("post", "今天晚上下雨，附近这家小馆子的汤很好喝。"),
                        ("comment", "这个图里的背景色看起来很漂亮呀。"),
                    ],
                    1,
                )
            ]
            return httpx.Response(200, json={"status": "success", "result": items})
    if host == "deepseek.invalid" and path == "/chat/completions":
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"]
        if body["max_tokens"] == 1000:
            evidence = next(
                line[3:] for line in prompt.splitlines() if line.startswith("正文:")
            )
            result = {"relevant": "手动对账" in evidence or "逐笔对" in evidence}
            if result["relevant"]:
                result.update(
                    opportunity_type="pain_point",
                    primary_domain="other",
                    theme="productivity",
                    categories=["pain_point", "other"],
                    problem="多账户流水需手工对账",
                    target_user="多账户记账用户",
                    job="自动汇总多账户流水",
                    scenario="月底逐笔核对多张银行卡流水",
                    need_statement="多账户记账用户需要自动汇总流水，减少月底手工对账",
                    severity=4,
                    tags=["记账", "多账户"],
                    pain_evidence=evidence,
                    category_reason="核心是记账工作流，不是算法或 AI",
                )
        elif body["max_tokens"] == 1200:
            result = {
                "canonical_choice": {
                    tag: tag for tag in ("记账", "多账户", "流水同步", "自动导入")
                },
            }
        elif body["max_tokens"] == 1800:
            result = {
                "title": "多账户记账同步",
                "one_liner": "自动汇总多账户流水，减少月底手工对账。",
                "target_user": "多账户记账用户",
                "monetization_hypothesis": "高级同步功能按月订阅。",
                "why_now": "多账户用户在不同场景反复手工对账。",
                "risks": ["银行流水导入兼容性"],
                "solution_form": "tool",
                "demand_strength": 4,
                "pain_severity": 4,
                "solo_feasibility": 5,
                "whitespace": 3,
                "monetization": 4,
                "evidence_quality": 3,
                "verdict": "promising",
                "reasoning": "多条信号重复描述跨账户手动对账的成本。",
            }
        else:
            raise AssertionError("未知提示词")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps(result, ensure_ascii=False)}}
                ],
                "usage": {"total_tokens": 100},
            },
        )
    raise AssertionError("未知 fixture 请求")


def run_fixture(settings: Settings, limit: int | None) -> dict:
    with TemporaryDirectory(prefix="ideascout-fixture-") as directory:
        offline = settings.model_copy(
            update={
                "gatecrawler_base_url": "http://crawler.invalid",
                "deepseek_base_url": "https://deepseek.invalid",
                "db_path": str(Path(directory) / "ideascout.db"),
            }
        )
        print("离线演示 · 合成数据")
        return _run_pipeline(
            offline, True, limit, transport=httpx.MockTransport(_handle)
        )
