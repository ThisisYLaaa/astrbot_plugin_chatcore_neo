# -*- coding: utf-8 -*-
"""内联工具调用守卫：把上游误写进正文的 tool call 标记还原成结构化调用。

背景
----
部分 OpenAI 兼容上游（2026-12-24 实测 `Miniker/grok-4.7`）会把本该进入
`message.tool_calls` / `delta.tool_calls` 的工具调用当成普通 `content` 返回。
AstrBot 的 OpenAI 源只认结构化字段，于是整段 `<tool_call>...</tool_call>`
会被当作回复正文流式发给用户，工具本身也不会执行。

本模块零顶层框架依赖，只做三件事：
  1. 流式截获：在任何可见 chunk 交给下游之前识别 `<tool_call>` 块；正常回复
     不缓冲，只有疑似标记前缀/已进入标记块时才暂扣（绝不缓存复用对象本身）。
  2. 多方言解析：JSON、Python 关键字参数、`<name>/<arguments>` 子标签。
  3. 安全还原：仅对显式白名单内、当前确实暴露给模型、且参数键符合 schema 的
     工具，把 final 响应改写成 `tools_call_name/args/ids`，交回框架正常执行；
     其余已识别的调用只抑制正文，由 filter_retry 的空正文重试兜底。

注意：AstrBot 的 `openai_source.py` 整条流复用同一个 `LLMResponse` 对象改写
`completion_text`（v4 曾因此叠字）。本模块只保存纯字符串；需要补发或合成时
一律新建响应对象，不复用原 chunk 引用。
"""
from __future__ import annotations

import ast
import json
import logging
import re
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Iterable

logger = logging.getLogger("astrbot")

# 只自动执行「本地状态 / 只读查询」类工具。高风险或外部副作用工具（群管理、
# 生图、发消息、改配置、写记忆等）即使被模型误写成正文，也只抑制不执行。
RECOVERABLE_INLINE_TOOLS = frozenset({
    "nsfw_state",
    "world_list",
    "world_search",
    "world_read",
    "persona_list",
    "show_costars",
    "memory_search",
    "memory_graph_explore",
    "cross_session_recent",
    "character_lookup",
    "recent_history_search",
    "life_recent_activity",
    "life_ledger",
    "query_balance",
})

_STATS_STORE_KEY = "_ccn_tool_leak_guard_stats"
_OPEN_TAGS: tuple[tuple[str, str], ...] = (
    ("<tool_call>", "</tool_call>"),
    ("<function_call>", "</function_call>"),
    # 历史遗留：DeepSeek DSML 全角竖线方言（2026-07-31 BotA 旧消息实见）。
    ("<｜｜dsml｜｜tool_calls>", "</｜｜dsml｜｜tool_calls>"),
)
_MAX_CAPTURE_CHARS = 8192
_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _stats_store() -> dict[str, Any]:
    store = getattr(sys, _STATS_STORE_KEY, None)
    if not isinstance(store, dict):
        store = {
            "detected": 0,
            "recovered": 0,
            "blocked": 0,
            "unparsed": 0,
            "last_tool": "",
            "last_blocked_reason": "",
        }
        setattr(sys, _STATS_STORE_KEY, store)
    return store


def tool_leak_guard_stats() -> dict[str, Any]:
    """Return a copy of the process-local guard counters."""
    return dict(_stats_store())


def reset_tool_leak_guard_stats() -> None:
    """Reset guard counters (tests / diagnostics)."""
    store = _stats_store()
    store.update({
        "detected": 0,
        "recovered": 0,
        "blocked": 0,
        "unparsed": 0,
        "last_tool": "",
        "last_blocked_reason": "",
    })


@dataclass(frozen=True)
class InlineToolCall:
    """One tool call recovered from assistant plain text."""

    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class InlineToolBlock:
    """One recognised `<tool_call>` block inside plain text."""

    raw: str
    inner: str
    calls: tuple[InlineToolCall, ...]


def _normalize_args(value: Any) -> dict[str, Any] | None:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _make_call(name: Any, arguments: Any) -> InlineToolCall | None:
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not _TOOL_NAME_RE.match(name):
        return None
    args = _normalize_args(arguments)
    if args is None:
        return None
    return InlineToolCall(name=name, arguments=args)


