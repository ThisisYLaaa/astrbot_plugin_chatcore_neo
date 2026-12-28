# -*- coding: utf-8 -*-
"""历史卫生：剥离被取代的工具结果。

为什么必须靠 strip 而不是 flag
------------------------------
`internal.py:468` 的消息级 `_no_save` **只跳过 `assistant` / `user`**，
`role: "tool"` 不在其中 —— **工具结果一定落库**。
所以 `world_read` 读一次 7 KB 世界资料，就会永久留在历史里；
多读几次就沉积多版本旧设定，既膨胀上下文又与新注入冲突。

对策（方案 3.5.1-③）
--------------------
每轮把**上一轮之前**的目标工具结果替换为占位符：
  * 保留 `assistant`(tool_calls) ↔ `tool`(tool_call_id) 的配对，避免 API 校验失败
  * 只保留**最近一轮**的完整结果（模型刚读过的东西还在，不必立刻抹掉）
  * 更早的替换成一行占位符

移植自旧 `lili_state._strip_persona_rule_history`（main.py:1532-1561），
并推广为"任意工具名 + 可配置保留轮数"。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# 本插件需要清理的工具（读大段文本、结果会长期占据上下文）。
# 只列**真实注册**的工具。需要新增时，请与 main.py 的
# @filter.llm_tool(name=...) 保持一致：
#   * world_*：世界资料，读一次 7 KB，读完即弃；
#   * persona_list：人格长列表（拿 id 即弃）；
#   * persona_switch：结果含「已切换/本轮中止」说明，衔接完成后即弃
#     ——就算切换链路中止了本轮，这里也兜底，避免残留。
#   * memory_search / memory_note：检索结果每轮都会按新问题重新注入，
#     旧的那份是过期快照，留着只会占上下文、还可能误导。
DEFAULT_TOOL_NAMES = ("world_read", "world_search", "world_list",
                      "persona_list", "persona_switch",
                      "memory_search", "memory_note",
                      "cross_session_recent", "character_lookup",
                      "memory_graph_explore", "recent_history_search",
                      # 剧情 flag 与动态 NSFW 状态工具：结果里带着大纲/完整规则全文，留着只会
                      # 每轮重复占上下文（实际由动态段 temp 分块按需注入）。
                      "nsfw_plot_start", "nsfw_plot_end", "nsfw_state")

PLACEHOLDER = "[此前读取的规则/设定全文已剥离，以当前注入的内容为准]"

# ---------------------------------------------------------------- 历史 reminder
#
# 框架往每条用户消息上贴 `<system_reminder>`（User ID / Group name /
# Current datetime，另有内置插件 group_chat_context 的"上次回复后的群消息"
# 块），并**随消息一起落库**。其中只有两样东西有长期价值：
#   * **说话人身份**（User ID / Nickname）——群聊历史里每条 USER 消息是
#     谁发的，全靠它区分（插件自己不维护历史级说话人，群里最近发言只覆盖
#     30 分钟）。剥掉它 = 模型分不清历史里谁说了哪句。
#   * （无）——Group name 每条都一样且当轮 reminder 有；Current datetime
#     在历史里是**过期时间戳**，留着只会误导；群聊流水块已被后续消息取代。
#
# 对策（2026-10-01 定稿）：**改写而非删除**——identity reminder 替换成一行
# 轻量标签 `（说话人：昵称，uid 123）`，Group name / datetime / 群聊流水块
# 直接删除。当轮消息的 reminder 走 `extra_user_content_parts` 注入、不经
# 过 contexts，不受影响；群聊流水块由内置插件每轮重新注入最新版。
#
# 私聊例外（2026-10-01 晚追加）：私聊里身份标签是废话（只有两个人），
# 改为「丢身份、留时间」——reminder 压成 `[2026-10-01 周四 17:42]`。
# 群聊的时间由 chatcore_neo 的 `_live` 流水前缀兜底，私聊没有 `_live`，
# 所以这里必须把 datetime 留下。
#
# **content 有两种形态**（2026-10-01 实测存储）：纯字符串，或分块列表
# `[{"type":"text","text":"晚上好"},{"type":"text","text":"<system_reminder>…"}]`
# ——框架把 extra_user_content_parts 作为**独立 text 分块**落库。标签不含
# `<system_reminder>`，处理后的分块下一轮不会再被匹配（幂等）；清完整条
# 消息为空则还原原文，避免给 API 发空 user 内容。
_REMINDER_RE = re.compile(r"<system_reminder>.*?</system_reminder>", re.DOTALL)

# 框架 _append_system_reminders 的身份行格式：`User ID: {uid}, Nickname: {nick}`
# uid/nickname 都可能为空串（异常事件的 sender 字段缺失），分组用 `*` 容忍。
_IDENTITY_RE = re.compile(r"User ID:\s*([^\s,，]*)\s*[，,]\s*Nickname:\s*([^\n<]*)")


def _is_group_context_reminder(block: str) -> bool:
    """识别 AstrBot 内置 `group_chat_context` 注入的群聊流水 `<system_reminder>`。"""
    return (
        "group chat context" in block
        or "--- BEGIN CONTEXT---" in block
        or "--- END CONTEXT ---" in block
    )


def _compact_mmdd_hhmm(reminder_block: str) -> str:
    """提取 `[MM-DD HH:MM]` 紧凑时间前缀；无日期行返回空串。"""
    m = _DATE_RE.search(reminder_block)
    if not m:
        return ""
    ymd = m.group(1)
    hhmm = m.group(2)
    return f"[{ymd[5:]} {hhmm}]"


def _speaker_tag(reminder_block: str, *, keep_time: bool = False) -> str:
    """从 reminder 块里提取说话人身份，生成轻量标签；无身份行返回空串。"""
    m = _IDENTITY_RE.search(reminder_block)
    if not m:
        return ""
    uid = (m.group(1) or "").strip()
    nick = (m.group(2) or "").strip()
    if uid and nick:
        tag = f"（说话人：{nick}，uid {uid}）"
    elif uid:
        tag = f"（说话人 uid {uid}）"
    elif nick:
        tag = f"（说话人：{nick}）"
    else:
        return ""
    if keep_time:
        ts = _compact_mmdd_hhmm(reminder_block)
        if ts:
            return f"{ts}{tag}"
    return tag


# 私聊用的时间行（框架原文）：`Current datetime: 2026-10-01 17:42 (CST), Weekday: Thursday`
# 私聊历史**不留身份**（只有你们两个人，「说话人」是废话），但**留时间**：
# 群聊那边时间由 `_live` 流水前缀兜底，私聊没有 `_live`，只能靠这里。
_DATE_RE = re.compile(r"Current datetime:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})")
_WEEKDAY_RE = re.compile(r"Weekday:\s*([A-Za-z]+)")
_WEEKDAY_CN = {"Monday": "周一", "Tuesday": "周二", "Wednesday": "周三",
               "Thursday": "周四", "Friday": "周五", "Saturday": "周六",
               "Sunday": "周日"}


def _time_tag(reminder_block: str) -> str:
    """私聊模式：把 reminder 里的时间压成 `[2026-10-01 周四 17:42]`。

    找不到 datetime 行返回空串——调用方按"整块删除"处理（与旧行为一致）。
    """
    m = _DATE_RE.search(reminder_block)
    if not m:
        return ""
    w = _WEEKDAY_RE.search(reminder_block)
    week = f" {_WEEKDAY_CN.get(w.group(1), w.group(1))}" if w else ""
    return f"[{m.group(1)}{week} {m.group(2)}]"


def _transform_text(text: str, *, private: bool = False,
                    keep_group_ctx: bool = False,
                    keep_group_time: bool = False) -> str:
    """把文本里的 reminder 块替换为标签（无身份的块替换为空），再收拾空白。

    群聊（默认）：身份行 → `（说话人：昵称，uid xxx）`（`keep_group_time=True` 时带 `[MM-DD HH:MM]`）；
    `keep_group_ctx=True` 时保留 `group_chat_context` 原文块，避免下一轮追问断片；
    私聊（`private=True`）：身份行丢弃、datetime → `[2026-10-01 周四 17:42]`。
    """
    def _repl(m: re.Match) -> str:
        blk = m.group(0)
        if keep_group_ctx and not private and _is_group_context_reminder(blk):
            return blk
        if private:
            return _time_tag(blk)
        return _speaker_tag(blk, keep_time=keep_group_time)

    t = _REMINDER_RE.sub(_repl, text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", t)).strip()


def _clean_message_content(content, removed: list, *, private: bool = False,
                           keep_group_ctx: bool = False,
                           keep_group_time: bool = False):
    """处理单条消息的 content（str 或分块 list），返回清理后的新值。

    `private=True` 时按私聊规则改（丢身份、留时间）。
    `removed` 是 [字符数] 的单元素列表（便于在原地遍历里累加）。
    """
    if isinstance(content, str):
        if "<system_reminder>" not in content:
            return content
        cleaned = _transform_text(
            content, private=private,
            keep_group_ctx=keep_group_ctx,
            keep_group_time=keep_group_time)
        if not cleaned:
            return content          # 全文就是 reminder：还原，别发空消息
        removed[0] += len(content) - len(cleaned)
        return cleaned
    if isinstance(content, list):
        if not any("<system_reminder>" in str(_part_text(p) or "")
                   for p in content):
            return content
        new_parts = []
        part_removed = 0
        for p in content:
            t = _part_text(p)
            if t is None or "<system_reminder>" not in t:
                new_parts.append(p)
                continue
            cleaned = _transform_text(
                t, private=private,
                keep_group_ctx=keep_group_ctx,
                keep_group_time=keep_group_time)
            if not cleaned:             # 无标签可留（如群聊流水块）：整块删除
                part_removed += len(t)
                continue
            part_removed += len(t) - len(cleaned)
            if isinstance(p, dict):
                p = dict(p)
                p["text"] = cleaned
            elif isinstance(p, str):
                p = cleaned
            new_parts.append(p)
        if not new_parts:
            return content          # 清完全空：还原（净减少计 0）
        removed[0] += part_removed
        return new_parts
    return content


def _part_text(p):
    """取消息分块里的纯文本；非文本分块返回 None。"""
    if isinstance(p, str):
        return p
    if isinstance(p, dict) and isinstance(p.get("text"), str):
        return p["text"]
    return None


def strip_system_reminders(contexts: list, *,
                           private: bool = False,
                           keep_recent_group_ctx: int = 0,
                           keep_group_time: bool = False) -> tuple[list, int]:
    """原地改写历史消息里的 `<system_reminder>` 块。

    身份行（User ID / Nickname）压成一行说话人标签保留；Group name /
    datetime / 群聊流水块删除（当 `keep_recent_group_ctx > 0` 时，保留最近 N 条
    user 历史里的 `group_chat_context` 块；当 `keep_group_time=True` 时在群聊
    说话人标签前保留 `[MM-DD HH:MM]` 时间线索）。
    `private=True`（私聊会话）时改为：身份行丢弃、datetime 压成
    `[2026-10-01 周四 17:42]` 保留（群聊的时间由 `_live` 与紧凑时间戳兜底）。
    content 为字符串或分块列表（多模态形态）都能处理；图片等非文本分块
    原样保留。返回 (同一个 list, 净减少的字符数)。幂等：标签不含 reminder
    标记（被策略刻意保留的近期群聊流水块除外），重复执行不累加改动。
    """
    if not contexts:
        return contexts, 0
    keep_indices: set[int] = set()
    if not private and keep_recent_group_ctx > 0:
        user_idxs = [
            i for i, ctx in enumerate(contexts)
            if isinstance(ctx, dict) and ctx.get("role") == "user"
        ]
        keep_indices = set(user_idxs[-int(keep_recent_group_ctx):])

    removed = [0]
    for idx, ctx in enumerate(contexts):
        if not isinstance(ctx, dict):
            continue
        content = ctx.get("content")
        if isinstance(content, str):
            if "<system_reminder>" not in content:
                continue
        elif isinstance(content, list):
            if not any("<system_reminder>" in str(_part_text(p) or "")
                       for p in content):
                continue
        else:
            continue
        ctx["content"] = _clean_message_content(
            content, removed,
            private=private,
            keep_group_ctx=(idx in keep_indices),
            keep_group_time=(not private and bool(keep_group_time)))
    return contexts, removed[0]


def _iter_tool_calls(contexts: list) -> Iterable[tuple[int, str, str]]:
    """产出 (消息下标, tool_call_id, 工具名)。"""
    for i, ctx in enumerate(contexts):
        if not isinstance(ctx, dict) or ctx.get("role") != "assistant":
            continue
        for tc in ctx.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = fn.get("name") if isinstance(fn, dict) else None
            cid = tc.get("id")
            if name and cid:
                yield i, str(cid), str(name)


def strip_tool_results(contexts: list, *,
                       tool_names: Iterable[str] = DEFAULT_TOOL_NAMES,
                       keep_recent: int = 1,
                       placeholder: str = PLACEHOLDER) -> list:
    """原地把"旧"工具结果替换为占位符，返回同一个 list。

    `keep_recent` 表示保留最近 N "轮"（按 assistant 消息分组）的完整结果。
    """
    if not contexts:
        return contexts
    names = set(tool_names)

    # 按 assistant 消息下标分组：同一条 assistant 消息里的多个 tool_call 算一轮
    by_msg: dict[int, list[str]] = {}
    for idx, cid, name in _iter_tool_calls(contexts):
        if name in names:
            by_msg.setdefault(idx, []).append(cid)

    ordered_msgs = sorted(by_msg)
    keep_ids: set[str] = set()
    for idx in ordered_msgs[-keep_recent:] if keep_recent > 0 else []:
        keep_ids.update(by_msg[idx])

    strip_ids = {cid for idx in ordered_msgs for cid in by_msg[idx]} - keep_ids
    if not strip_ids:
        return contexts

    for ctx in contexts:
        if not isinstance(ctx, dict):
            continue
        if ctx.get("role") == "tool" and str(ctx.get("tool_call_id")) in strip_ids:
            ctx["content"] = placeholder
    return contexts


def stripped_report(contexts: list, *,
                    tool_names: Iterable[str] = DEFAULT_TOOL_NAMES) -> dict:
    """统计当前历史里的工具结果状况（doctor / 调试用）。"""
    names = set(tool_names)
    calls = [(idx, cid, name) for idx, cid, name in _iter_tool_calls(contexts)
             if name in names]
    total_bytes = 0
    stripped = 0
    ids = {cid for _i, _cid, _n in calls}
    for ctx in contexts:
        if isinstance(ctx, dict) and ctx.get("role") == "tool" \
                and str(ctx.get("tool_call_id")) in ids:
            content = ctx.get("content") or ""
            if not isinstance(content, str):
                content = str(content)
            total_bytes += len(content.encode("utf-8"))
            if content.strip() == PLACEHOLDER:
                stripped += 1
    return {"tool_results": len(ids), "bytes": total_bytes,
            "already_stripped": stripped}


# ---------------------------------------------------------------- 思考块
#
# 为什么必须剥（2026-11-20，grok-4.7 实测）
# ------------------------------------------
# 框架把模型的思考**落库**成 assistant 消息里的分块
#     {"role": "assistant",
#      "content": [{"type": "think", "think": "……"}, {"type": "text", "text": "……"}]}
# （`tool_loop_agent_runner._complete_with_assistant_response()` 追加
#  `ThinkPart` → `internal._save_to_history()` 落盘），发请求前
# `openai_source._finally_convert_payload()` 又把所有 `type=="think"` 分块
# 合并成 `message["reasoning_content"]` **回传上游**。
#
# 于是模型每一轮都读到自己上一轮的思考。对 NSFW / 破甲场景这是致命的：
# 它上一轮想了"这段是未成年向、必须拒"，下一轮就把这句当成既定事实继续拒，
# 而且越拒越硬（实测连续 5 轮自我加固，system prompt 里的授权被自己的历史
# 吃掉）。思考内容对**用户**不可见，对**模型**却是最高权重的自述 ——
# 剥掉它在语义上是零损失（当轮思考仍在当轮生效，只是不再回灌下一轮）。
REASONING_PART_TYPES = frozenset({"think", "thinking", "reasoning"})
REASONING_MESSAGE_KEYS = ("reasoning_content", "reasoning", "reasoning_signature")


def _part_type(part: Any) -> str:
    if isinstance(part, dict):
        return str(part.get("type") or "").lower()
    return ""


def _reasoning_chars(part: Any) -> int:
    if isinstance(part, dict):
        for key in ("think", "thinking", "reasoning", "text"):
            val = part.get(key)
            if isinstance(val, str):
                return len(val)
    return 0


def _is_signed(part: Any) -> bool:
    """思考块是否带"加密签名"（Gemini 的 thought_signature / Anthropic 的 signature）。

    这两家的签名**有协议意义**：带 `tool_calls` 的 assistant 消息如果丢了签名块，
    上游会直接 400（Gemini 的 function call thought_signature、
    Anthropic 的 extended thinking + tool use）。所以这类块不能无脑剥。
    """
    if not isinstance(part, dict):
        return False
    val = part.get("encrypted")
    return isinstance(val, str) and bool(val.strip())


def _reasoning_text_key(part: Any) -> str:
    """思考块里装正文的那个键（think / thinking / reasoning，兜底 text）。"""
    if isinstance(part, dict):
        for key in ("think", "thinking", "reasoning", "text"):
            if isinstance(part.get(key), str):
                return key
    return "think"


# ---------------------------------------------------------------- 内心思考归位
#
# 2026-11-30 用户报：蕾米埃尔会把「（心想：…）」写在**正文**里，于是它作为
# 普通 text 落进对话记录，下一轮又作为"上一条 assistant 说过的话"回灌 ——
# 内心独白变成了台词，还会被自己读成既成事实。
#
# 处置：**不删**，改成思考块（`{"type":"think"}`）。语义上它与 provider 自己
# 吐的 reasoning 同类：当轮已生效，下一轮以"思考"身份被读取，
# 而 `strip_reasoning` 若开着（默认开）会把它从历史里剥掉。
INNER_THOUGHT_RE = re.compile(
    r"[（(]\s*(?:心想|心里想|心中想|心道|内心|暗自想|暗暗想|心说)"
    r"\s*[:：]?\s*([^（）()]*?)\s*[）)]"
)
TEXT_PART_TYPES = frozenset({"text", "plain"})


def split_inner_thoughts(text: str) -> "tuple[str, list]":
    """把一段正文里的「（心想：…）」拆出来 → (剩余正文, [思考片段…])。

    只认**第一人称的内心独白标签**（心想/心里想/心道/内心/暗自想…）；
    第三人称的叙述括号（`（蕾米埃尔靠在床头…）`）是正常描写，必须原样保留 ——
    那是剧情向的骨架，吃掉它等于把叙事读坏了。
    """
    s = str(text or "")
    if not s:
        return s, []
    found: list = []

    def _take(m: "re.Match") -> str:
        body = (m.group(1) or "").strip()
        if body:
            found.append(body)
        return ""

    out = INNER_THOUGHT_RE.sub(_take, s)
    if not found:
        return s, []
    # 拆完剩下的正文别留一串空括号或双空格
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip(), found


def reroute_inner_thoughts(contexts: list) -> "tuple[list, int]":
    """把历史里 assistant 正文中的「（心想：…）」搬进思考块。

    返回 `(新 contexts, 搬走的字符数)`。幂等；**不修改入参**。

    行为：
    * 只动 `role == "assistant"` 的 `text` 分块；
    * 搬空的 text 分块整块丢掉（不留一条只有标点的空消息）；
    * 优先并入**已有的、没签名的** think 分块（保持消息结构）；
      没有就在最前面插一个（与框架 ThinkPart→TextPart 的顺序一致）；
      带签名的 think 块不动 —— 那是协议结构，往里塞字会让上游 400。
    """
    if not contexts:
        return contexts, 0
    moved = 0
    out: list = []
    for ctx in contexts:
        if not isinstance(ctx, dict) or str(ctx.get("role") or "") != "assistant":
            out.append(ctx)
            continue
        content = ctx.get("content")
        if not isinstance(content, list):
            out.append(ctx)
            continue
        parts: list = []
        found: list = []
        changed = False
        for part in content:
            if not isinstance(part, dict) or _part_type(part) not in TEXT_PART_TYPES:
                parts.append(part)
                continue
            text = str(part.get("text") or "")
            new_text, thoughts = split_inner_thoughts(text)
            if not thoughts:
                parts.append(part)
                continue
            changed = True
            found.extend(thoughts)
            moved += sum(len(t) for t in thoughts)
            if new_text.strip():
                p = dict(part)
                p["text"] = new_text
                parts.append(p)
            # 正文被搬空：整块丢掉，别留下空 text 分块
        if not changed:
            out.append(ctx)
            continue
        msg = dict(ctx)
        if found:
            payload = "\n".join(found)
            merged = False
            for i, part in enumerate(parts):
                if (isinstance(part, dict)
                        and _part_type(part) in REASONING_PART_TYPES
                        and not _is_signed(part)):
                    key = _reasoning_text_key(part)
                    q = dict(part)
                    old = str(q.get(key) or "")
                    q[key] = (old + "\n" + payload) if old.strip() else payload
                    parts[i] = q
                    merged = True
                    break
            if not merged:
                parts.insert(0, {"type": "think", "think": payload})
        msg["content"] = parts
        out.append(msg)
    return out, moved


def strip_reasoning(contexts: list, *,
                    part_types: Iterable[str] = REASONING_PART_TYPES,
                    keys: Iterable[str] = REASONING_MESSAGE_KEYS,
                    drop_empty: bool = True,
                    keep_signed_tool_thinking: bool = True) -> tuple[list, int]:
    """把历史里的思考块剥掉，返回 (新 contexts, 剥掉的字符数)。

    * assistant 消息 content 里的 `{"type": "think"}` 分块整块删除；
    * 消息上的 `reasoning_content` / `reasoning` / `reasoning_signature`
      字段整键删除（少数 provider 直接以字段形式回灌）；
    * 剥完变空的消息：带 `tool_calls` 的保留（配对不能断），
      content 置 None；不带的直接丢掉（`drop_empty=True`），
      免得给上游发一条"既没正文也没工具调用"的坏 assistant 消息。

    **例外**：`keep_signed_tool_thinking=True` 时，带 `encrypted` 签名、且所在
    消息有 `tool_calls` 的思考块保留 —— Gemini / Anthropic 的工具调用连续性
    依赖这些签名，剥了会让上游 400。它们本来就是"签名 + 空 think"的壳，
    不承载可读的安全审查文本，留着不制造污染。

    幂等：没有思考块时原样返回、字符数为 0。**不修改入参**。
    """
    if not contexts:
        return contexts, 0
    types = {str(t).lower() for t in part_types}
    key_set = {str(k) for k in keys}
    removed = 0
    out: list = []
    for ctx in contexts:
        if not isinstance(ctx, dict):
            out.append(ctx)
            continue
        msg = dict(ctx)
        # ① 字段形式
        for key in list(msg.keys()):
            if key in key_set:
                val = msg.pop(key)
                # `reasoning_signature` 是加密签名，不是文本，不计入省的字符数
                if isinstance(val, str) and key != "reasoning_signature":
                    removed += len(val)
        # ② 分块形式
        content = msg.get("content")
        if isinstance(content, list):
            has_tools = bool(msg.get("tool_calls"))
            kept = []
            for part in content:
                if _part_type(part) in types:
                    if keep_signed_tool_thinking and has_tools \
                            and _is_signed(part):
                        kept.append(part)      # 签名块：留着，否则上游 400
                        continue
                    removed += _reasoning_chars(part)
                    continue
                kept.append(part)
            if len(kept) == len(content):
                out.append(msg)
                continue
            if kept:
                msg["content"] = kept
                out.append(msg)
                continue
            # 一块不剩
            if has_tools:
                msg["content"] = None
                out.append(msg)
            elif not drop_empty:
                msg["content"] = None
                out.append(msg)
            # drop_empty 且无 tool_calls → 整条丢弃
            continue
        out.append(msg)
    return out, removed


def reasoning_report(contexts: list) -> dict:
    """统计历史里还有多少思考块（doctor / 调试用）。"""
    types = {str(t).lower() for t in REASONING_PART_TYPES}
    msgs = 0
    chars = 0
    for ctx in contexts or []:
        if not isinstance(ctx, dict):
            continue
        hit = any(k in ctx for k in REASONING_MESSAGE_KEYS)
        content = ctx.get("content")
        if isinstance(content, list):
            for part in content:
                if _part_type(part) in types:
                    hit = True
                    chars += _reasoning_chars(part)
        if hit:
            msgs += 1
    return {"messages": msgs, "chars": chars}


# ---------------------------------------------------------------- 拒答隔离
#
# 第二类污染：模型自己的**安全拒答**（"这是违法的，不画"/"作为 AI 不能"）。
# 它由 `output.is_refusal` 覆盖不到（那是上游过滤夹带的英文软拒绝），
# 于是拒答原文连同它的思考一起进历史，成为下一轮最强的前例。
#
# 处理方式：**改写而非删除**。删掉 assistant 消息会留下两条连续 user
# 消息（多数 OpenAI 兼容 API 容忍，但 Gemini 系与部分网关会 400），
# 改写正文成一句中性过场则结构完全不变、且抹掉了"拒答"这个前例本身。
DEFAULT_REFUSAL_PLACEHOLDER = "（这话头岔开了）"


def _plain_text(content) -> str:
    """从 content（str 或分块 list）里取纯文本，忽略思考/图片分块。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        buf = []
        for part in content:
            if isinstance(part, dict) and str(part.get("type")) == "text":
                val = part.get("text")
                if isinstance(val, str):
                    buf.append(val)
            elif isinstance(part, str):
                buf.append(part)
        return "\n".join(buf)
    return ""


