# -*- coding: utf-8 -*-
"""跨会话近况触发 content_filter 时的摘除重试机制。

当记忆组内的跨会话近况（`【同组近况｜其他会话】`）包含来自私聊的敏感原文，
导致群聊主模型首次请求触发内容安全过滤时：
  1. 先摘除该跨会话近况分片，用**同一个主模型**重试一次（不落慢速回退模型）；
  2. 若摘除后主模型仍失败，在交回框架切换回退模型前**恢复原分片**，
     让宽容度更高的回退模型继续拥有完整跨会话上下文。

平时未触发内容过滤或本轮未注入跨会话近况时，零额外开销直通。
本模块零顶层框架依赖，可脱离 AstrBot 独立单测。
"""
from __future__ import annotations

import logging
import sys
from typing import Any

from .tool_leak_guard import guard_llm_response_stream

logger = logging.getLogger("astrbot")

GROUP_RECENT_HEADER = "【同组近况｜其他会话】"
STRIP_TAG_GROUP_RECENT = "group_recent"
# v5: outer guard folds inline tool-call markup back into structured calls
# before any visible chunk is forwarded. See core/tool_leak_guard.py.
_FILTER_RETRY_HOOK_VERSION = 5
_HOOK_INSTALLED = False

_CONTENT_FILTER_MARKERS: tuple[str, ...] = (
    "content_filter",
    "content filter",
    "content_management_policy",
    "content exists risk",
    "data_inspection_failed",
    "prohibited_content",
    "harm_category",
    "safety_filter",
    "blocked by safety",
    "内容安全过滤",
    "敏感内容",
    "违规内容",
    "内容审核",
    "安全策略拦截",
)

_STATS_STORE_KEY = "_ccn_filter_retry_stats"


def _stats_store() -> dict[str, Any]:
    store = getattr(sys, _STATS_STORE_KEY, None)
    if not isinstance(store, dict):
        store = {
            "retries": 0,
            "saved": 0,
            "fell_back": 0,
            "last_error": "",
            "empty_retries": 0,
            "empty_saved": 0,
            "empty_failed": 0,
        }
        setattr(sys, _STATS_STORE_KEY, store)
    else:
        for k in ("empty_retries", "empty_saved", "empty_failed"):
            store.setdefault(k, 0)
    return store


def _has_visible_output(resp: Any) -> bool:
    """判断 LLMResponse 是否包含对用户/执行器可见的内容或工具调用。"""
    if (getattr(resp, "completion_text", "") or "").strip():
        return True
    if getattr(resp, "tools_call_name", None):
        return True
    rc = getattr(resp, "result_chain", None)
    chain = getattr(rc, "chain", None) if rc is not None else None
    if chain:
        try:
            from astrbot.core.message.components import Plain as _PlainComp
        except Exception:
            _PlainComp = None
        for comp in chain:
            # Plain 组件须有非空白文本；非 Plain 组件（图片/语音等）算可见输出
            _ctype = getattr(comp, "type", None)
            _is_plain = (
                (_PlainComp is not None and isinstance(comp, _PlainComp))
                or str(getattr(_ctype, "value", _ctype) or "") == "Plain"
            )
            if _is_plain:
                if str(getattr(comp, "text", "") or "").strip():
                    return True
            else:
                return True
    return False


def _is_empty_final_assistant_resp(resp: Any, *, has_visible_chunk: bool) -> bool:
    """识别上游标为 completed 却无正文/无工具调用的空回复（含仅思考 0 正文）。"""
    if has_visible_chunk:
        return False
    if getattr(resp, "role", "") != "assistant":
        return False
    return not _has_visible_output(resp)


