import json
import logging
import sqlite3
from collections import Counter, defaultdict
from itertools import combinations

from .. import store
from ..evidence import distinct_core_signals
from ..llm import DeepSeekClient, LLMBudgetError, LLMError, load_prompt
from .taxonomy import (
    CONTEXT_TAGS,
    STOP_TAGS,
    NeedProfile,
    merge_profiles,
    profile_from_signal,
    text_similarity,
)

LOG = logging.getLogger(__name__)
TAG_BATCH_SIZE = 40

# 兼容导出；新代码从 taxonomy 读取。
_STOP_TAGS = STOP_TAGS
_CONTEXT_TAGS = CONTEXT_TAGS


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
        tag = str(raw).strip()
        canonical = mapping.get(tag, tag).strip()
        if (
            canonical
            and "|" not in canonical
            and not _is_general(tag)
            and not _is_general(canonical)
        ):
            effective.add(canonical.casefold())
    return effective


def cluster_key(tags: list[str], tag_map: dict[str, str] | None = None) -> str:
    """v1 兼容：完整标签集合 key。新聚类不再用它做身份。"""
    mapping = tag_map or {}
    canonical = sorted(
        {
            mapping.get(raw_tag, raw_tag)
            for tag in tags
            if (raw_tag := str(tag).strip()) and "|" not in raw_tag
        }
    )
    return "|".join(canonical) if len(canonical) >= 2 else ""


def cluster_signals(conn: sqlite3.Connection, cluster_id: int) -> list[dict]:
    return store._rows(
        conn,
        f"""
        SELECT s.*, r.url, r.parent_id, r.fetched_at, {store.POST_EVIDENCE_COLUMNS}
        FROM signals AS s JOIN raw_items AS r ON r.id = s.raw_item_id
        WHERE s.cluster_id = ? ORDER BY s.id
    """,
        (cluster_id,),
    )


def _profiles_for(
    signals: list[dict], mapping: dict[str, str]
) -> dict[int, NeedProfile]:
    profiles = {}
    for signal in signals:
        profile = profile_from_signal(signal)
        profile.tags = effective_tags(signal.get("tags") or [], mapping)
        profiles[int(signal["id"])] = profile
    return profiles


def _group_candidates(signals: list[dict], profiles: dict[int, NeedProfile]):
    candidates = []
    for left, right in combinations(signals, 2):
        left_id, right_id = int(left["id"]), int(right["id"])
        a, b = profiles[left_id], profiles[right_id]
        shared = a.tags & b.tags
        if not shared:
            continue
        job_sim = text_similarity(a.job, b.job)
        if len(shared) < 2 and not (len(shared) >= 1 and job_sim >= 0.70):
            continue
        if not a.compatible(b):
            continue
        score = a.merge_score(b)
        if score >= 0.50:
            candidates.append((score, left_id, right_id))
    candidates.sort(reverse=True)
    return candidates


def _group_by_tags_and_profile(
    signals: list[dict], profiles: dict[int, NeedProfile]
) -> list[list[dict]]:
    by_id = {int(signal["id"]): signal for signal in signals}
    parent = {signal_id: signal_id for signal_id in by_id}
    rank = {signal_id: 0 for signal_id in by_id}
    group_profile = {signal_id: profiles[signal_id] for signal_id in by_id}

    def find(value: int) -> int:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: int, right: int) -> int:
        left_root, right_root = find(left), find(right)
        if left_root == right_root:
            return left_root
        if rank[left_root] < rank[right_root]:
            left_root, right_root = right_root, left_root
        parent[right_root] = left_root
        if rank[left_root] == rank[right_root]:
            rank[left_root] += 1
        group_profile[left_root] = merge_profiles(
            [group_profile[left_root], group_profile[right_root]]
        )
        return left_root

    for score, left_id, right_id in _group_candidates(signals, profiles):
        left_root, right_root = find(left_id), find(right_id)
        if left_root == right_root:
            continue
        if not group_profile[left_root].should_merge(group_profile[right_root]):
            continue
        # 合并后再核对一次共享标签/分数，避免链式误合并。
        merged = merge_profiles(
            [group_profile[left_root], group_profile[right_root]]
        )
        if merged.merge_score(group_profile[right_root]) < 0.45:
            continue
        union(left_root, right_root)

    groups: dict[int, list[dict]] = defaultdict(list)
    for signal_id, signal in by_id.items():
        groups[find(signal_id)].append(signal)
    return list(groups.values())