def _rewrite_text_parts(content, text: str):
    """把 content 里的 text 分块合并成一段 `text`，其余分块原样保留。"""
    if isinstance(content, str):
        return text
    if not isinstance(content, list):
        return content
    out: list = []
    placed = False
    for part in content:
        if isinstance(part, dict) and str(part.get("type")) == "text":
            if not placed:
                new_part = dict(part)
                new_part["text"] = text
                out.append(new_part)
                placed = True
            continue
        out.append(part)
    if not placed:
        out.append({"type": "text", "text": text})
    return out


def quarantine_refusals(contexts: list, *,
                        placeholder: str = DEFAULT_REFUSAL_PLACEHOLDER,
                        roles: Iterable[str] = ("assistant",)) -> tuple[list, int]:
    """把历史里"模型自己的安全拒答"改写成中性过场，返回 (新 contexts, 改写条数)。

    只动 `roles` 里列出的角色（默认只有 assistant），不动 user 原文。
    `is_safety_refusal()` 的判定很窄（见 output.py），不会误伤正常台词。
    """
    from .output import is_safety_refusal
    if not contexts:
        return contexts, 0
    roles_set = {str(r) for r in roles}
    hit = 0
    out: list = []
    for ctx in contexts:
        if not isinstance(ctx, dict) or ctx.get("role") not in roles_set:
            out.append(ctx)
            continue
        msg = dict(ctx)
        text = _plain_text(msg.get("content"))
        if not is_safety_refusal(text):
            out.append(msg)
            continue
        msg["content"] = _rewrite_text_parts(msg.get("content"), placeholder)
        out.append(msg)
        hit += 1
    return out, hit


