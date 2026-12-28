# -*- coding: utf-8 -*-
"""Agent Pull 模式辅助逻辑：薄索引构建与只读工具查询。

将「酒馆式被动全量注入（Push）」演进为「薄索引 Push + 按需工具 Pull」：
  * 配置/范式解析：`push` / `hybrid`（默认）/ `agent_pull`
  * 跨会话近况薄指针：只提示来源会话与条数，不推原话全文
  * 0-LLM / 0-embedding 记忆目录：汇总可用记忆数量与高频主题
  * 角色档案深度查询、图谱实体多跳探索（严格继承 NSFW 隔离）、旧对话回溯

纯标准库 + 内部 core 模块，零顶层 astrbot 依赖，可独立单测。
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from typing import Any, Callable

from .memory.nsfw import is_nsfw_atom
from .memory.store import is_superseded
from .output import is_safety_refusal

PARADIGM_PUSH = "push"
PARADIGM_HYBRID = "hybrid"
PARADIGM_AGENT_PULL = "agent_pull"
VALID_PARADIGMS = frozenset({PARADIGM_PUSH, PARADIGM_HYBRID, PARADIGM_AGENT_PULL})

GROUP_RECENT_HEADER = "【同组近况｜其他会话】"
_NOISE_TAG_WORDS = frozenset({"nsfw", "sfw", "dialog", "fact", "preference", "document"})


def _cfg_get(cfg: Any, key: str, default: Any = None) -> Any:
    if cfg is None:
        return default
    try:
        v = cfg.get(key, default)
    except Exception:
        return default
    return default if v is None else v


def resolve_paradigm(cfg: Any) -> str:
    """解析上下文范式：`push` / `hybrid` / `agent_pull`，非法值兜底 `hybrid`。"""
    raw = str(_cfg_get(cfg, "context_paradigm", PARADIGM_HYBRID) or "").strip().lower()
    return raw if raw in VALID_PARADIGMS else PARADIGM_HYBRID


def resolve_group_recent_mode(cfg: Any) -> str:
    """解析跨会话近况注入模式：`full` 或 `pointer`。"""
    raw = str(_cfg_get(cfg, "group_recent_mode", "auto") or "").strip().lower()
    if raw in ("full", "pointer"):
        return raw
    return "full" if resolve_paradigm(cfg) == PARADIGM_PUSH else "pointer"


def resolve_memory_pull_plan(cfg: Any, *, is_private: bool = False) -> dict[str, Any]:
    """根据当前范式与会话类型生成长期记忆注入计划。"""
    paradigm = resolve_paradigm(cfg)
    if paradigm == PARADIGM_PUSH:
        return {
            "paradigm": paradigm,
            "auto_recall": True,
            "top_k": None,
            "min_score": None,
            "show_digest": False,
        }
    show_digest = bool(_cfg_get(cfg, "memory_digest_enabled", True))
    if paradigm == PARADIGM_AGENT_PULL:
        return {
            "paradigm": paradigm,
            "auto_recall": False,
            "top_k": 0,
            "min_score": None,
            "show_digest": show_digest,
        }
    raw_topk = (
        _cfg_get(cfg, "private_memory_hybrid_top_k", None)
        if is_private else None
    )
    if raw_topk is None:
        raw_topk = _cfg_get(cfg, "memory_hybrid_top_k", 2)
    try:
        top_k = max(1, min(10, int(raw_topk or 2)))
    except (TypeError, ValueError):
        top_k = 2
    raw_min = (
        _cfg_get(cfg, "private_memory_hybrid_min_score", None)
        if is_private else None
    )
    if raw_min is None:
        raw_min = _cfg_get(cfg, "memory_hybrid_min_score", 0.55)
    try:
        min_score = float(raw_min or 0.55)
    except (TypeError, ValueError):
        min_score = 0.55
    min_score = max(0.0, min(1.0, min_score))
    return {
        "paradigm": PARADIGM_HYBRID,
        "auto_recall": True,
        "top_k": top_k,
        "min_score": min_score,
        "show_digest": show_digest,
    }


def _safe_label(u: str, short_label_fn: Callable[[str], str] | None) -> str:
    if callable(short_label_fn):
        try:
            lbl = str(short_label_fn(u) or "").strip()
            if lbl:
                return lbl
        except Exception:
            pass
    return str(u or "其他会话")


def build_group_recent_pointer(
    hits: list[dict],
    *,
    window_min: int = 60,
    short_label_fn: Callable[[str], str] | None = None,
) -> str:
    """构建跨会话近况薄指针：只给来源、条数与最新时间，绝不包含 q/a 原文。"""
    if not hits:
        return ""
    sessions: list[str] = []
    seen: set[str] = set()
    latest_ts = 0.0
    for e in hits:
        lbl = _safe_label(str(e.get("u") or ""), short_label_fn)
        if lbl not in seen:
            seen.add(lbl)
            sessions.append(lbl)
        t = float(e.get("t") or 0)
        if t > latest_ts:
            latest_ts = t
    ts_str = time.strftime("%H:%M", time.localtime(latest_ts)) if latest_ts else "近期"
    src_str = "、".join(sessions[:4]) + (" 等" if len(sessions) > 4 else "")
    return (
        f"{GROUP_RECENT_HEADER}对方近 {window_min} 分钟内在其他会话（{src_str}）"
        f"共有 {len(hits)} 条互动记录（最新 {ts_str}）。\n"
        "若当前话题涉及刚才在别处聊过的事，请调用 `cross_session_recent` 工具查看原话；"
        "不涉及则无需调取。"
    )


def format_group_recent_tool_result(
    hits: list[dict],
    *,
    window_min: int = 60,
    short_label_fn: Callable[[str], str] | None = None,
    max_q: int = 200,
    max_a: int = 300,
) -> dict[str, Any]:
    """把 `GroupJournal.recent()` 结果整理为只读工具 JSON 结构。"""
    items: list[dict[str, str]] = []
    for e in hits or []:
        t = float(e.get("t") or 0)
        ts = time.strftime("%H:%M", time.localtime(t)) if t else "?"
        q = str(e.get("q") or "").strip().replace("\n", " ")[:max_q]
        a = str(e.get("a") or "").strip().replace("\n", " ")[:max_a]
        items.append({
            "time": ts,
            "session": _safe_label(str(e.get("u") or ""), short_label_fn),
            "user": q,
            "assistant": a,
        })
    return {
        "success": True,
        "window_min": int(window_min),
        "count": len(items),
        "items": items,
        "message": ("" if items else f"近 {window_min} 分钟内该用户在同组其他会话没有可用记录。"),
    }


def build_memory_digest(
    atoms: list[Any],
    *,
    persona: str = "",
    uid: str = "",
    policy: int = 0,
    include_nsfw: bool = True,
    max_topics: int = 8,
) -> str:
    """0-LLM / 0-embedding 汇总当前可见长期记忆条数与常见主题。"""
    if not atoms:
        return ""
    strict = int(policy or 0) >= 2
    total = 0
    topic_weights: dict[str, float] = defaultdict(float)

    for a in atoms:
        if not include_nsfw and is_nsfw_atom(a):
            continue
        if is_superseded(a):
            continue
        a_uid = str(getattr(a, "uid", "") or "")
        if uid and a_uid and a_uid != uid:
            continue
        a_persona = str(getattr(a, "persona", "") or "")
        if strict and persona and a_persona != persona:
            continue
        total += 1
        imp = float(getattr(a, "importance", 0.5) or 0.5)
        w = 1.0 + max(0.0, min(1.0, imp))
        md = getattr(a, "metadata", None) or {}
        raw_topics: list[Any] = []
        if isinstance(md, dict) and isinstance(md.get("topics"), (list, tuple)):
            raw_topics.extend(md["topics"])
        tags = getattr(a, "tags", None) or ()
        if isinstance(tags, (list, tuple, set)):
            raw_topics.extend(tags)
        seen_in_atom: set[str] = set()
        for t in raw_topics:
            s = str(t or "").strip()
            if not s or len(s) < 2 or len(s) > 16:
                continue
            if s.lower() in _NOISE_TAG_WORDS:
                continue
            if s in seen_in_atom:
                continue
            seen_in_atom.add(s)
            topic_weights[s] += w

    if total == 0:
        return ""
    top_topics = [
        k for k, _ in sorted(topic_weights.items(), key=lambda kv: (-kv[1], kv[0]))[:max(0, int(max_topics))]
    ]
    topic_part = f"，常见主题：[{'、'.join(top_topics)}]" if top_topics else ""
    return (
        f"（记忆库线索：当前可检索约 {total} 条长期记忆{topic_part}。"
        "需要具体往事或实体关系时，可调用 `memory_search` 或 `memory_graph_explore` 查询。）"
    )


def _read_lore_excerpt(doc: Any, lore_max_chars: int) -> str:
    if doc is None:
        return ""
    try:
        raw = str(doc.read_content("lore") or "").strip()
    except Exception:
        return ""
    if raw and lore_max_chars > 0 and len(raw) > lore_max_chars:
        return raw[:lore_max_chars].rstrip() + "…"
    return raw


def _maybe_self_note(res: dict[str, Any], current_doc: Any) -> dict[str, Any]:
    if current_doc is None or not res.get("found"):
        return res
    cur_id = str(getattr(current_doc, "id", "") or "").strip()
    cur_name = str(getattr(current_doc, "display_name", "") or "").strip()
    hit_id = str(res.get("persona_id") or "").strip()
    hit_name = str(res.get("name") or "").strip()
    if (cur_id and hit_id and cur_id == hit_id) or (cur_name and hit_name and cur_name == hit_name):
        res["note"] = "这是你当前正在扮演的角色自身，常规设定已在系统提示词中；若需核实未收录的最新剧情、活动或具体服饰细节，请改用联网搜索工具，后续勿再用 character_lookup 查自己。"
    return res


def lookup_character_detail(
    matcher: Any,
    personas_registry: Any,
    query: str,
    *,
    current_doc: Any = None,
    lore_max_chars: int = 400,
) -> dict[str, Any]:
    """按名字/英文名/外号/目录 ID 深度查询角色档案，不修改内存状态。"""
    q = str(query or "").strip()
    if not q:
        return {"success": False, "error": "empty_query", "message": "请提供要查询的角色名或外号。"}

    q_low = q.lower()
    hit_name = ""
    candidates: list[str] = []

    if matcher is not None:
        entries = matcher.entries()
        for h in entries:
            names = [h.name, h.en, *list(h.aliases or ())]
            if any(str(n or "").strip().lower() == q_low for n in names if n):
                hit_name = h.name
                break
        if not hit_name:
            matched = matcher.match(q, min_len=1)
            if matched:
                hit_name = matched[0]
                candidates = matched[:5]
        if not hit_name:
            for h in entries:
                hay = " ".join([h.name, h.en, *list(h.aliases or ()), h.persona_id]).lower()
                if q_low in hay:
                    candidates.append(h.name)
            if candidates:
                hit_name = candidates[0]

    doc = None
    if hit_name and matcher is not None:
        h = matcher.hit(hit_name, current_doc)
        if personas_registry is not None and h.persona_id:
            doc = personas_registry.get(h.persona_id)
        if doc is None and personas_registry is not None:
            doc = personas_registry.resolve(hit_name)
        return _maybe_self_note({
            "success": True,
            "found": True,
            "name": h.name,
            "english": h.en,
            "aliases": list(h.aliases or ()),
            "world": h.world,
            "persona_id": h.persona_id,
            "brief": (h.brief[:240].rstrip() + "…") if len(h.brief) > 240 else h.brief,
            "relation_with_current": h.relation,
            "lore_excerpt": _read_lore_excerpt(doc, lore_max_chars),
        }, current_doc)

    if personas_registry is not None:
        doc = personas_registry.resolve(q)
        if doc is not None:
            brief = str(getattr(getattr(doc, "lore", None), "origin", "") or "").strip()
            return _maybe_self_note({
                "success": True,
                "found": True,
                "name": doc.display_name,
                "english": getattr(doc, "display_name_en", "") or "",
                "aliases": list(getattr(doc, "aliases", None) or ()),
                "world": getattr(doc, "world", "") or "",
                "persona_id": doc.id,
                "brief": brief[:240],
                "relation_with_current": "",
                "lore_excerpt": _read_lore_excerpt(doc, lore_max_chars),
            }, current_doc)
        try:
            candidates = list(dict.fromkeys(candidates + list(personas_registry.suggest(q) or [])))[:5]
        except Exception:
            pass

    return {
        "success": True,
        "found": False,
        "candidates": candidates[:5],
        "message": "未找到该角色档案，可尝试 world_search 检索或直接表示不熟悉。",
    }


def _fmt_hist_ts(ts: Any) -> str:
    try:
        v = float(ts or 0)
    except (TypeError, ValueError):
        v = 0.0
    if v <= 0:
        return "?"
    now = time.time()
    lt = time.localtime(v)
    if time.localtime(now)[:3] == lt[:3]:
        return time.strftime("%H:%M", lt)
    return time.strftime("%m-%d %H:%M", lt)


def search_recent_history(
    conversation_log: list[dict] | None,
    *,
    query: str = "",
    offset: int = 0,
    limit: int = 8,
) -> dict[str, Any]:
    """检索或翻页回溯本地 `conversation_log`（屏蔽拒答与心理独白字段）。"""
    cap = max(1, min(20, int(limit or 8)))
    off = max(0, int(offset or 0))
    clean_entries: list[dict[str, Any]] = []
    for idx, e in enumerate(conversation_log or ()):
        if not isinstance(e, dict):
            continue
        role = str(e.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        content = str(e.get("content") or "").strip()
        if not content or is_safety_refusal(content):
            continue
        clean_entries.append({
            "idx": idx,
            "time": _fmt_hist_ts(e.get("time", 0)),
            "role": "对方" if role == "user" else "你",
            "text": (content[:220].rstrip() + "…") if len(content) > 220 else content,
            "_raw": content,
        })

    q = str(query or "").strip()
    if q:
        terms = [t.lower() for t in re.split(r"\s+", q) if t.strip()]
        scored: list[tuple[int, int, dict[str, Any]]] = []
        for item in clean_entries:
            low = item["_raw"].lower()
            hits = sum(1 for t in terms if t in low)
            if hits > 0:
                scored.append((hits, item["idx"], item))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        picked = [x[2] for x in scored[:cap]]
        picked.sort(key=lambda x: x["idx"])
    else:
        end = len(clean_entries) - off
        if end <= 0:
            picked = []
        else:
            start = max(0, end - cap)
            picked = clean_entries[start:end]

    items = [{"time": x["time"], "role": x["role"], "text": x["text"]} for x in picked]
    return {
        "success": True,
        "query": q,
        "total_clean": len(clean_entries),
        "count": len(items),
        "items": items,
        "message": "" if items else "没有找到符合条件的较早对话记录。",
    }


__all__ = [
    "PARADIGM_PUSH",
    "PARADIGM_HYBRID",
    "PARADIGM_AGENT_PULL",
    "VALID_PARADIGMS",
    "resolve_paradigm",
    "resolve_group_recent_mode",
    "resolve_memory_pull_plan",
    "build_group_recent_pointer",
    "format_group_recent_tool_result",
    "build_memory_digest",
    "lookup_character_detail",
    "search_recent_history",
]
