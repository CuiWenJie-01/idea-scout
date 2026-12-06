import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from ..analyze.need_profile import NeedScope

TITLE_ENDING = re.compile(
    r"(?:小程序|应用程序|应用|app|软件|工具|助手|平台|系统|解决方案|服务)+$"
)
TITLE_JOIN = re.compile(r"以及|与|和|及|、|[+/]")


def _text_key(text: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKC", text).casefold()
        if char.isalnum()
    )


def _title_key(title: str) -> str:
    return TITLE_ENDING.sub("", _text_key(title))


@dataclass(frozen=True)
class CardIdentity:
    cluster_id: int
    title: str
    head: str
    summary: str
    signal_ids: frozenset[int]
    opportunity_ids: frozenset[int]
    scope: NeedScope

    @classmethod
    def from_card(
        cls,
        card: dict,
        signal_ids: list[int],
        opportunity_ids: set[int] | None = None,
    ) -> "CardIdentity":
        title = unicodedata.normalize("NFKC", card["title"])
        identities = set(opportunity_ids or ())
        if identity := card.get("opportunity_identity_id"):
            identities.add(identity)
        return cls(
            card["cluster_id"],
            _title_key(title),
            _title_key(TITLE_JOIN.split(title, 1)[0]),
            _text_key(card.get("one_liner") or ""),
            frozenset(signal_ids),
            frozenset(identities),
            NeedScope(
                card.get("opportunity_audience") or "",
                card.get("opportunity_intent") or "",
            ),
        )

    def matches(self, other: "CardIdentity") -> bool:
        if not self.scope.compatible(other.scope):
            return False
        if self.opportunity_ids & other.opportunity_ids:
            return True
        if self.title and self.title == other.title:
            return True

        # 背填不完整的旧卡回退到簇号和证据。两个已知的不同身份可能来自拆簇，
        # 旧合并簇的宽泛证据不能代表拆开的需求已经发过。
        if not (self.opportunity_ids and other.opportunity_ids):
            if self.cluster_id == other.cluster_id:
                return True
            shared = len(self.signal_ids & other.signal_ids)
            if shared >= 2 and shared * 2 >= min(
                len(self.signal_ids), len(other.signal_ids)
            ):
                return True

        # 跨簇的近似措辞同时检查标题与需求描述，避免只凭常见字词合并。
        if min(len(self.title), len(other.title)) < 6:
            return False
        same_head = self.head == other.head and len(self.head) >= 6
        similar_title = SequenceMatcher(None, self.title, other.title).ratio() >= 0.84
        return (
            (same_head or similar_title)
            and min(len(self.summary), len(other.summary)) >= 8
            and SequenceMatcher(None, self.summary, other.summary).ratio() >= 0.56
        )