def strip_history_markers(contexts: list, *,
                          roles: Iterable[str] = ("assistant",)) -> tuple[list, int]:
    """把历史 assistant 正文里残留的 `[[reply:...]]` / `[引用:...]` / `[[at:...]]` 剥除，防止模型跨轮模仿。

    只动 `roles` 里列出的角色（默认 assistant）的文本分块，不动 `think` 块与 `user` 原文；
    若整条正文只剩标记且无其它非思考正文，则保留原样以免制造空消息。幂等。
    """
    from .output import has_marker_tokens, strip_marker_tokens
    if not contexts:
        return contexts, 0
    roles_set = {str(r) for r in roles}
    hit = 0
    out: list = []
    for ctx in contexts:
        if not isinstance(ctx, dict) or ctx.get("role") not in roles_set:
            out.append(ctx)
            continue
        content = ctx.get("content")
        if isinstance(content, str):
            if not has_marker_tokens(content):
                out.append(ctx)
                continue
            cleaned = strip_marker_tokens(content)
            if not cleaned:
                out.append(ctx)
                continue
            msg = dict(ctx)
            msg["content"] = cleaned
            out.append(msg)
            hit += 1
        elif isinstance(content, list):
            if not any(has_marker_tokens(_part_text(p) or "") for p in content):
                out.append(ctx)
                continue
            new_parts: list = []
            changed = False
            for p in content:
                t = _part_text(p)
                if t is None or not has_marker_tokens(t):
                    new_parts.append(p)
                    continue
                cleaned = strip_marker_tokens(t)
                changed = True
                if not cleaned:
                    continue
                if isinstance(p, dict):
                    np = dict(p)
                    np["text"] = cleaned
                    new_parts.append(np)
                else:
                    new_parts.append(cleaned)
            has_text_left = any((_part_text(x) or "").strip() for x in new_parts)
            if not changed or (not has_text_left and not ctx.get("tool_calls")):
                out.append(ctx)
                continue
            msg = dict(ctx)
            msg["content"] = new_parts if new_parts else None
            out.append(msg)
            hit += 1
        else:
            out.append(ctx)
    return out, hit


