from collections import defaultdict
from collections.abc import Iterable
from hashlib import sha256
from unicodedata import normalize

from .analyze.taxonomy import normalize_text


def post_text_fingerprint(title: str, content: str) -> str:
    """原帖文案指纹沿用 NFC 与空白规范化规则。"""
    text = " ".join(normalize("NFC", f"{title}\n{content}").split())
    return sha256(text.encode()).hexdigest() if text else ""


def _author_and_text(signal: dict) -> tuple[tuple[str, str], str] | None:
    platform = signal.get("platform")
    author = str(signal.get("post_author_id") or "").strip()
    if not platform or not author or author == "0":
        return None
    text = normalize_text(f"{signal.get('title') or ''} {signal.get('content') or ''}")
    return ((platform, author), text) if text else None


def _within_one_edit(left: str, right: str) -> bool:
    if len(left) > len(right):
        left, right = right, left
    if len(right) - len(left) > 1:
        return False
    for index, (a, b) in enumerate(zip(left, right)):
        if a != b:
            skip_left = 1 if len(left) == len(right) else 0
            return left[index + skip_left:] == right[index + 1:]
    return True


class PostEvidenceIndex:
    """按精确指纹及同平台账号的近重复文案匹配原帖。"""

    def __init__(self, signals: Iterable[dict] = ()):
        self._fingerprints: set[str] = set()
        self._author_texts: dict[tuple[str, str], set[str]] = defaultdict(set)
        for signal in signals:
            self.add(signal)

    def add(self, signal: dict) -> None:
        if fingerprint := signal.get("post_text_fingerprint"):
            self._fingerprints.add(fingerprint)
        if post := _author_and_text(signal):
            author, text = post
            self._author_texts[author].add(text)

    def matches(self, signal: dict) -> bool:
        if signal.get("post_text_fingerprint") in self._fingerprints:
            return True
        post = _author_and_text(signal)
        if post is None:
            return False
        author, text = post
        return any(
            _within_one_edit(text, existing)
            for existing in self._author_texts.get(author, ())
        )


def distinct_core_signals(signals: Iterable[dict]) -> list[dict]:
    """按输入顺序保留每份独立原帖文案的第一条证据。"""
    seen = PostEvidenceIndex()
    distinct = []
    for signal in signals:
        if seen.matches(signal):
            continue
        seen.add(signal)
        distinct.append(signal)
    return distinct
