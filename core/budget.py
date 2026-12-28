# -*- coding: utf-8 -*-
"""动态提示词预算分配器与系统前缀指纹监控（缓存稳定性保障）。

设计目标
--------
1. **前缀稳定（KV Prefix Cache）**：`PromptAssembler.build_stable()` 产出的静态段
   在同一会话、同一人格、同一会话开关下必须逐字节恒定；`PrefixFingerprintTracker`
   在运行期检测同配置下的意外前缀漂移并精准定位变动段。
2. **动态段预算管控**：`extra_user_content_parts` 永远不进 KV Cache，每轮 100%
   全价计费。`apply_dynamic_budget()` 按三档优先级（Hard / Core / Extra）分配
   总字符预算，避免记忆、心理活动、群近况、历史等叠加撑爆输入成本。

纯标准库实现，不依赖 astrbot，可独立单测。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

PRIO_HARD = 0   # A 级：硬约束（状态、身份护栏、标记协议、剧情大纲、通知等），永不裁剪
PRIO_CORE = 1   # B 级：核心上下文（群近期发言、记忆、角色资料、印象、风格样例）
PRIO_EXTRA = 2  # C 级：辅助增强（近期心理活动、组内近况、对话历史），超限先裁

DEFAULT_DYNAMIC_BUDGET_CHARS = 3600
DEFAULT_CONV_CTX_MAX_CHARS = 800

_DATA_BULLET_RE = re.compile(r"^（\d+）")


@dataclass
class DynamicSection:
    """动态段单个分区描述。"""

    key: str
    title: str
    body: str
    priority: int = PRIO_CORE
    trim_mode: str = "tail"  # "none" | "lines_head" | "lines_tail" | "tail"
    counts_toward_budget: bool = True
    max_section_chars: int = 0


def _format_block(title: str, body: str) -> str:
    b = (body or "").strip()
    if not b:
        return ""
    return f"{title}\n{b}" if title else b


def _split_header_and_items(lines: list[str], has_title: bool) -> tuple[list[str], list[str]]:
    """把分块拆成「头部说明行 + 数据行」，保留标题与引导语不被切掉。"""
    if not lines:
        return [], []
    hdr_end = 0
    if has_title or lines[0].startswith(("# ", "## ", "【", "以下为")):
        hdr_end = 1
    if hdr_end < len(lines) - 1:
        nxt = lines[hdr_end].strip()
        if (
            nxt.startswith("（")
            and nxt.endswith("）")
            and not _DATA_BULLET_RE.match(nxt)
            and not nxt.startswith("（心理）")
        ):
            hdr_end += 1
    return lines[:hdr_end], lines[hdr_end:]


def _trim_tail(block: str, limit: int) -> str:
    if limit <= 0 or len(block) <= limit:
        return block
    if limit <= 1:
        return block[:limit]
    return block[: limit - 1].rstrip() + "…"


def _trim_lines_head(block: str, limit: int, *, has_title: bool) -> str:
    if limit <= 0 or len(block) <= limit:
        return block
    lines = block.splitlines()
    header, items = _split_header_and_items(lines, has_title)
    if not items:
        return _trim_tail(block, limit)
    kept = list(header)
    cur_len = len("\n".join(kept))
    added = 0
    for ln in items:
        step = len(ln) + (1 if kept else 0)
        if cur_len + step > limit:
            break
        kept.append(ln)
        cur_len += step
        added += 1
    if added == 0:
        return ""
    return "\n".join(kept)


def _trim_lines_tail(block: str, limit: int, *, has_title: bool) -> str:
    if limit <= 0 or len(block) <= limit:
        return block
    lines = block.splitlines()
    header, items = _split_header_and_items(lines, has_title)
    if not items:
        return _trim_tail(block, limit)
    hdr_text = "\n".join(header)
    hdr_len = len(hdr_text)
    picked_rev: list[str] = []
    cur_len = hdr_len
    for ln in reversed(items):
        step = len(ln) + (1 if (header or picked_rev) else 0)
        if cur_len + step > limit:
            break
        picked_rev.append(ln)
        cur_len += step
    if not picked_rev:
        return ""
    return "\n".join(header + list(reversed(picked_rev)))


def _trim_block(block: str, limit: int, mode: str, *, has_title: bool) -> str:
    if limit <= 0 or len(block) <= limit:
        return block
    if mode == "none":
        return block
    if mode == "lines_head":
        return _trim_lines_head(block, limit, has_title=has_title)
    if mode == "lines_tail":
        return _trim_lines_tail(block, limit, has_title=has_title)
    return _trim_tail(block, limit)


def apply_dynamic_budget(
    sections: list[DynamicSection],
    max_chars: int = 0,
) -> tuple[str, dict[str, int], dict[str, int]]:
    """按优先级与预算裁剪动态段，保持传入顺序拼接。

    返回 ``(dynamic_text, sizes_bytes, trimmed_chars)``：
      * ``sizes_bytes``：各保留分块的 UTF-8 字节数（兼容原有 ``AssemblyResult.parts`` 口径）。
      * ``trimmed_chars``：发生过缩减或被整块舍弃的分区 -> 减少的字符数。
    """
    rendered: list[tuple[DynamicSection, str]] = []
    trimmed: dict[str, int] = {}

    for sec in sections:
        block = _format_block(sec.title, sec.body)
        if not block:
            continue
        if sec.max_section_chars > 0 and len(block) > sec.max_section_chars:
            orig_len = len(block)
            block = _trim_block(
                block,
                sec.max_section_chars,
                sec.trim_mode,
                has_title=bool(sec.title),
            )
            diff = orig_len - len(block)
            if diff > 0:
                trimmed[sec.key] = trimmed.get(sec.key, 0) + diff
            if not block:
                continue
        rendered.append((sec, block))

    if not rendered:
        return "", {}, trimmed

    budget = int(max_chars or 0)
    if budget <= 0:
        blocks = [blk for _, blk in rendered]
        sizes = {sec.key: len(blk.encode("utf-8")) for sec, blk in rendered}
        return "\n\n".join(blocks), sizes, trimmed

    # 先固定所有计入预算的 A 级硬约束块，计算剩余可分配预算
    counted_hard = [
        blk for sec, blk in rendered
        if sec.priority <= PRIO_HARD and sec.counts_toward_budget
    ]
    hard_chars = (
        sum(len(b) for b in counted_hard) + 2 * max(0, len(counted_hard) - 1)
    )
    rem = max(0, budget - hard_chars)
    used_counted = len(counted_hard)

    final_blocks: dict[int, str] = {}
    for idx, (sec, blk) in enumerate(rendered):
        if sec.priority <= PRIO_HARD:
            final_blocks[idx] = blk

    for target_prio in (PRIO_CORE, PRIO_EXTRA):
        for idx, (sec, blk) in enumerate(rendered):
            if sec.priority != target_prio:
                continue
            if not sec.counts_toward_budget:
                final_blocks[idx] = blk
                continue
            sep_cost = 2 if used_counted > 0 else 0
            avail = rem - sep_cost
            if len(blk) <= avail:
                final_blocks[idx] = blk
                rem -= len(blk) + sep_cost
                used_counted += 1
                continue
            if avail >= 80:
                shorter = _trim_block(
                    blk, avail, sec.trim_mode, has_title=bool(sec.title)
                )
                if shorter and len(shorter) <= avail:
                    final_blocks[idx] = shorter
                    rem -= len(shorter) + sep_cost
                    used_counted += 1
                    diff = len(blk) - len(shorter)
                    if diff > 0:
                        trimmed[sec.key] = trimmed.get(sec.key, 0) + diff
                    continue
            trimmed[sec.key] = trimmed.get(sec.key, 0) + len(blk)

    ordered_blocks: list[str] = []
    sizes: dict[str, int] = {}
    for idx, (sec, _) in enumerate(rendered):
        blk = final_blocks.get(idx)
        if not blk:
            continue
        ordered_blocks.append(blk)
        sizes[sec.key] = len(blk.encode("utf-8"))

    return "\n\n".join(ordered_blocks), sizes, trimmed


def short_hash(text: str) -> str:
    """生成 8 位短 SHA-256 指纹，用于日志与前缀漂移比对。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:8]