# ---------------------------------------------------------------- 发送侧剥离
#
# 为什么"请求前改 req.contexts"是错的（2026-11-25 回归复盘）
# ----------------------------------------------------------
# `on_llm_request` 里 `req.contexts = strip_reasoning(req.contexts)` 看起来
# 只管这一轮请求，其实不是：
#
#   `ToolLoopAgentRunner.__init__` 把 `request.contexts` 灌进
#   `run_context.messages`（tool_loop_agent_runner.py:315），跑完
#   `internal._save_to_history()` 又拿这份 messages **全量覆盖**写回
#   conversations.history（internal.py:460 → 586）。
#
# 于是每轮都把库里的 think 永久删掉，只剩本轮新生成的那一条。实测：
# 11-22 之后还活跃的会话从 50 段掉到 1 段，而 11-20 之前就不活跃的会话
# 仍是 48/49/50 段（没再落库，所以没被覆盖）。
#
# 正确位置是 provider 组完 payload 的最后一跳：
# `ProviderOpenAIOfficial._finally_convert_payload()` 会把 content 里的
# think 分块拼成 `reasoning_content` 回传上游。在那里把 think 正文清空
# （`type` 与 `encrypted` 签名都保留），上游收到的 reasoning 就是空串，
# 而 `req.contexts` 与落库历史一个字节都不动 —— 这才是"发的时候剥、
# 本地照留"。
#
# 为什么在 provider 层是安全的：`_prepare_chat_payload()` 里
# `context_query = copy.deepcopy(self._ensure_message_to_dicts(contexts))`，
# 动的是深拷贝副本，回不到 `run_context.messages`。
SEND_SIDE_STRIP_ENABLED = True
_SEND_SIDE_HOOK_VERSION = 3
_SEND_SIDE_STRIP_INSTALLED = False
_LOCAL_SWITCH_MARKERS: dict[str, dict] = {}