def _roles_for_group(
    members: list[dict], profiles: dict[int, NeedProfile], profile: NeedProfile
) -> tuple[list[dict], list[dict]]:
    core, context = [], []
    for signal in members:
        signal_id = int(signal["id"])
        member = profiles[signal_id]
        same_scope = (
            member.primary_domain == profile.primary_domain
            and member.theme == profile.theme
            and (
                text_similarity(member.job, profile.job) >= 0.35
                or text_similarity(member.need_statement, profile.need_statement)
                >= 0.35
            )
        )
        if same_scope:
            core.append(signal)
        else:
            context.append(signal)
    return core, context


def _need_profile(row: dict) -> NeedProfile:
    return NeedProfile(
        audience=row.get("audience") or "",
        job=row.get("job") or "",
        scenario=row.get("scenario") or "",
        need_statement=row.get("need_statement") or "",
        primary_domain=row.get("primary_domain") or "other",
        secondary_domains=row.get("secondary_domains") or [],
        algorithm_subtype=row.get("algorithm_subtype") or "",
        ai_form=row.get("ai_form") or "",
        theme=row.get("theme") or "other",
        tags=set(),
    )


def _match_need(
    group_profile: NeedProfile,
    member_ids: set[int],
    needs: list[dict],
    evidence: dict[int, set[int]],
) -> tuple[dict | None, dict | None]:
    """返回可继承的 need，以及在无匹配时可用的拆分父 need。"""
    best = None
    best_key = (False, 0, 0.0, 0)
    split_parent = None
    split_key = (0, 0.0, 0)
    for need in needs:
        need_id = int(need["id"])
        need_ids = evidence.get(need_id, set())
        shared = len(member_ids & need_ids)
        containment = shared / max(1, min(len(member_ids), len(need_ids)))
        need_profile = _need_profile(need)
        if not group_profile.compatible(need_profile):
            candidate_split_key = (shared, containment, -need_id)
            if shared >= 2 and candidate_split_key > split_key:
                split_parent, split_key = need, candidate_split_key
            continue

        matches_evidence = shared >= 2 and containment >= 0.5
        matches_profile = (
            text_similarity(group_profile.job, need_profile.job) >= 0.70
            and text_similarity(group_profile.audience, need_profile.audience) >= 0.50
        )
        if matches_evidence or matches_profile:
            similarity = group_profile.merge_score(need_profile)
            candidate_key = (matches_evidence, shared, similarity, -need_id)
            if candidate_key > best_key:
                best, best_key = need, candidate_key
    return best, split_parent


def _merge_tags(groups: list[list[dict]], mapping: dict[str, str]) -> set[str]:
    tags = set()
    for group in groups:
        for signal in group:
            tags |= effective_tags(signal.get("tags") or [], mapping)
    return tags


def _aggregate_need(
    conn: sqlite3.Connection,
    group: list[dict],
    profiles: dict[int, NeedProfile],
    profile: NeedProfile,
) -> dict:
    core, context = _roles_for_group(group, profiles, profile)
    core = distinct_core_signals(core)
    times = [signal.get("fetched_at") for signal in group if signal.get("fetched_at")]
    categories = [
        category
        for signal in core
        for category in (signal.get("categories") or [])
    ]
    ordered = [item for item, _ in Counter(categories).most_common()]
    return {
        "profile": profile,
        "core": core,
        "context": context,
        "signal_count": len(group),
        "core_count": len(core),
        "context_count": len(context),
        "platform_count": len({signal.get("platform") for signal in group}),
        "first_seen": min(times) if times else None,
        "last_seen": max(times) if times else None,
        "categories": ordered,
    }


