import json
import logging
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations

from .. import store
from ..keywords import KEYWORD_LIBRARY
from ..llm import DeepSeekClient, LLMBudgetError, LLMError, load_prompt
from .need_profile import CONTEXT_TAGS, NeedScope, need_scope

LOG = logging.getLogger(__name__)
TAG_BATCH_SIZE = 40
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


def _is_general(tag: str) -> bool:
    return "".join(tag.split()).casefold() in STOP_TAGS


def _normalize_batch(
    llm: DeepSeekClient, batch: list[dict], references: list[str]
) -> dict:
    prompt = load_prompt("02-normalize-tags")
    if references:
        prompt += "\n\n已有的规范标签参考：" + json.dumps(
            references, ensure_ascii=False
        )
    prompt += "\n\n待规范化的标签：\n" + json.dumps(batch, ensure_ascii=False)
    mapping = llm.chat_json(prompt, max_tokens=1200).get("canonical_choice")
    if not isinstance(mapping, dict):
        raise LLMError("标签规范化结果缺少 canonical_choice")
    return mapping


def normalize_tags(
    llm: DeepSeekClient,
    conn: sqlite3.Connection,
    tags: dict[str, int],
    *,
    max_batches: int | None = None,
) -> dict[str, str]:
    known = store.tag_mappings(conn)
    common = sorted(tags, key=lambda tag: (-tags[tag], tag))
    unseen = [tag for tag in common if tag not in known and not _is_general(tag)]
    for index in range(0, len(unseen), TAG_BATCH_SIZE):
        if max_batches is not None and index // TAG_BATCH_SIZE >= max_batches:
            break
        reference = list(
            dict.fromkeys(
                known[tag]
                for tag in common
                if tag in known and not _is_general(known[tag])
            )
        )[:80]
        batch = [
            {"tag": tag, "count": tags[tag]}
            for tag in unseen[index : index + TAG_BATCH_SIZE]
        ]
        try:
            mapping = _normalize_batch(llm, batch, reference)
        except LLMBudgetError:
            LOG.warning("标签规范化达到每日调用上限，待处理标签将留到下轮")
            break
        except LLMError as exc:
            LOG.warning("标签规范化失败，使用已有映射与原始标签：%s", exc)
            continue
        now = store.utc_now()
        updates = []
        for item in batch:
            tag = item["tag"]
            canonical = mapping.get(tag)
            if (
                isinstance(canonical, str)
                and 0 < len(canonical.strip()) <= 10
                and "|" not in canonical
            ):
                updates.append((tag, canonical.strip(), now))
        if updates:
            conn.execute("BEGIN")
            with conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO tag_map VALUES (?, ?, ?)", updates
                )
            known = store.tag_mappings(conn)
    return {tag: known.get(tag, tag) for tag in tags}


def effective_tags(tags: list[str], mapping: dict[str, str]) -> set[str]:
    effective = set()
    for raw in tags:
        tag = raw.strip()
        canonical = mapping.get(tag, tag).strip()
        if (
            canonical
            and "|" not in canonical
            and not _is_general(tag)
            and not _is_general(canonical)
        ):
            effective.add(canonical.casefold())
    return effective


@dataclass
class _NeedGroup:
    signals: list[dict]
    core: set[str]
    scope: NeedScope


def _groups(signals: list[dict], mapping: dict[str, str]) -> list[_NeedGroup]:
    groups: list[_NeedGroup] = []
    pair_groups: dict[tuple[str, str], set[int]] = defaultdict(set)
    for signal in signals:
        tags = sorted(effective_tags(signal["tags"], mapping))
        if len(tags) < 2:
            continue
        core = set(tags) - CONTEXT_TAGS
        scope = need_scope(signal)
        pairs = list(combinations(tags, 2))
        candidates = {index for pair in pairs for index in pair_groups[pair]}
        best = max(
            (
                index
                for index in candidates
                if groups[index].scope.compatible(scope)
                and (groups[index].core & core or groups[index].scope.same_need(scope))
            ),
            key=lambda index: (
                groups[index].scope.same_need(scope),
                len(groups[index].core & core),
                -index,
            ),
            default=None,
        )
        if best is None:
            best = len(groups)
            groups.append(_NeedGroup([signal], core, scope))
        else:
            group = groups[best]
            group.signals.append(signal)
            group.core.intersection_update(core)
            group.scope = group.scope.with_evidence(scope)
        for pair in pairs:
            pair_groups[pair].add(best)
    return groups


def cluster_topic(signals: list[dict], mapping: dict[str, str]) -> str:
    counts = Counter(
        tag for signal in signals for tag in effective_tags(signal["tags"], mapping)
    )
    repeated = sorted(
        (tag for tag in counts if counts[tag] >= 2), key=lambda tag: (-counts[tag], tag)
    )
    return "、".join(repeated[:5])


def cluster_signals(conn: sqlite3.Connection, cluster_id: int) -> list[dict]:
    return store._rows(
        conn,
        """
        SELECT s.*, r.platform, r.url, r.parent_id, r.fetched_at
        FROM signals AS s JOIN raw_items AS r ON r.id = s.raw_item_id
        WHERE s.cluster_id = ? ORDER BY s.id
        """,
        (cluster_id,),
    )


def _group_stats(members: list[dict]) -> tuple:
    category_counts = Counter(cat for member in members for cat in member["categories"])
    categories = sorted(
        (cat for cat in KEYWORD_LIBRARY if cat in category_counts),
        key=category_counts.get,
        reverse=True,
    )
    times = [member["fetched_at"] for member in members]
    return (
        categories,
        len(members),
        len({member["platform"] for member in members}),
        min(times),
        max(times),
    )