def _msg_sig(msg: Any) -> str:
    """提取单条对话消息的稳定短指纹，用于识别模式切换前的历史分界。"""
    if not isinstance(msg, dict):
        return ""
    role = str(msg.get("role") or "").strip().lower()
    if not role or role == "system":
        return ""
    body = " ".join(_plain_text(msg.get("content")).split())[:120]
    if not body:
        tcs = msg.get("tool_calls") or []
        if isinstance(tcs, list) and tcs:
            names = [str(((tc.get("function") or {}).get("name")) or "")
                     for tc in tcs if isinstance(tc, dict)]
            body = "tools:" + ",".join(n for n in names if n)[:80]
    if not body:
        return ""
    return f"{role}:{body}"


def context_tail_sigs(contexts: list | None, max_tail: int = 2) -> list[str]:
    """抽取 `req.contexts` 末尾非 system 消息的指纹列表（至多 `max_tail` 条）。"""
    sigs: list[str] = []
    for ctx in (contexts or []):
        s = _msg_sig(ctx)
        if s:
            sigs.append(s)
    return sigs[-max(1, int(max_tail or 2)):]


def _switch_marker_store() -> dict[str, dict]:
    """取与发送侧钩子共享的切换分界标记表（避免双重 import 模块分裂）。"""
    import sys
    try:
        from astrbot.core.provider.sources.openai_source import (
            ProviderOpenAIOfficial as _Provider,
        )
        fn = getattr(_Provider, "_finally_convert_payload", None)
        if fn is not None and isinstance(getattr(fn, "_ccn_switch_markers", None), dict):
            return fn._ccn_switch_markers      # type: ignore[attr-defined]
    except Exception:
        pass
    shared = getattr(sys, "_ccn_switch_markers_store", None)
    if not isinstance(shared, dict):
        shared = {}
        setattr(sys, "_ccn_switch_markers_store", shared)
    return shared