def _split_top_level(src: str) -> list[str] | None:
    """Split function-call arguments on top-level commas."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote = ""
    escaped = False
    for ch in src:
        if quote:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return None
        if ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if quote or depth != 0:
        return None
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    low = s.lower()
    if low in ("true", "false", "null"):
        return json.loads(low)
    if s[0] in ('"', "'"):
        try:
            if s[0] == '"':
                return json.loads(s)
            return ast.literal_eval(s)
        except Exception:
            return s.strip("\"'")
    try:
        # numbers only; a leading-zero or bare word must stay text (e.g. action=on)
        if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?", s):
            return json.loads(s)
    except Exception:
        pass
    return s


def _parse_kwargs_call(src: str) -> list[InlineToolCall] | None:
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*$", src, re.S)
    if not m:
        return None
    name, arg_src = m.group(1), m.group(2).strip()
    if not arg_src:
        return [_make_call(name, {})] if _make_call(name, {}) else None
    parts = _split_top_level(arg_src)
    if parts is None:
        return None
    args: dict[str, Any] = {}
    for part in parts:
        depth = 0
        quote = ""
        escaped = False
        sep = -1
        for i, ch in enumerate(part):
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = ""
                continue
            if ch in ("'", '"'):
                quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif ch == "=" and depth == 0:
                sep = i
                break
        if sep <= 0:
            return None
        key = part[:sep].strip()
        if not _TOOL_NAME_RE.match(key):
            return None
        args[key] = _parse_scalar(part[sep + 1:].strip())
    call = _make_call(name, args)
    return [call] if call else None


def _calls_from_json_obj(obj: Any) -> list[InlineToolCall] | None:
    if isinstance(obj, list):
        out: list[InlineToolCall] = []
        for item in obj:
            calls = _calls_from_json_obj(item)
            if not calls:
                return None
            out.extend(calls)
        return out or None
    if not isinstance(obj, dict):
        return None
    # OpenAI style nested function object.
    if isinstance(obj.get("function"), dict):
        fn = obj["function"]
        call = _make_call(fn.get("name"), fn.get("arguments"))
        return [call] if call else None
    if obj.get("name") is not None and ("arguments" in obj or "parameters" in obj):
        call = _make_call(
            obj.get("name"),
            obj.get("arguments", obj.get("parameters")),
        )
        return [call] if call else None
    if isinstance(obj.get("tool_calls"), list):
        return _calls_from_json_obj(obj["tool_calls"])
    return None


def parse_inline_tool_payload(payload: str) -> list[InlineToolCall]:
    """Parse the inside of one `<tool_call>` block in the three observed dialects.

    Args:
        payload: Raw text between opening and closing tag.

    Returns:
        A list of recognised calls (empty when the block is not a tool call).
    """
    s = (payload or "").strip()
    if not s:
        return []
    # Strip an optional markdown code fence around the payload.
    fence = re.match(r"^```(?:json|python|xml)?\s*(.*?)\s*```$", s, re.S | re.I)
    if fence:
        s = fence.group(1).strip()

    if s.startswith("{") or s.startswith("["):
        try:
            obj = json.loads(s)
        except Exception:
            obj = None
        calls = _calls_from_json_obj(obj)
        if calls:
            return calls

    if "<name>" in s:
        nm = re.search(r"<name>\s*(.*?)\s*</name>", s, re.S)
        if nm:
            am = re.search(r"<arguments>\s*(.*?)\s*</arguments>", s, re.S)
            arg_raw = am.group(1).strip() if am else "{}"
            call = _make_call(nm.group(1), arg_raw)
            if call:
                return [call]

    # DeepSeek DSML invoke dialect. Parameter decoding is intentionally left
    # out: callers will suppress the leak, and schema validation blocks
    # auto-execution whenever an allowlisted tool needs arguments.
    if "invoke" in s and "name=" in s:
        names = re.findall(r"invoke\s+name\s*=\s*[\"']([^\"']+)[\"']", s)
        calls = []
        for nm in names:
            call = _make_call(nm, {})
            if call:
                calls.append(call)
        if calls:
            return calls

    calls = _parse_kwargs_call(s)
    if calls:
        return calls
    return []


def redact_inline_tool_blocks(text: str) -> tuple[str, list[InlineToolBlock]]:
    """Remove recognised tool-call blocks from text and return them.

    Args:
        text: Complete assistant plain text.

    Returns:
        Tuple of (safe_text, recognised_blocks). Unrecognised literal mentions
        such as documentation examples are preserved unchanged.
    """
    s = str(text or "")
    if "<" not in s:
        return s, []
    parts: list[str] = []
    blocks: list[InlineToolBlock] = []
    pos = 0
    low = s.lower()
    while pos < len(s):
        best_idx = -1
        best_open = ""
        best_close = ""
        for opener, closer in _OPEN_TAGS:
            idx = low.find(opener, pos)
            if idx >= 0 and (best_idx < 0 or idx < best_idx):
                best_idx, best_open, best_close = idx, opener, closer
        if best_idx < 0:
            parts.append(s[pos:])
            break
        parts.append(s[pos:best_idx])
        inner_start = best_idx + len(best_open)
        close_idx = low.find(best_close, inner_start)
        if close_idx < 0:
            end = len(s)
            raw = s[best_idx:]
            inner = s[inner_start:]
        else:
            end = close_idx + len(best_close)
            raw = s[best_idx:end]
            inner = s[inner_start:close_idx]
        calls = parse_inline_tool_payload(inner)
        if calls:
            blocks.append(InlineToolBlock(raw=raw, inner=inner, calls=tuple(calls)))
        else:
            parts.append(raw)
        pos = end
    return "".join(parts), blocks


def _tool_for_runner(runner: Any, name: str) -> Any | None:
    req = getattr(runner, "req", None)
    tool_set = getattr(req, "func_tool", None) if req is not None else None
    if tool_set is None:
        return None
    getter = getattr(tool_set, "get_tool", None)
    if callable(getter):
        try:
            tool = getter(name)
        except Exception:
            return None
        if tool is not None and getattr(tool, "active", True):
            return tool
        return None
    try:
        for tool in tool_set:
            if getattr(tool, "name", None) == name and getattr(tool, "active", True):
                return tool
    except Exception:
        return None
    return None


def _schema_accepts(tool: Any, args: dict[str, Any]) -> bool:
    params = getattr(tool, "parameters", None)
    if not isinstance(params, dict):
        return True
    props = params.get("properties")
    required = params.get("required") or []
    try:
        if any(k not in args for k in required):
            return False
    except Exception:
        return False
    if isinstance(props, dict) and props:
        unknown = set(args) - set(props)
        if unknown:
            return False
    return True


def _recoverable(runner: Any, calls: Iterable[InlineToolCall]) -> tuple[bool, str]:
    calls = list(calls)
    if not calls:
        return False, "empty"
    for call in calls:
        if call.name not in RECOVERABLE_INLINE_TOOLS:
            return False, f"not_allowlisted:{call.name}"
        tool = _tool_for_runner(runner, call.name)
        if tool is None:
            return False, f"not_exposed:{call.name}"
        if not _schema_accepts(tool, call.arguments):
            return False, f"schema_mismatch:{call.name}"
    return True, ""


def _clone_chunk_with_text(resp: Any, text: str) -> Any:
    """Create a fresh chunk response (never reuse the upstream mutable object)."""
    cls = type(resp)
    clone = None
    try:
        clone = cls("assistant", completion_text=text, is_chunk=True)
    except Exception:
        clone = None
    if clone is None:
        clone = type("_ToolLeakChunk", (), {})()
        clone.role = "assistant"
        clone.is_chunk = True
        clone.completion_text = text
    for attr in (
        "reasoning_content",
        "reasoning_signature",
        "usage",
        "id",
        "context_token_usage",
        "tools_call_extra_content",
    ):
        try:
            setattr(clone, attr, getattr(resp, attr, None))
        except Exception:
            pass
    return clone


class InlineToolLeakGuard:
    """Per-LLM-call streaming state machine."""

    def __init__(self, runner: Any = None) -> None:
        self.runner = runner
        self._mode = "text"
        self._pending = ""
        self._open_tag = ""
        self._close_tag = ""
        self._capture = ""
        self._capture_overflow = False
        self._stream_blocks: list[InlineToolBlock] = []
        self._safe_emitted: list[str] = []
        self._final_done = False

    # ---- streaming plain text -------------------------------------------------
    def _feed_text(self, data: str) -> str:
        out: list[str] = []
        while data:
            if self._mode == "capture":
                if not self._capture_overflow:
                    self._capture += data
                    if len(self._capture) > _MAX_CAPTURE_CHARS:
                        self._capture = self._capture[:_MAX_CAPTURE_CHARS]
                        self._capture_overflow = True
                close_idx = self._capture.lower().find(self._close_tag)
                if close_idx < 0:
                    return "".join(out)
                inner = self._capture[:close_idx]
                raw = self._open_tag + self._capture[:close_idx + len(self._close_tag)]
                remainder = self._capture[close_idx + len(self._close_tag):]
                calls = parse_inline_tool_payload(inner) if not self._capture_overflow else []
                if calls:
                    self._stream_blocks.append(
                        InlineToolBlock(raw=raw, inner=inner, calls=tuple(calls))
                    )
                else:
                    out.append(raw)
                self._mode = "text"
                self._open_tag = ""
                self._close_tag = ""
                self._capture = ""
                self._capture_overflow = False
                data = remainder
                continue

            low = data.lower()
            best_idx = -1
            best_open = ""
            best_close = ""
            for opener, closer in _OPEN_TAGS:
                idx = low.find(opener)
                if idx >= 0 and (best_idx < 0 or idx < best_idx):
                    best_idx, best_open, best_close = idx, opener, closer
            if best_idx >= 0:
                if best_idx > 0:
                    out.append(data[:best_idx])
                self._mode = "capture"
                self._open_tag = best_open
                self._close_tag = best_close
                self._capture = ""
                self._capture_overflow = False
                data = data[best_idx + len(best_open):]
                # Let capture mode consume what is left of this chunk.
                if not data:
                    self._capture = ""
                continue

            # No complete opener. Hold only the longest suffix that could still
            # become one; everything before it is safe to forward immediately.
            hold = 0
            max_len = 0
            for opener, _ in _OPEN_TAGS:
                max_len = max(max_len, len(opener))
            cap = min(len(data), max_len - 1)
            for k in range(cap, 0, -1):
                suffix = data[-k:].lower()
                if any(opener.startswith(suffix) for opener, _ in _OPEN_TAGS):
                    hold = k
                    break
            if hold:
                out.append(data[:-hold])
                self._pending = data[-hold:]
            else:
                out.append(data)
            data = ""
        return "".join(out)

    def feed_chunk_text(self, text: str) -> str:
        """Feed one visible delta's text and return the safe text to forward now."""
        data = self._pending + str(text or "")
        self._pending = ""
        safe = self._feed_text(data)
        if safe:
            self._safe_emitted.append(safe)
        return safe

    # ---- response-level processing -------------------------------------------
    def process(self, resp: Any) -> list[Any]:
        """Process one LLMResponse (chunk or final); return responses to forward."""
        if getattr(resp, "is_chunk", False):
            orig_text = str(getattr(resp, "completion_text", "") or "")
            if not orig_text:
                return [resp]
            safe = self.feed_chunk_text(orig_text)
            if safe == orig_text:
                return [resp]
            if not safe:
                if getattr(resp, "reasoning_content", None):
                    return [_clone_chunk_with_text(resp, "")]
                return []
            return [_clone_chunk_with_text(resp, safe)]
        return self._process_final(resp)

    def _process_final(self, resp: Any) -> list[Any]:
        if self._final_done:
            return [resp]
        self._final_done = True
        # Upstream already returned structured tool calls: leave it untouched.
        if getattr(resp, "tools_call_name", None):
            return [resp]
        text = str(getattr(resp, "completion_text", "") or "")
        cleaned, blocks = redact_inline_tool_blocks(text)
        if not blocks and self._stream_blocks:
            # Defensive fallback: the final snapshot may omit/alter markup that
            # was already captured chunk-by-chunk. Use the captured blocks and
            # the safe text that was actually forwarded.
            blocks = list(self._stream_blocks)
            cleaned = "".join(self._safe_emitted)
        if not blocks:
            return [resp]

        calls = [c for block in blocks for c in block.calls]
        names = [c.name for c in calls]
        st = _stats_store()
        st["detected"] = int(st.get("detected", 0) or 0) + 1
        st["last_tool"] = ",".join(names)[:120]

        ok, reason = _recoverable(self.runner, calls)
        # Never leave raw markup in the final response.
        try:
            resp.result_chain = None
        except Exception:
            pass
        resp.completion_text = cleaned

        if ok:
            resp.tools_call_name = [c.name for c in calls]
            resp.tools_call_args = [c.arguments for c in calls]
            resp.tools_call_ids = [
                f"call_inline_{uuid.uuid4().hex[:16]}" for _ in calls
            ]
            st["recovered"] = int(st.get("recovered", 0) or 0) + 1
            st["last_blocked_reason"] = ""
            logger.warning(
                "[chatcore_neo] 拦截正文内联工具调用并还原为结构化 tool_calls"
                f"　工具={names} 参数键={[sorted(c.arguments) for c in calls]}"
            )
        else:
            st["blocked"] = int(st.get("blocked", 0) or 0) + 1
            st["last_blocked_reason"] = reason[:160]
            logger.warning(
                "[chatcore_neo] 拦截正文内联工具调用（不自动执行）"
                f"　工具={names} 原因={reason}"
            )
        return [resp]


async def guard_llm_response_stream(inner: Any, runner: Any = None):
    """Wrap one upstream LLM response stream with a fresh guard state."""
    guard = InlineToolLeakGuard(runner=runner)
    async for resp in inner:
        for out in guard.process(resp):
            yield out
