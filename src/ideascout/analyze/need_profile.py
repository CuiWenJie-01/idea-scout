"""用明确的目标人群和诉求约束标签聚类。"""

import re
from dataclasses import dataclass

# 这些规则只在措辞明确时给出约束，普通标签仍负责召回其他领域的需求。
INTENTS = (
    (
        "creator",
        "traffic_diagnosis",
        re.compile(r"限流|封流|无违规.{0,8}不被推|不知.{0,8}自查.{0,5}恢复"),
    ),
    (
        "creator",
        "account_startup",
        re.compile(
            r"起号|新[号账][^。]{0,14}(流量|涨粉|推荐|播放量)|冷启动|新手.{0,8}(涨粉|流量)"
        ),
    ),
    (
        "viewer",
        "recommendation_privacy",
        re.compile(r"侵犯隐私|推荐.{0,10}隐私|算法.{0,10}隐私"),
    ),
    (
        "viewer",
        "feed_control",
        re.compile(r"刷到|想看的|推荐.{0,10}(不准|不智能)|信息茧房"),
    ),
)
AUDIENCES = (
    ("creator", re.compile(r"创作者|博主|自媒体|UP主|up主|内容运营")),
    ("viewer", re.compile(r"观众|内容消费者|普通浏览者|视频观看者")),
)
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


@dataclass(frozen=True)
class NeedScope:
    audience: str = ""
    intent: str = ""

    def compatible(self, other: "NeedScope") -> bool:
        return (
            not self.audience or not other.audience or self.audience == other.audience
        ) and (not self.intent or not other.intent or self.intent == other.intent)

    def with_evidence(self, other: "NeedScope") -> "NeedScope":
        return NeedScope(self.audience or other.audience, self.intent or other.intent)

    def same_need(self, other: "NeedScope") -> bool:
        return bool(self.audience and self.intent and self == other)


def need_scope(signal: dict) -> NeedScope:
    problem = signal.get("problem") or ""
    for audience, intent, pattern in INTENTS:
        if pattern.search(problem):
            return NeedScope(audience, intent)
    target = signal.get("target_user") or ""
    roles = [role for role, pattern in AUDIENCES if pattern.search(target)]
    return NeedScope(roles[0]) if len(roles) == 1 else NeedScope()