def _is_runner_stopped(runner: Any) -> bool:
    fn = getattr(runner, "_is_stop_requested", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return False


def filter_retry_stats() -> dict[str, Any]:
    return dict(_stats_store())


def is_content_filter_error(err_or_text: Any) -> bool:
    """窄口径识别上游内容安全过滤报错，避免误捕 429 / 超时 / 502 等常规故障。"""
    text = str(err_or_text or "").strip().lower()
    if not text:
        return False
    return any(marker in text for marker in _CONTENT_FILTER_MARKERS)


def split_group_recent_dynamic(dynamic_text: str) -> tuple[str, str]:
    """把动态段中的 `【同组近况｜其他会话】` 单独拆出，保留其余全部动态内容。"""
    raw = str(dynamic_text or "")
    if not raw or GROUP_RECENT_HEADER not in raw:
        return raw, ""
    blocks = raw.split("\n\n")
    main_blocks: list[str] = []
    gr_blocks: list[str] = []
    for blk in blocks:
        if blk.lstrip().startswith(GROUP_RECENT_HEADER):
            gr_blocks.append(blk)
        else:
            main_blocks.append(blk)
    return "\n\n".join(main_blocks).strip(), "\n\n".join(gr_blocks).strip()


def has_group_recent_part(parts: Any) -> bool:
    if not parts:
        return False
    return any(
        getattr(p, "_ccn_strip_tag", "") == STRIP_TAG_GROUP_RECENT
        or (
            isinstance(getattr(p, "text", None), str)
            and p.text.lstrip().startswith(GROUP_RECENT_HEADER)
        )
        for p in parts
    )


def strip_group_recent_parts(parts: Any) -> list[Any]:
    if not parts:
        return []
    return [
        p for p in parts
        if getattr(p, "_ccn_strip_tag", "") != STRIP_TAG_GROUP_RECENT
        and not (
            isinstance(getattr(p, "text", None), str)
            and p.text.lstrip().startswith(GROUP_RECENT_HEADER)
        )
    ]


def _is_group_recent_msg_part(part: Any) -> bool:
    """识别 `run_context.messages[-1].content` 里的跨会话近况分片（对象或字典）。"""
    if getattr(part, "_ccn_strip_tag", "") == STRIP_TAG_GROUP_RECENT:
        return True
    txt = getattr(part, "text", None)
    if txt is None and isinstance(part, dict):
        txt = part.get("text")
    return isinstance(txt, str) and GROUP_RECENT_HEADER in txt


def _strip_group_recent_from_run_context(runner: Any) -> tuple[Any, Any] | None:
    """同步摘除 `run_context.messages` 末条 user 消息中的跨会话近况分片。

    原因：`ToolLoopAgentRunner.reset()` 已在 `_iter_llm_responses()` 之前把
    `req.extra_user_content_parts` 烘焙进 `run_context.messages[-1].content`，
    仅改 `req.extra_user_content_parts` 时重试负载完全不变（空转）。
    返回 `(msg, original_content)` 供失败时恢复，未修改返回 `None`。
    """
    rc = getattr(runner, "run_context", None)
    msgs = getattr(rc, "messages", None) if rc is not None else None
    if not isinstance(msgs, list) or not msgs:
        return None
    target = None
    for m in reversed(msgs):
        if getattr(m, "role", None) == "user":
            target = m
            break
    if target is None:
        return None
    orig_content = getattr(target, "content", None)
    if isinstance(orig_content, list):
        kept = [p for p in orig_content if not _is_group_recent_msg_part(p)]
        if len(kept) == len(orig_content):
            return None
        target.content = kept
        return target, orig_content
    if isinstance(orig_content, str) and GROUP_RECENT_HEADER in orig_content:
        cleaned, _ = split_group_recent_dynamic(orig_content)
        target.content = cleaned
        return target, orig_content
    return None


def _restore_run_context_user_msg(snapshot: tuple[Any, Any] | None) -> None:
    if snapshot is None:
        return
    target, orig_content = snapshot
    try:
        target.content = orig_content
    except Exception:
        pass


def install_cross_session_filter_retry() -> bool:
    """为 `ToolLoopAgentRunner._iter_llm_responses` 安装幂等、热重载安全的重试钩子。"""
    global _HOOK_INSTALLED
    try:
        from astrbot.core.agent.runners.tool_loop_agent_runner import (
            ToolLoopAgentRunner,
        )
    except Exception:
        return False

    orig = getattr(ToolLoopAgentRunner, "_iter_llm_responses", None)
    if orig is None:
        return False

    already = bool(getattr(orig, "_ccn_filter_retry_hook", False))
    cur_ver = int(getattr(orig, "_ccn_hook_version", 0) or 0) if already else 0
    if already and cur_ver >= _FILTER_RETRY_HOOK_VERSION:
        _HOOK_INSTALLED = True
        return True

    orig = getattr(orig, "_ccn_orig", orig)

    async def _iter_llm_responses_with_filter_retry(
        self, *, include_model: bool = True
    ):
        req = getattr(self, "req", None)
        parts = getattr(req, "extra_user_content_parts", None) if req is not None else None
        can_strip_gr = bool(include_model and req is not None and has_group_recent_part(parts))

        has_chunk = False
        has_visible_chunk = False
        filter_err = None
        filter_exc: Exception | None = None
        empty_final_resp = None

        try:
            async for resp in guard_llm_response_stream(
                orig(self, include_model=include_model), runner=self
            ):
                if getattr(resp, "is_chunk", False):
                    has_chunk = True
                    if _has_visible_output(resp):
                        has_visible_chunk = True
                    yield resp
                    continue
                if (
                    can_strip_gr
                    and getattr(resp, "role", "") == "err"
                    and is_content_filter_error(getattr(resp, "completion_text", ""))
                ):
                    filter_err = resp
                    break
                if (
                    _is_empty_final_assistant_resp(resp, has_visible_chunk=has_visible_chunk)
                    and not _is_runner_stopped(self)
                ):
                    empty_final_resp = resp
                    break
                yield resp
                return
        except Exception as exc:
            if not can_strip_gr or not is_content_filter_error(exc):
                raise
            filter_exc = exc

        if empty_final_resp is not None:
            st = _stats_store()
            st["empty_retries"] = int(st.get("empty_retries", 0) or 0) + 1
            reason = (
                "think_only_empty"
                if str(getattr(empty_final_resp, "reasoning_content", "") or "").strip()
                else "empty_response"
            )
            usage = getattr(empty_final_resp, "usage", None)
            out_tok = getattr(usage, "output", None) if usage is not None else None
            logger.warning(
                "[chatcore_neo] 主模型返回空正文（无工具调用），自动重试 1 次"
                f"　原因={reason} output_tokens={out_tok!r}"
            )
            retry_visible = False
            async for resp in guard_llm_response_stream(
                orig(self, include_model=include_model), runner=self
            ):
                if getattr(resp, "is_chunk", False):
                    if _has_visible_output(resp):
                        retry_visible = True
                    yield resp
                    continue
                if getattr(resp, "role", "") == "assistant" and _has_visible_output(resp):
                    st["empty_saved"] = int(st.get("empty_saved", 0) or 0) + 1
                    logger.info("[chatcore_neo] 空正文自动重试成功，已拿回正常回复")
                elif _is_empty_final_assistant_resp(resp, has_visible_chunk=retry_visible):
                    st["empty_failed"] = int(st.get("empty_failed", 0) or 0) + 1
                    logger.warning("[chatcore_neo] 空正文自动重试后仍无正文，放弃重试")
                yield resp
                return
            if retry_visible:
                st["empty_saved"] = int(st.get("empty_saved", 0) or 0) + 1
                logger.info("[chatcore_neo] 空正文流式重试成功，已拿回正常回复")
            else:
                st["empty_failed"] = int(st.get("empty_failed", 0) or 0) + 1
            return

        if filter_err is None and filter_exc is None:
            return
        if has_chunk:
            if filter_exc is not None:
                raise filter_exc
            if filter_err is not None:
                yield filter_err
            return

        st = _stats_store()
        st["retries"] = int(st.get("retries", 0) or 0) + 1
        err_msg = (
            getattr(filter_err, "completion_text", "")
            if filter_err is not None
            else f"{type(filter_exc).__name__}: {filter_exc}"
        )
        st["last_error"] = str(err_msg or "")[:200]
        logger.info(
            "[chatcore_neo] 主模型触发内容过滤，尝试摘除跨会话近况后同模型重试"
            f"　原因={st['last_error'][:100]!r}"
        )

        orig_parts = list(parts)
        req.extra_user_content_parts = strip_group_recent_parts(orig_parts)
        rc_snapshot = _strip_group_recent_from_run_context(self)

        retry_err = None
        retry_chunk = False
        try:
            async for resp in guard_llm_response_stream(
                orig(self, include_model=include_model), runner=self
            ):
                if getattr(resp, "is_chunk", False):
                    retry_chunk = True
                    yield resp
                    continue
                if getattr(resp, "role", "") == "err":
                    retry_err = resp
                    break
                st["saved"] = int(st.get("saved", 0) or 0) + 1
                logger.info(
                    "[chatcore_neo] 去掉跨会话近况后主模型重试成功，已免切回退模型"
                )
                yield resp
                return
            else:
                if retry_chunk:
                    st["saved"] = int(st.get("saved", 0) or 0) + 1
                    logger.info(
                        "[chatcore_neo] 去掉跨会话近况后主模型流式重试成功，已免切回退模型"
                    )
                return
        except Exception:
            req.extra_user_content_parts = orig_parts
            _restore_run_context_user_msg(rc_snapshot)
            st["fell_back"] = int(st.get("fell_back", 0) or 0) + 1
            logger.info(
                "[chatcore_neo] 去掉跨会话近况后主模型仍异常，已恢复原上下文并交由回退模型"
            )
            raise

        # 摘除后仍收到 role="err"：恢复原始分片再交给框架切回退模型
        req.extra_user_content_parts = orig_parts
        _restore_run_context_user_msg(rc_snapshot)
        st["fell_back"] = int(st.get("fell_back", 0) or 0) + 1
        logger.info(
            "[chatcore_neo] 去掉跨会话近况后主模型仍失败，已恢复原上下文并交由回退模型"
        )
        if retry_err is not None:
            if has_chunk or retry_chunk:
                cur_txt = str(getattr(retry_err, "completion_text", "") or "")
                if "content filter" not in cur_txt.lower():
                    retry_err.completion_text = f"{cur_txt} (content filter)".strip()
            yield retry_err

    _iter_llm_responses_with_filter_retry._ccn_filter_retry_hook = True  # type: ignore[attr-defined]
    _iter_llm_responses_with_filter_retry._ccn_hook_version = _FILTER_RETRY_HOOK_VERSION  # type: ignore[attr-defined]
    _iter_llm_responses_with_filter_retry._ccn_orig = orig  # type: ignore[attr-defined]
    _iter_llm_responses_with_filter_retry.__name__ = getattr(
        orig, "__name__", "_iter_llm_responses"
    )
    _iter_llm_responses_with_filter_retry.__doc__ = getattr(orig, "__doc__", None)
    ToolLoopAgentRunner._iter_llm_responses = _iter_llm_responses_with_filter_retry
    _HOOK_INSTALLED = True
    return True


def uninstall_cross_session_filter_retry() -> bool:
    """还原 `ToolLoopAgentRunner._iter_llm_responses`（排障/测试收尾用）。"""
    global _HOOK_INSTALLED
    try:
        from astrbot.core.agent.runners.tool_loop_agent_runner import (
            ToolLoopAgentRunner,
        )
    except Exception:
        return False
    cur = getattr(ToolLoopAgentRunner, "_iter_llm_responses", None)
    if cur is None or not getattr(cur, "_ccn_filter_retry_hook", False):
        _HOOK_INSTALLED = False
        return False
    orig = getattr(cur, "_ccn_orig", None)
    if orig is None:
        return False
    ToolLoopAgentRunner._iter_llm_responses = orig
    _HOOK_INSTALLED = False
    return True