class PrefixFingerprintTracker:
    """按会话追踪 `system_prompt` 前缀指纹，检出同配置下的异常抖动。"""

    def __init__(self, max_sessions: int = 128) -> None:
        self._max_sessions = max(16, int(max_sessions or 128))
        self._records: dict[str, tuple[str, tuple, str, dict[str, str]]] = {}

    def check(
        self,
        umo: str,
        persona_id: str,
        session_sig: tuple,
        system_prompt: str,
        section_hashes: dict[str, str] | None = None,
    ) -> tuple[str, list[str]]:
        """记录本轮指纹；若同会话同人格同开关下前缀变化，返回变动段列表。"""
        cur_hash = short_hash(system_prompt)
        cur_secs = dict(section_hashes or {})
        changed: list[str] = []

        if umo:
            prev = self._records.get(umo)
            if prev is not None:
                prev_pid, prev_sig, prev_hash, prev_secs = prev
                if prev_pid == persona_id and prev_sig == session_sig and prev_hash != cur_hash:
                    all_keys = sorted(set(prev_secs) | set(cur_secs))
                    changed = [k for k in all_keys if prev_secs.get(k) != cur_secs.get(k)]
                    if not changed:
                        changed = ["base_or_wrapper"]
            self._records.pop(umo, None)
            self._records[umo] = (persona_id, session_sig, cur_hash, cur_secs)
            while len(self._records) > self._max_sessions:
                self._records.pop(next(iter(self._records)))

        return cur_hash, changed