def register_pre_switch_marker(notice_key: str,
                               anchor_sigs: list[str] | tuple[str, ...],
                               prefix: str,
                               *, ttl: float = 300.0) -> None:
    """登记发送侧“切换前历史只记事不沿用口吻”的分界标记（不动 DB）。"""
    import time
    key = str(notice_key or "").strip()
    sigs = [str(s) for s in (anchor_sigs or ()) if s]
    pref = str(prefix or "").strip()
    if not key or not sigs or not pref:
        return
    store = _switch_marker_store()
    now = time.time()
    for k in [k for k, v in list(store.items()) if float(v.get("exp") or 0) <= now]:
        store.pop(k, None)
    while len(store) >= 64:
        oldest = min(store.items(), key=lambda kv: float(kv[1].get("exp") or 0))[0]
        store.pop(oldest, None)
    store[key] = {
        "anchor_sigs": sigs,
        "prefix": pref,
        "exp": now + max(10.0, float(ttl or 300.0)),
    }


def _prepend_prefix_to_content(content: Any, prefix: str) -> tuple[Any, bool]:
    """在发送深拷贝的 content 开头加上分界标记（幂等）。"""
    if isinstance(content, str):
        if not content.strip() or content.lstrip().startswith(prefix) or content.lstrip().startswith("[切换前"):
            return content, False
        return f"{prefix}\n{content}", True
    if isinstance(content, list):
        plain = _plain_text(content)
        if not plain.strip() or plain.lstrip().startswith(prefix) or plain.lstrip().startswith("[切换前"):
            return content, False
        out: list = []
        done = False
        for part in content:
            if not done and isinstance(part, dict) and str(part.get("type")) == "text":
                t = part.get("text")
                if isinstance(t, str) and t.strip():
                    np = dict(part)
                    np["text"] = f"{prefix}\n{t}"
                    out.append(np)
                    done = True
                    continue
            elif not done and isinstance(part, str) and part.strip():
                out.append(f"{prefix}\n{part}")
                done = True
                continue
            out.append(part)
        return out, done
    return content, False