def rebuild_needs(conn: sqlite3.Connection) -> dict:
    """全库重算需求组，匹配/创建 needs，更新 clusters 与 need_evidence。"""
    stats = {
        "needs_active": 0,
        "needs_new": 0,
        "needs_split": 0,
        "needs_archived": 0,
        "clusters": 0,
        "core_signals": 0,
        "context_signals": 0,
        "unclustered_signals": 0,
        "singleton_needs": 0,
    }
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        mapping = store.tag_mappings(conn)
        signals = store.analyzed_signals(conn)
        profiles = _profiles_for(signals, mapping)
        raw_groups = _group_by_tags_and_profile(signals, profiles)

        prepared = []
        for group in raw_groups:
            profile = merge_profiles([profiles[int(signal["id"])] for signal in group])
            aggregate = _aggregate_need(conn, group, profiles, profile)
            prepared.append(aggregate)

        needs = store.active_needs(conn)
        evidence = {
            int(need["id"]): {
                int(row["signal_id"]) for row in store.need_evidence(conn, need["id"])
            }
            for need in needs
        }
        assigned: dict[int, list[dict]] = defaultdict(list)
        new_needs: list[dict] = []
        for aggregate in prepared:
            if aggregate["core_count"] < 2:
                stats["unclustered_signals"] += len(aggregate["core"]) + len(
                    aggregate["context"]
                )
                continue
            member_ids = {int(signal["id"]) for signal in aggregate["core"]}
            match, split_parent = _match_need(
                aggregate["profile"], member_ids, needs, evidence
            )
            if match is None:
                aggregate["parent_need_id"] = (
                    int(split_parent["id"]) if split_parent is not None else None
                )
                aggregate["relation"] = "split" if split_parent is not None else ""
                new_needs.append(aggregate)
                continue
            assigned[int(match["id"])].append(aggregate)

        for aggregate in new_needs:
            profile = aggregate["profile"]
            now = store.utc_now()
            need_id = store.upsert_need(
                conn,
                {
                    **profile.__dict__,
                    "secondary_domains": profile.secondary_domains,
                    "parent_need_id": aggregate.get("parent_need_id"),
                    "relation": aggregate.get("relation") or "",
                    "first_seen": aggregate["first_seen"],
                    "last_seen": aggregate["last_seen"],
                    "core_signal_count": aggregate["core_count"],
                    "context_signal_count": aggregate["context_count"],
                    "created_at": now,
                },
            )
            if aggregate.get("parent_need_id"):
                store.add_need_lineage(
                    conn, need_id, aggregate["parent_need_id"], "split"
                )
                stats["needs_split"] += 1
            stats["needs_new"] += 1
            assigned[need_id].append(aggregate)

        active_ids = set()
        for need_id, aggregates in assigned.items():
            core = distinct_core_signals(
                signal for item in aggregates for signal in item["core"]
            )
            context = [signal for item in aggregates for signal in item["context"]]
            profile = merge_profiles(
                [profiles[int(signal["id"])] for signal in core]
            )
            first_seen = min(
                (signal.get("fetched_at") for signal in core if signal.get("fetched_at")),
                default=None,
            )
            last_seen = max(
                (signal.get("fetched_at") for signal in core if signal.get("fetched_at")),
                default=None,
            )
            categories = [
                category
                for signal in core
                for category in (signal.get("categories") or [])
            ]
            categories = [item for item, _ in Counter(categories).most_common()]
            store.update_need_profile(
                conn,
                need_id,
                {
                    "primary_domain": profile.primary_domain,
                    "secondary_domains_json": json.dumps(
                        profile.secondary_domains, ensure_ascii=False
                    ),
                    "algorithm_subtype": profile.algorithm_subtype,
                    "ai_form": profile.ai_form,
                    "theme": profile.theme,
                    "audience": profile.audience,
                    "job": profile.job,
                    "scenario": profile.scenario,
                    "need_statement": profile.need_statement,
                    "first_seen": first_seen,
                    "last_seen": last_seen,
                    "core_signal_count": len(core),
                    "context_signal_count": len(context),
                    "status": "active",
                },
            )
            cluster_id = store.upsert_cluster_for_need(
                conn,
                need_id,
                categories,
                len(core) + len(context),
                len(core),
                len(context),
                len({signal.get("platform") for signal in core}),
                first_seen,
                last_seen,
            )
            active_ids.add(need_id)
            conn.execute(
                "UPDATE clusters SET status='archived', updated_at=? WHERE need_id=? AND id<>? AND status<>'archived'",
                (store.utc_now(), need_id, cluster_id),
            )
            member_rows = [
                {
                    "signal_id": int(signal["id"]),
                    "role": "core",
                    "first_seen": signal.get("fetched_at"),
                    "last_seen": signal.get("fetched_at"),
                }
                for signal in core
            ] + [
                {
                    "signal_id": int(signal["id"]),
                    "role": "context",
                    "first_seen": signal.get("fetched_at"),
                    "last_seen": signal.get("fetched_at"),
                }
                for signal in context
            ]
            store.replace_need_evidence(conn, need_id, member_rows)
            conn.executemany(
                "UPDATE signals SET cluster_id=? WHERE id=?",
                [(cluster_id, signal["id"]) for signal in core + context],
            )
            stats["core_signals"] += len(core)
            stats["context_signals"] += len(context)
            if len(core) + len(context) == 1:
                stats["singleton_needs"] += 1

        clustered_ids = {
            int(signal["id"])
            for aggregates in assigned.values()
            for item in aggregates
            for signal in item["core"] + item["context"]
        }
        stats["unclustered_signals"] += sum(
            1 for signal in signals if int(signal["id"]) not in clustered_ids
        )
        stats["needs_active"] = len(active_ids)

        # 没有当前组的旧 need 归档；对应 cluster 也归档。
        for need in needs:
            need_id = int(need["id"])
            if need_id in active_ids:
                continue
            store.archive_need(conn, need_id)
            conn.execute(
                "UPDATE clusters SET status='archived', updated_at=? WHERE need_id=? AND status<>'archived'",
                (store.utc_now(), need_id),
            )
            stats["needs_archived"] += 1

        stats["clusters"] = conn.execute(
            "SELECT COUNT(*) FROM clusters WHERE status<>'archived'"
        ).fetchone()[0]
    return stats