def _retire_clusters(conn: sqlite3.Connection, cluster_ids: set[int]) -> None:
    if not cluster_ids:
        return
    referenced = {
        row[0]
        for row in conn.execute(
            "SELECT cluster_id FROM opportunities UNION SELECT cluster_id FROM feedback "
            "UNION SELECT cluster_id FROM published_cards"
        )
    }
    for cluster_id in sorted(cluster_ids):
        if cluster_id in referenced:
            conn.execute(
                """
                UPDATE clusters SET status='archived', signal_count=0, platform_count=0, updated_at=?
                WHERE id=? AND status <> 'archived'
                """,
                (store.utc_now(), cluster_id),
            )
        else:
            conn.execute("DELETE FROM clusters WHERE id = ?", (cluster_id,))


def _group_identity(
    conn: sqlite3.Connection,
    group: _NeedGroup,
    by_anchor: dict[int, dict],
    first_sent: dict[int, str],
) -> int | None:
    candidates = []
    for member in group.signals:
        identity = by_anchor.get(member["id"])
        if identity and group.scope.compatible(
            NeedScope(identity["audience"], identity["intent"])
        ):
            candidates.append(identity)
    if candidates:
        identity = min(
            candidates, key=lambda row: (first_sent.get(row["id"], "9999"), row["id"])
        )
        anchor = identity["anchor_signal_id"]
        if (identity["audience"] or not group.scope.audience) and (
            identity["intent"] or not group.scope.intent
        ):
            return identity["id"]
    elif len(group.signals) >= 2:
        anchor = next(
            (member["id"] for member in group.signals if member["id"] not in by_anchor),
            None,
        )
        if anchor is None:
            return None
    else:
        return None
    return store.upsert_opportunity_identity(
        conn, anchor, group.scope.audience, group.scope.intent
    )


def rebuild_clusters(conn: sqlite3.Connection) -> dict[str, int]:
    """按全库相关信号重算需求簇，并保留长期机会身份和历史引用。"""
    changed = {}
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        conn.execute("""
            UPDATE signals SET cluster_id=NULL
            WHERE cluster_id IS NOT NULL AND (is_relevant <> 1 OR status <> 'analyzed')
        """)
        mapping = store.tag_mappings(conn)
        signals = store.analyzed_signals(conn)
        by_anchor = {
            row["anchor_signal_id"]: row
            for row in store._rows(
                conn,
                "SELECT * FROM opportunity_identities WHERE anchor_signal_id IS NOT NULL",
            )
        }
        first_sent = dict(
            conn.execute("""
            SELECT ci.identity_id,MIN(p.sent_at) FROM published_cards AS p
            JOIN card_identities AS ci ON ci.card_id=p.card_id GROUP BY ci.identity_id
        """)
        )
        current = {
            row["id"]: row for row in store._rows(conn, "SELECT * FROM clusters")
        }
        current_keys = {row["cluster_key"]: row["id"] for row in current.values()}
        previous_members = defaultdict(set)
        for signal in signals:
            if signal["cluster_id"] is not None:
                previous_members[signal["cluster_id"]].add(signal["id"])
        legacy_anchors = {
            min(members): cid
            for cid, members in previous_members.items()
            if cid in current and not current[cid]["cluster_key"].startswith("overlap:")
        }
        new_assignments = {}
        active_ids = set()
        for group in _groups(signals, mapping):
            members = group.signals
            anchor = members[0]["id"]
            key = f"overlap:{anchor}"
            cluster_id = current_keys.get(key, legacy_anchors.get(anchor))
            member_ids = {member["id"] for member in members}
            aggregates = _group_stats(members)
            if cluster_id is None:
                cluster_id = store.upsert_cluster(conn, key, *aggregates)
                changed[key] = cluster_id
            else:
                old = current[cluster_id]
                old_aggregates = (
                    old["categories"],
                    old["signal_count"],
                    old["platform_count"],
                    old["first_seen"],
                    old["last_seen"],
                )
                if old["cluster_key"] != key:
                    conn.execute(
                        "UPDATE clusters SET cluster_key=? WHERE id=?",
                        (key, cluster_id),
                    )
                if (
                    old["cluster_key"] != key
                    or old_aggregates != aggregates
                    or previous_members[cluster_id] != member_ids
                    or old["status"] == "archived"
                ):
                    store.upsert_cluster(conn, key, *aggregates)
                    if old["status"] == "archived":
                        store.update_cluster_meta(
                            conn, cluster_id, status="new", title=""
                        )
                    changed[key] = cluster_id
            active_ids.add(cluster_id)
            store.set_cluster_identity(
                conn, cluster_id, _group_identity(conn, group, by_anchor, first_sent)
            )
            new_assignments.update(dict.fromkeys(member_ids, cluster_id))
        conn.executemany(
            "UPDATE signals SET cluster_id=? WHERE id=?",
            [
                (new_assignments.get(signal["id"]), signal["id"])
                for signal in signals
                if new_assignments.get(signal["id"]) != signal["cluster_id"]
            ],
        )
        _retire_clusters(conn, current.keys() - active_ids)
    return changed


def assign_clusters(conn: sqlite3.Connection, signals: list[dict]) -> dict[str, int]:
    return rebuild_clusters(conn) if signals else {}


def cluster_metrics(conn: sqlite3.Connection) -> dict[str, int]:
    mapping = store.tag_mappings(conn)
    unclustered = store.signals_without_cluster(conn)
    return {
        "unclustered_signals": len(unclustered),
        "single_tag_signals": sum(
            len(effective_tags(signal["tags"], mapping)) == 1 for signal in unclustered
        ),
        "singleton_clusters": conn.execute(
            "SELECT COUNT(*) FROM clusters WHERE signal_count=1"
        ).fetchone()[0],
    }