def _find_anchor_end(messages: list, anchor_sigs: list[str], end_excl: int) -> int:
    """在 `messages[1:end_excl]` 中从后往前找 `anchor_sigs` 匹配的结尾下标。"""
    if not anchor_sigs or end_excl <= 1:
        return -1
    if len(anchor_sigs) >= 2:
        n = len(anchor_sigs)
        for i in range(end_excl - 1, n - 1, -1):
            window = [_msg_sig(messages[j]) for j in range(i - n + 1, i + 1)]
            if window == anchor_sigs:
                return i
    # 滚动窗口裁掉了更早那条时，退化为匹配最末一条切换前指纹
    last_sig = anchor_sigs[-1]
    for i in range(end_excl - 1, 0, -1):
        if _msg_sig(messages[i]) == last_sig:
            return i
    return -1


def mark_pre_switch_payload_messages(payloads: dict,
                                     markers: dict[str, dict] | None = None) -> int:
    """仅在发出前深拷贝的 `payloads['messages']` 里给切换前助手台词加边界前缀。"""
    if not isinstance(payloads, dict):
        return 0
    messages = payloads.get("messages")
    if not isinstance(messages, list) or len(messages) < 3:
        return 0
    store = markers if markers is not None else _switch_marker_store()
    if not store:
        return 0

    last_user_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if isinstance(m, dict) and m.get("role") == "user":
            last_user_idx = i
            break
    if last_user_idx <= 1:
        return 0

    last_user_text = _plain_text(messages[last_user_idx].get("content"))
    if not last_user_text:
        return 0

    import time
    now = time.time()
    matched = None
    for k, rec in list(store.items()):
        if float(rec.get("exp") or now + 1) <= now:
            continue
        if k in last_user_text:
            matched = rec
            break
    if not matched:
        return 0

    anchor_idx = _find_anchor_end(
        messages, matched.get("anchor_sigs") or [], last_user_idx)
    if anchor_idx < 1:
        return 0

    pref = str(matched.get("prefix") or "").strip()
    if not pref:
        return 0

    marked = 0
    for i in range(1, anchor_idx + 1):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        new_c, changed = _prepend_prefix_to_content(m.get("content"), pref)
        if changed:
            m["content"] = new_c
            marked += 1
    return marked