def assign_clusters(conn: sqlite3.Connection, signals: list[dict]) -> dict[str, int]:
    """兼容旧调用；v2 每轮重算全库需求组。"""
    if not signals:
        return {}
    result = rebuild_needs(conn)
    return {"needs": result["needs_active"], "clusters": result["clusters"]}


def cluster_topic(signals: list[dict], mapping: dict[str, str]) -> str:
    counts = Counter(
        tag for signal in signals for tag in effective_tags(signal["tags"], mapping)
    )
    repeated = sorted(
        (tag for tag in counts if counts[tag] >= 2),
        key=lambda tag: (-counts[tag], tag),
    )
    return "、".join(repeated[:5])


def needs_needing_score(
    conn: sqlite3.Connection, min_core: int = 2
) -> list[dict]:
    return store.needs_needing_score(conn, min_core)


def cluster_metrics(conn: sqlite3.Connection) -> dict:
    mapping = store.tag_mappings(conn)
    unclustered = store.signals_without_cluster(conn)
    return {
        "needs_active": conn.execute(
            "SELECT COUNT(*) FROM needs WHERE status='active'"
        ).fetchone()[0],
        "unclustered_signals": len(unclustered),
        "single_tag_signals": sum(
            len(effective_tags(signal["tags"], mapping)) == 1
            for signal in unclustered
        ),
        "singleton_needs": conn.execute(
            """SELECT COUNT(*) FROM needs AS n JOIN clusters AS c
               ON c.need_id=n.id AND c.cluster_key='need:'||n.id
               WHERE n.status='active' AND c.signal_count=1"""
        ).fetchone()[0],
        "score_candidates": len(store.needs_needing_score(conn)),
    }


# v1 兼容名；旧测试/迁移脚本仍可调用。
rebuild_clusters = rebuild_needs
