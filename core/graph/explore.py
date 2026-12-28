# -*- coding: utf-8 -*-
"""图谱实体探索（Agent Pull 辅助）。

从可见图谱条目切入，做 1..2 跳邻域遍历并返回关系边与证据片段，
严格继承会话、严格人格策略与 NSFW 隔离红线。
"""
from __future__ import annotations

from typing import Any

from .model import canonicalize, is_nsfw_entry


def _collect_visible_graph_scope(
    graph_store: Any,
    *,
    session_id: str,
    persona: str,
    policy: int,
    include_nsfw: bool,
) -> tuple[list[Any], set[int], set[int], set[str]]:
    """筛出当前会话可见的图谱条目、source_memory_id 与实体节点集合。"""
    strict = int(policy or 0) >= 2
    exclude_nsfw = not bool(include_nsfw)
    entries_map = getattr(graph_store, "entries", None) or {}
    entry_nodes_map = getattr(graph_store, "entry_nodes", None) or {}

    visible_entries: list[Any] = []
    visible_mem_ids: set[int] = set()
    nsfw_mem_ids: set[int] = set()
    visible_node_keys: set[str] = set()

    for ek, entry in entries_map.items():
        mid = int(getattr(entry, "source_memory_id", 0) or 0)
        entry_is_nsfw = is_nsfw_entry(entry)
        if entry_is_nsfw and mid:
            nsfw_mem_ids.add(mid)
        if exclude_nsfw and entry_is_nsfw:
            continue
        esid = str(getattr(entry, "session_id", "") or "")
        if session_id and esid and esid != session_id:
            continue
        epid = str(getattr(entry, "persona_id", "") or "")
        if strict and persona and epid != persona:
            continue
        visible_entries.append(entry)
        if mid:
            visible_mem_ids.add(mid)
        for nk in (getattr(entry, "node_keys", None) or entry_nodes_map.get(ek) or ()):
            if nk:
                visible_node_keys.add(str(nk))

    return visible_entries, visible_mem_ids, nsfw_mem_ids, visible_node_keys


def explore_memory_graph(
    graph_store: Any,
    entity: str,
    *,
    session_id: str = "",
    persona: str = "",
    policy: int = 0,
    include_nsfw: bool = True,
    hops: int = 1,
    limit: int = 10,
) -> dict[str, Any]:
    """探索与实体相关的图谱关系及证据片段，严格执行会话/人格/NSFW 隔离。"""
    q = str(entity or "").strip()
    if not q:
        return {"success": False, "error": "empty_entity", "message": "entity 不能为空。"}
    if graph_store is None:
        return {"success": False, "error": "unavailable", "message": "图谱存储不可用。"}

    n_hops = max(1, min(2, int(hops or 1)))
    cap = max(1, min(30, int(limit or 10)))
    exclude_nsfw = not bool(include_nsfw)

    def _run() -> dict[str, Any]:
        vis_entries, vis_mids, nsfw_mids, vis_nks = _collect_visible_graph_scope(
            graph_store, session_id=session_id, persona=persona,
            policy=policy, include_nsfw=include_nsfw,
        )
        nodes_map = getattr(graph_store, "nodes", None) or {}
        edges_map = getattr(graph_store, "edges", None) or {}
        entry_nodes_map = getattr(graph_store, "entry_nodes", None) or {}

        q_can = canonicalize(q)
        q_low = q.lower()
        exact_seeds: list[str] = []
        sub_seeds: list[str] = []
        for nk in vis_nks:
            node = nodes_map.get(nk)
            if node is None:
                continue
            val = str(getattr(node, "value", "") or "")
            can = str(getattr(node, "canonical_value", "") or "")
            if (q_can and can == q_can) or val.lower() == q_low:
                exact_seeds.append(nk)
            elif (q_can and q_can in can) or (q_low in val.lower()):
                sub_seeds.append(nk)
        seed_keys = (exact_seeds + sub_seeds)[:5]

        # 节点未直接命中时，用严格隔离后的 BM25 回退找相关条目再取起点
        if not seed_keys and hasattr(graph_store, "bm25_search"):
            bm = graph_store.bm25_search(
                q, k=cap, session_id=session_id or None,
                strict_persona_id=(persona if int(policy or 0) >= 2 and persona else None),
                exclude_nsfw=exclude_nsfw,
            )
            seen_nk: set[str] = set()
            for e, _score in bm:
                for nk in (getattr(e, "node_keys", None) or entry_nodes_map.get(e.entry_key) or ()):
                    if nk in vis_nks and nk not in seen_nk:
                        seen_nk.add(nk)
                        seed_keys.append(nk)
                    if len(seed_keys) >= 5:
                        break
                if len(seed_keys) >= 5:
                    break

        if not seed_keys:
            return {
                "success": True, "entity": q, "matched_nodes": [],
                "relations": [], "evidences": [],
                "message": "图谱里没找到与该实体相关的可见记录。",
            }

        def _node_label(nk: str) -> str:
            n = nodes_map.get(nk)
            return str(getattr(n, "value", "") or nk) if n is not None else nk

        frontier = set(seed_keys)
        visited_nodes = set(seed_keys)
        relations: list[str] = []
        seen_rel: set[str] = set()
        for _ in range(n_hops):
            nxt: set[str] = set()
            for edge in edges_map.values():
                if getattr(edge, "status", "active") != "active":
                    continue
                sk = str(getattr(edge, "source_key", "") or "")
                tk = str(getattr(edge, "target_key", "") or "")
                if sk not in vis_nks or tk not in vis_nks:
                    continue
                if sk not in frontier and tk not in frontier:
                    continue
                emid = int(getattr(edge, "source_memory_id", 0) or 0)
                if exclude_nsfw and (emid in nsfw_mids or is_nsfw_entry(edge)):
                    continue
                if emid and vis_mids and emid not in vis_mids:
                    continue
                rel_line = f"{_node_label(sk)} --[{getattr(edge, 'relation_type', '')}]--> {_node_label(tk)}"
                if rel_line not in seen_rel:
                    seen_rel.add(rel_line)
                    relations.append(rel_line)
                if sk not in visited_nodes:
                    nxt.add(sk)
                if tk not in visited_nodes:
                    nxt.add(tk)
                if len(relations) >= cap * 2:
                    break
            visited_nodes |= nxt
            frontier = nxt
            if not frontier or len(relations) >= cap * 2:
                break

        from ..memory.hygiene import scrub_refusal_claims
        evidences: list[str] = []
        seen_ev: set[str] = set()
        for entry in vis_entries:
            nks = set(getattr(entry, "node_keys", None) or entry_nodes_map.get(entry.entry_key) or ())
            if not (nks & visited_nodes):
                continue
            txt, _ = scrub_refusal_claims(str(getattr(entry, "content", "") or ""))
            txt = txt.strip()
            if not txt:
                continue
            txt = (txt[:260].rstrip() + "…") if len(txt) > 260 else txt
            if txt not in seen_ev:
                seen_ev.add(txt)
                evidences.append(txt)
            if len(evidences) >= cap:
                break

        return {
            "success": True,
            "entity": q,
            "matched_nodes": [_node_label(nk) for nk in seed_keys],
            "relations": relations[:cap],
            "evidences": evidences,
            "message": "" if (relations or evidences) else "找到实体节点，但暂无关联关系记录。",
        }

    lock = getattr(graph_store, "_lock", None)
    if lock is not None:
        with lock:
            return _run()
    return _run()