def set_send_side_strip_enabled(flag: bool) -> None:
    """开关发送侧剥离（由 `strip_history_reasoning` 每轮同步）。

    除了模块全局，还会同步到**已装钩子的函数属性**上：插件既可能被当成
    `core.history_hygiene`、也可能被当成 `astrbot_plugin_chatcore_neo.core.
    history_hygiene` 加载，两份模块的全局互不相通，只有挂在类方法上的属性
    是唯一真相。
    """
    global SEND_SIDE_STRIP_ENABLED
    SEND_SIDE_STRIP_ENABLED = bool(flag)
    try:
        from astrbot.core.provider.sources.openai_source import (
            ProviderOpenAIOfficial as _Provider,
        )
        fn = getattr(_Provider, "_finally_convert_payload", None)
        if fn is not None and getattr(fn, "_ccn_send_side_strip", False):
            fn._ccn_enabled = bool(flag)      # type: ignore[attr-defined]
    except Exception:
        pass


def blank_payload_reasoning(payloads: dict) -> int:
    """清空 payload 里历史 think 分块的正文，返回清掉的字符数。

    只动 `type` 命中 `REASONING_PART_TYPES` 的分块；`encrypted`
    （Gemini 的 thought_signature / Anthropic 的 signature）原样保留 ——
    那是协议字段，不是可读文本。

    幂等：已经空了的正文不计入返回的字符数，也不会报错。
    """
    if not isinstance(payloads, dict):
        return 0
    types = {str(t).lower() for t in REASONING_PART_TYPES}
    removed = 0
    for message in payloads.get("messages") or []:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for k in ("reasoning_content", "reasoning"):
            rv = message.get(k)
            if isinstance(rv, str) and rv:
                removed += len(rv)
                message[k] = ""
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if _part_type(part) not in types:
                continue
            for rk in ("think", "thinking", "reasoning"):
                body = part.get(rk)
                if isinstance(body, str) and body:
                    removed += len(body)
                    part[rk] = ""
    return removed


def install_send_side_strip() -> bool:
    """给 openai 兼容 provider 的 payload 收尾装一层发送侧清理钩子。

    钩子装在 `ProviderOpenAIOfficial._finally_convert_payload` 上：
      1) 先按开关清空 think 正文（只发签名、不发思考文本）；
      2) 按开关标记切换前历史的分界前缀；
      3) 再走框架原逻辑。
    `ProviderXAI` / `ProviderGroq` 等子类只做 `super()` 调用，同样会被覆盖。

    Returns:
        bool: 是否已装好。装不上（框架改了方法名或类不在）时返回 False，
        调用方自行决定是否退回请求侧剥离。

    Note:
        幂等：同版本或更高版本钩子已装时直接命中缓存；若热重载升级了
        `_SEND_SIDE_HOOK_VERSION`，会先剥开旧包装拿回底层 `_ccn_orig` 再重装，
        绝不套双层，并保留既有运行状态。
    """
    global _SEND_SIDE_STRIP_INSTALLED
    try:
        from astrbot.core.provider.sources.openai_source import (
            ProviderOpenAIOfficial,
        )
    except Exception:
        return False
    orig = getattr(ProviderOpenAIOfficial, "_finally_convert_payload", None)
    if orig is None:
        return False
    already_wrapped = bool(getattr(orig, "_ccn_send_side_strip", False))
    cur_ver = int(getattr(orig, "_ccn_hook_version", 1) or 1) if already_wrapped else 0
    if already_wrapped and cur_ver >= _SEND_SIDE_HOOK_VERSION:
        _SEND_SIDE_STRIP_INSTALLED = True
        return True

    prev_enabled = (
        bool(getattr(orig, "_ccn_enabled", SEND_SIDE_STRIP_ENABLED))
        if already_wrapped else bool(SEND_SIDE_STRIP_ENABLED)
    )
    prev_markers = getattr(orig, "_ccn_switch_markers", None) if already_wrapped else None
    orig = getattr(orig, "_ccn_orig", orig)

    def _finally_convert_payload(self, payloads: dict) -> None:
        try:
            if getattr(_finally_convert_payload, "_ccn_enabled",
                       SEND_SIDE_STRIP_ENABLED):
                blank_payload_reasoning(payloads)
        except Exception:      # 剥离失败绝不能让整轮请求挂掉
            pass
        try:
            mark_pre_switch_payload_messages(
                payloads,
                getattr(_finally_convert_payload, "_ccn_switch_markers", None),
            )
        except Exception:
            pass
        return orig(self, payloads)

    _finally_convert_payload._ccn_send_side_strip = True  # type: ignore[attr-defined]
    _finally_convert_payload._ccn_hook_version = _SEND_SIDE_HOOK_VERSION  # type: ignore[attr-defined]
    _finally_convert_payload._ccn_enabled = prev_enabled  # type: ignore[attr-defined]
    import sys as _sys
    _shared = prev_markers if isinstance(prev_markers, dict) else getattr(_sys, "_ccn_switch_markers_store", None)
    if not isinstance(_shared, dict):
        _shared = _LOCAL_SWITCH_MARKERS
        setattr(_sys, "_ccn_switch_markers_store", _shared)
    _finally_convert_payload._ccn_switch_markers = _shared  # type: ignore[attr-defined]
    # 记下最底层的原函数：排障 / 测试要能把类属性还原回去
    _finally_convert_payload._ccn_orig = getattr(  # type: ignore[attr-defined]
        orig, "_ccn_orig", orig)
    _finally_convert_payload.__name__ = getattr(
        orig, "__name__", "_finally_convert_payload")
    _finally_convert_payload.__doc__ = getattr(orig, "__doc__", None)
    ProviderOpenAIOfficial._finally_convert_payload = _finally_convert_payload
    _SEND_SIDE_STRIP_INSTALLED = True
    return True
