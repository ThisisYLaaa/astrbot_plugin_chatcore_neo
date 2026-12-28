# -*- coding: utf-8 -*-
"""记忆条目的 NSFW 标签判定与同步辅助函数。

仅在记忆存在露骨色情/生理器官描写，或明确正在进行/已经发生的亲密情色身体动作描写时
才标记 `nsfw=True`，供未开启 NSFW 的会话（如全年龄群聊）在双路召回阶段直接隔离过滤。
"""
from __future__ import annotations

from typing import Any

NSFW_TAG = "nsfw"
_TRUE_STRINGS = frozenset({"true", "1", "yes", "on"})


def parse_bool_flag(val: Any) -> bool:
    """安全解析布尔标志（支持 bool / int / 常见字符串）。"""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in _TRUE_STRINGS
    return False


def is_nsfw_atom(atom_or_meta: Any) -> bool:
    """判断一条记忆原子（或 metadata 字典）是否携带 NSFW 标记。"""
    if isinstance(atom_or_meta, dict):
        md = atom_or_meta
        tags = atom_or_meta.get("tags") or ()
    else:
        md = getattr(atom_or_meta, "metadata", None) or {}
        tags = getattr(atom_or_meta, "tags", None) or ()
    if isinstance(md, dict) and parse_bool_flag(md.get("nsfw")):
        return True
    if isinstance(tags, (list, tuple, set)):
        return any(str(t or "").strip().lower() == NSFW_TAG for t in tags)
    return False


def is_nsfw_entry(entry: Any) -> bool:
    """判断图谱条目（GraphEntry 或 dict）是否携带 NSFW 标记。"""
    if isinstance(entry, dict):
        md = entry.get("metadata") if "metadata" in entry else entry
    else:
        md = getattr(entry, "metadata", None) or {}
    if not isinstance(md, dict):
        return False
    return parse_bool_flag(md.get("nsfw"))


def apply_nsfw_flag(atom: Any, nsfw: bool) -> bool:
    """同步更新记忆原子的 `metadata['nsfw']` 与 `tags` 中的 `'nsfw'`。"""
    flag = bool(nsfw)
    md = getattr(atom, "metadata", None)
    if not isinstance(md, dict):
        md = {}
        atom.metadata = md
    md["nsfw"] = flag

    raw_tags = getattr(atom, "tags", None)
    tags = [
        str(t).strip()
        for t in (raw_tags if isinstance(raw_tags, (list, tuple, set)) else ())
        if str(t or "").strip() and str(t).strip().lower() != NSFW_TAG
    ]
    if flag:
        tags.append(NSFW_TAG)
    atom.tags = tags
    return flag


def sync_graph_nsfw(graph_store: Any, source_memory_id: int, nsfw: bool) -> int:
    """把记忆条目的 NSFW 标记同步到图谱里同源的 `GraphEntry` 并落盘。"""
    if not source_memory_id or graph_store is None:
        return 0
    mid = int(source_memory_id)
    flag = bool(nsfw)
    entries_map = getattr(graph_store, "entries", None)
    if not isinstance(entries_map, dict):
        return 0

    def _update() -> int:
        updated = []
        for entry in entries_map.values():
            if getattr(entry, "source_memory_id", 0) != mid:
                continue
            md = getattr(entry, "metadata", None)
            if not isinstance(md, dict):
                md = {}
                entry.metadata = md
            md["nsfw"] = flag
            updated.append(entry)
        if updated:
            save_entries = getattr(graph_store, "save_entries", None)
            if callable(save_entries):
                save_entries(updated)
            save = getattr(graph_store, "save", None)
            if callable(save):
                save()
        return len(updated)

    lock = getattr(graph_store, "_lock", None)
    if lock is not None:
        with lock:
            return _update()
    return _update()


def resolve_consolidated_nsfw(
    result: dict | None,
    turns: list[dict] | None,
    *,
    degraded: bool,
) -> bool:
    """判定固化产出的记忆是否应标为 NSFW。

    降级路径拿不到 LLM 结构化判定，且落库的是原始对话文本：只要窗口内包含
    `nsfw=True` 会话轮次，一律保守标为 `True` 防全年龄群聊偷渡原文；
    正常量化路径则遵循总结器给出的宽松 `nsfw` 判定。
    """
    if degraded:
        return any(bool((t or {}).get("nsfw")) for t in (turns or ()))
    return parse_bool_flag((result or {}).get("nsfw", False))
