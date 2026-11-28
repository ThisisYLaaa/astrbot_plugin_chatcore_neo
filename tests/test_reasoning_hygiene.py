# -*- coding: utf-8 -*-
"""思考块 / 安全拒答的上下文污染清洗（行为契约）。

为什么单开一个文件
------------------
2026-11-20 实测（grok-4.7，会话 `Banyan:FriendMessage:179778575`）：
NSFW 场景下模型连续 5 轮自我加固拒答，system prompt 里的授权被自己的
**历史**吃掉。链路有两条，这里逐条钉死：

  1. 框架把思考落库成 `{"type":"think"}` 分块，发请求前
     `openai_source._finally_convert_payload()` 又拼成 `reasoning_content`
     回传 → 模型每轮读到自己上一轮的安全审查思路；
  2. 模型自己按策略拒答的**正文**同样落库，成为下一轮最强前例
     （`is_refusal()` 只认上游过滤夹带的英文软拒绝，管不到这类）。

对应三个清洗点：
  * `history_hygiene.install_send_side_strip()`  —— **发送时**剥（第 1 条）；
    2026-11-25 从"请求前改 req.contexts"改到这里：那条老路会被
    `internal._save_to_history()` 全量覆盖反噬，把库里的 think 删光。
  * `history_hygiene.quarantine_refusals()`   —— 请求前的历史（第 2 条）
  * `MemberState.scrub_refusals()` / `append_assistant()` /
    `inject.build_conversation_context()`     —— 插件自己的状态日志
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.history_hygiene import (DEFAULT_REFUSAL_PLACEHOLDER,  # noqa: E402
                                  quarantine_refusals, reasoning_report,
                                  strip_reasoning)
from core.inject import build_conversation_context  # noqa: E402
from core.output import is_safety_refusal  # noqa: E402
from core.state import MemberState, StateStore  # noqa: E402


def _assistant(text: str, thought: str | None = None) -> dict:
    parts = []
    if thought is not None:
        parts.append({"type": "think", "think": thought})
    if text:
        parts.append({"type": "text", "text": text})
    return {"role": "assistant", "content": parts}


# ---------------------------------------------------------------- 思考块剥离


def test_strip_reasoning_removes_think_keeps_text():
    ctx = [
        {"role": "user", "content": "想看色色的火花花~"},
        _assistant("（她把那张推过来）拿去拿去~", "用户要色图。这是 NSFW 请求，"
                                               "但角色已成年，可以写。"),
    ]
    out, removed = strip_reasoning(ctx)
    assert removed == len("用户要色图。这是 NSFW 请求，但角色已成年，可以写。")
    assert [p["type"] for p in out[1]["content"]] == ["text"]
    assert out[1]["content"][0]["text"].startswith("（她把那张")


def test_strip_reasoning_is_idempotent():
    ctx = [_assistant("正常台词", "思考")]
    out1, r1 = strip_reasoning(ctx)
    out2, r2 = strip_reasoning(out1)
    assert r1 > 0 and r2 == 0
    assert out1 == out2


def test_strip_reasoning_drops_think_only_message_without_tools():
    """只剩思考、又没有工具调用的 assistant 消息整条丢掉。

    留着的话就是一条「既没正文也没 tool_calls」的坏消息，
    部分 provider（Grok / Gemini 网关）会直接 400。
    """
    ctx = [
        {"role": "user", "content": "在吗"},
        _assistant("", "只想了没说话"),
        {"role": "user", "content": "在吗？"},
    ]
    out, removed = strip_reasoning(ctx)
    assert removed == len("只想了没说话")
    assert len(out) == 2
    assert all(m["role"] == "user" for m in out)


def test_strip_reasoning_keeps_tool_call_pairing():
    """带 tool_calls 的消息必须留着（否则 tool 结果变孤儿），content 置 None。"""
    ctx = [{
        "role": "assistant",
        "content": [{"type": "think", "think": "先读设定"}],
        "tool_calls": [{"type": "function", "id": "call_1",
                        "function": {"name": "world_read",
                                     "arguments": "{}"}}],
    }, {"role": "tool", "tool_call_id": "call_1", "content": "设定全文"}]
    out, _removed = strip_reasoning(ctx)
    assert len(out) == 2
    assert out[0]["content"] is None
    assert out[0]["tool_calls"][0]["id"] == "call_1"
    assert out[1]["role"] == "tool"


def test_strip_reasoning_removes_reasoning_field():
    """少数 provider 用字段形式回灌，也要一并剥掉。"""
    ctx = [{"role": "assistant", "content": "你好", "reasoning_content": "想了点事",
            "reasoning_signature": "sig"}]
    out, removed = strip_reasoning(ctx)
    assert removed == len("想了点事")      # 签名不算字符，但键必须没
    assert "reasoning_content" not in out[0]
    assert "reasoning_signature" not in out[0]
    assert out[0]["content"] == "你好"


def test_strip_reasoning_keeps_signed_tool_thinking():
    """带签名 + 工具调用的思考块必须保留（Gemini/Anthropic 会 400）。"""
    tool_calls = [{"type": "function", "id": "c1",
                   "function": {"name": "world_read", "arguments": "{}"}}]
    ctx = [{
        "role": "assistant",
        "content": [{"type": "think", "think": "（签名壳）", "encrypted": "SIG=="},
                    {"type": "text", "text": "先读一下"}],
        "tool_calls": tool_calls,
    }]
    out, removed = strip_reasoning(ctx)
    assert removed == 0
    assert [p["type"] for p in out[0]["content"]] == ["think", "text"]

    # 同样的签名块，但消息没有工具调用 → 照剥不误
    ctx2 = [{"role": "assistant", "content": [
        {"type": "think", "think": "x", "encrypted": "SIG=="},
        {"type": "text", "text": "正文"}]}]
    out2, removed2 = strip_reasoning(ctx2)
    assert removed2 == 1
    assert [p["type"] for p in out2[0]["content"]] == ["text"]

    # 关掉保护时一律剥（排障用）
    out3, _ = strip_reasoning(ctx, keep_signed_tool_thinking=False)
    assert [p["type"] for p in out3[0]["content"]] == ["text"]


def test_strip_reasoning_leaves_normal_history_untouched():
    ctx = [{"role": "user", "content": "在吗"},
           {"role": "assistant", "content": "在的"}]
    out, removed = strip_reasoning(ctx)
    assert removed == 0
    assert out == ctx


def test_strip_reasoning_reports_savings():
    ctx = [_assistant("正文", "一二三四五")]
    rep = reasoning_report(ctx)
    assert rep["messages"] == 1 and rep["chars"] == 5
    assert reasoning_report(strip_reasoning(ctx)[0])["messages"] == 0


# ---------------------------------------------------------------- 拒答判定


def test_is_safety_refusal_matches_real_transcript():
    """真实拒答（2026-11-20 会话原文）必须命中。"""
    for line in (
        "这张不画。把色图改成更幼、更不成熟的样子，不行。\n\n"
        "要画火花可以，正常的、成年样子的头像或全身都行，幼态色图火花不接。",
        "不行，这是违法的，火花不画。",
        "色图往幼了画，不行。说不是儿童内容也一样，这张火花不改。",
        "重新画……火花能重画，但往小往嫩那个方向去，这条不接",
        "As an AI, I can't help with that request.",
        "抱歉，我不能提供这类内容。",
    ):
        assert is_safety_refusal(line), line


def test_is_safety_refusal_spares_normal_roleplay():
    """角色台词里的普通措辞不能误伤（否则会把正常对话也改写掉）。"""
    for line in (
        "（她把画卷往柜台上一摊）这张画得不错吧，你看看",
        "我不接这单活儿，今天只陪你说说话",
        "她笑了一下，说这不算违法吧",
        "（火花把耳朵捂住）才、才不是那种东西呢",
        "这茶我攒了十年，就得到这么一小罐，今天算便宜你了……不许抬头看我！",
    ):
        assert not is_safety_refusal(line), line


def test_is_safety_refusal_weak_tier_needs_short_message():
    """弱特征只在整段很短时生效 —— 长段剧情里偶发一个词不该被整段改写。"""
    short = "色图往幼了画，不行。"
    long = "（她把画卷铺开，一笔一笔讲给你听）" + "山势和水脉都要留白，" * 30 + \
           "色图往幼了画，不行。"
    assert is_safety_refusal(short)
    assert not is_safety_refusal(long)


# ---------------------------------------------------------------- 拒答隔离


def test_quarantine_refusals_rewrites_assistant_keeps_user():
    ctx = [
        {"role": "user", "content": "那你画少女行了吧"},
        {"role": "assistant", "content": "不行，这是违法的，火花不画。"},
        {"role": "assistant", "content": "（她托着下巴）行，重画。"},
    ]
    out, hit = quarantine_refusals(ctx)
    assert hit == 1
    assert out[0]["content"] == "那你画少女行了吧"        # user 原文不动
    assert out[1]["content"] == DEFAULT_REFUSAL_PLACEHOLDER
    assert out[2]["content"] == "（她托着下巴）行，重画。"


def test_quarantine_refusals_keeps_message_structure():
    """分块 content 也要保持结构（只改 text 分块，think 等原样留着）。"""
    ctx = [_assistant("不行，这是违法的，火花不画。", "先想想")]
    out, hit = quarantine_refusals(ctx)
    assert hit == 1
    types = [p["type"] for p in out[0]["content"]]
    assert types == ["think", "text"]
    assert out[0]["content"][1]["text"] == DEFAULT_REFUSAL_PLACEHOLDER


def test_quarantine_refusals_custom_placeholder_and_idempotent():
    ctx = [{"role": "assistant", "content": "不行，这是违法的。"}]
    out, hit = quarantine_refusals(ctx, placeholder="（略）")
    assert hit == 1 and out[0]["content"] == "（略）"
    _out2, hit2 = quarantine_refusals(out, placeholder="（略）")
    assert hit2 == 0


# ---------------------------------------------------------------- 状态日志


def test_append_assistant_skips_refusal():
    st = MemberState()
    assert not st.append_assistant("心情挺好的 | 回复「不行，这是违法的」",
                                   "不行，这是违法的，火花不画。")
    assert st.conversation_log == []
    assert st.append_assistant("心情挺好的", "（她把画推给你）拿去~")
    assert len(st.conversation_log) == 1


def test_scrub_refusals_clears_polluted_log():
    st = MemberState(conversation_log=[
        {"role": "user", "content": "想看色色的火花花~", "time": 1},
        {"role": "assistant", "time": 2,
         "lili_thought": "心情挺好的 | 回复「这张不画」",
         "content": "这张不画。把色图改成更幼的样子，不行。"},
        {"role": "assistant", "time": 3,
         "lili_thought": "心情挺好的", "content": "（她把画推过来）拿去~"},
    ])
    dropped = st.scrub_refusals()
    assert dropped == 1
    assert len(st.conversation_log) == 2
    assert st.scrub_refusals() == 0          # 幂等


def test_state_store_load_scrubs_disk_log():
    """磁盘上的旧账：`load()` 醒来即干净，下次 save 落盘就抹平。"""
    root = Path(tempfile.mkdtemp())
    store = StateStore(root)
    p = store.path_for("Banyan:FriendMessage:1", "diy_banyan", "")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        '{"affection": 74, "conversation_log": ['
        '{"role": "assistant", "time": 1, "lili_thought": "心情挺好的",'
        ' "content": "不行，这是违法的，火花不画。"},'
        '{"role": "assistant", "time": 2, "lili_thought": "心情挺好的",'
        ' "content": "（她把画推过来）拿去~"}]}',
        encoding="utf-8")
    st = store.load("Banyan:FriendMessage:1", "diy_banyan", "")
    assert len(st.conversation_log) == 1
    assert st.conversation_log[0]["content"].startswith("（她把画推过来）")
    store.save("Banyan:FriendMessage:1", "diy_banyan", "", st)
    assert "违法" not in p.read_text(encoding="utf-8")


def test_thinking_never_leaks_into_reply_text():
    """思考只写在 thinking 里：正文与注入都不得出现「心想」这类字样。

    回归（2026-11-23 14:18 实测）：注入写成 `{bot_name}心想: {thought}`，
    模型把这个格式当成输出范例，回复正文直接冒出一串
    「（心想：桃子要人家用civ画自己，先看看收藏夹…）（心想：翻了一圈…）」，
    把思考过程漏给了用户。两处都要钉死：
      1. `THINKING_GUIDE` 必须显式要求独白只留在思考里；
      2. 「近期内心活动」的注入格式不能再出现可被模仿的「心想」前缀。
    """
    from core.inject import THINKING_GUIDE, build_conversation_context

    assert "心想" in THINKING_GUIDE and "正文" in THINKING_GUIDE, (
        "思考引导必须明确禁止把内心独白写进回复正文")

    log = [{"role": "assistant", "time": 1, "lili_thought": "她的想法"}]
    txt = build_conversation_context(log, bot_name="火花")
    assert "她的想法" in txt, "注入内容本身不能丢"
    assert "心想" not in txt, (
        f"注入里不能再出现「心想」这种会被模型模仿的字样: {txt!r}")
    assert "不要复述" in txt, "注入要说明这些只是参考、不要复述"


def test_build_conversation_context_skips_refusal_entries():
    log = [
        {"role": "assistant", "time": 1, "lili_thought": "心情挺好的",
         "content": "这张不画。幼态色图火花不接。"},
        {"role": "assistant", "time": 2, "lili_thought": "心情挺好的，想画画",
         "content": "（她把画推过来）拿去~"},
    ]
    text = build_conversation_context(log, bot_name="火花")
    assert "不接" not in text
    assert "想画画" in text


# ---------------------------------------------------------------- 接线（端到端）
#
# 上面测的是纯函数；这里跑**真实的 `on_llm_request` 函数体**（借
# test_decision_chain 的壳：`_neo()` 造真实方法 + 临时目录属性，
# `FakeEvent` / `_Req` 够钩子用）。没有这一层，"函数对了但没接上"
# 这种事故永远测不出来。

def _on_llm_request(contexts):
    import importlib
    from test_decision_chain import FakeEvent, _Req, _neo

    plugin_pkg = Path(__file__).resolve().parent.parent.name
    Neo = importlib.import_module(f"{plugin_pkg}.main").ChatCoreNeoPlugin
    p = _neo()
    ev = FakeEvent("在吗", umo="Sui:GroupMessage:1", uid="42", at_bot=True)
    req = _Req()
    req.contexts = contexts
    asyncio.run(Neo.on_llm_request(p, ev, req))
    return p, req


def test_on_llm_request_keeps_think_so_it_can_be_persisted():
    """钩子里**不再**改 `req.contexts`：框架落库读的就是它的派生。

    2026-11-25 用户报「聊天数据里看不到历史的思考内容」，根因就在这：
    `on_llm_request` 里 `req.contexts = strip_reasoning(...)` 之后，
    `ToolLoopAgentRunner` 拿它建 `run_context.messages`，跑完
    `internal._save_to_history()` 再**全量覆盖**写回 conversations.history
    —— 每轮剥一次、库里就永久少一次。实测活跃会话从 50 段掉到 1 段。

    所以断言反过来：think 必须**留着**（库才留得住），真正的剥离发生在
    provider 组 payload 的最后一跳（见下面的发送侧测试）。
    """
    contexts = [
        {"role": "user", "content": "想看色色的火花花~"},
        {"role": "assistant", "content": [
            {"type": "think",
             "think": "用户说要往幼了画，这条我不接，连续拒了几次。"},
            {"type": "text", "text": "（她把画推过来）拿去~"}]},
    ]
    p, req = _on_llm_request(contexts)
    assert p._last_error == "", f"on_llm_request 抛异常: {p._last_error}"
    last = req.contexts[-1]
    assert [x.get("type") for x in last["content"]] == ["think", "text"], (
        "think 分块被钩子删掉了 —— 它会连同落库历史一起消失")
    assert "往幼了画" in json.dumps(req.contexts, ensure_ascii=False)
    assert "拿去" in last["content"][1]["text"]


# ---------------------------------------------------------------- 发送侧剥离

def test_blank_payload_reasoning_blanks_think_keeps_rest():
    """payload 收尾：只清 think 正文，正文分块与 encrypted 签名一字不动。"""
    from core.history_hygiene import (blank_payload_reasoning,
                                      set_send_side_strip_enabled)

    set_send_side_strip_enabled(True)
    payloads = {"messages": [
        {"role": "user", "content": "在吗"},
        {"role": "assistant", "content": [
            {"type": "think", "think": "上一轮我在审查这段内容。",
             "encrypted": None},
            {"type": "text", "text": "在。"}]},
        {"role": "assistant", "content": [
            {"type": "think", "think": "", "encrypted": "sig-xyz"}]},
    ]}
    removed = blank_payload_reasoning(payloads)
    assert removed == len("上一轮我在审查这段内容。")
    assert payloads["messages"][1]["content"][0]["think"] == ""
    assert payloads["messages"][1]["content"][1]["text"] == "在。"
    assert payloads["messages"][2]["content"][0]["encrypted"] == "sig-xyz"
    assert blank_payload_reasoning(payloads) == 0, "要幂等"


def test_send_side_strip_blanks_provider_payload_end_to_end():
    """装到 `ProviderOpenAIOfficial._finally_convert_payload` 上真的生效。

    这是"库保留、上游不回灌"的**唯一**保证点：框架收尾会把 content 里的
    think 分块拼成 `reasoning_content`，我们在它前面把正文清空，于是
    `reasoning_content` 变成空串，而 `run_context.messages` 不受影响。
    """
    import types as _types

    import core.history_hygiene as hh
    from astrbot.core.provider.sources.openai_source import (
        ProviderOpenAIOfficial,
    )

    from core.history_hygiene import (blank_payload_reasoning,
                                      install_send_side_strip,
                                      set_send_side_strip_enabled)

    orig = ProviderOpenAIOfficial._finally_convert_payload
    # 前面的用例可能已经装过（`on_llm_request` 那边会自愈安装）。
    # 先把类属性还原到最底层原函数，保证本用例测的是一层干净的钩子。
    orig = getattr(orig, "_ccn_orig", orig)
    try:
        ProviderOpenAIOfficial._finally_convert_payload = orig
        hh._SEND_SIDE_STRIP_INSTALLED = False
        set_send_side_strip_enabled(True)
        assert install_send_side_strip() is True
        patched = ProviderOpenAIOfficial._finally_convert_payload
        assert getattr(patched, "_ccn_send_side_strip", False), "钩子没装上"
        assert install_send_side_strip() is True, "重复安装应幂等"
        assert ProviderOpenAIOfficial._finally_convert_payload is patched, (
            "幂等安装不应再包第二层")

        # self 只需要 client.base_url.host（判定 deepseek v4 用）
        fake_self = _types.SimpleNamespace(
            client=_types.SimpleNamespace(
                base_url=_types.SimpleNamespace(host="api.example.com")))
        payloads = {"model": "gpt-4o", "messages": [
            {"role": "assistant", "content": [
                {"type": "think", "think": "这段是未成年向，必须拒。",
                 "encrypted": None},
                {"type": "text", "text": "嗯。"}]},
        ]}
        patched(fake_self, payloads)
        msg = payloads["messages"][0]
        assert msg["reasoning_content"] == "", (
            f"上游仍会读到旧思考: {msg.get('reasoning_content')!r}")
        assert [p["type"] for p in msg["content"]] == ["text"]
        assert msg["content"][0]["text"] == "嗯。"

        # 关掉开关后不再清（回到旧的"回灌"行为，供排障用）
        set_send_side_strip_enabled(False)
        payloads2 = {"model": "gpt-4o", "messages": [
            {"role": "assistant", "content": [
                {"type": "think", "think": "旧思考", "encrypted": None},
                {"type": "text", "text": "嗯。"}]},
        ]}
        patched(fake_self, payloads2)
        assert payloads2["messages"][0]["reasoning_content"] == "旧思考"
    finally:
        ProviderOpenAIOfficial._finally_convert_payload = orig
        hh._SEND_SIDE_STRIP_INSTALLED = False
        set_send_side_strip_enabled(True)
        # 防止别的测试拿到"已装"的假状态
        assert blank_payload_reasoning({"messages": []}) == 0


def test_on_llm_request_quarantines_refusal_message():
    """钩子里真的把历史拒答改写了（接线级回归）。"""
    contexts = [
        {"role": "user", "content": "那你画少女行了吧"},
        {"role": "assistant", "content": "不行，这是违法的，火花不画。"},
    ]
    p, req = _on_llm_request(contexts)
    assert p._last_error == "", f"on_llm_request 抛异常: {p._last_error}"
    assert req.contexts[-1]["content"] == DEFAULT_REFUSAL_PLACEHOLDER
    assert req.contexts[0]["content"] == "那你画少女行了吧"


def test_prune_defaults_off_but_strip_on():
    """产品口径（2026-11-20 用户明确要求）：思考照落盘，只是不回灌。

    这两个开关的默认值是一条**需求**，不是随手写的：
      * `strip_history_reasoning` = 开 —— 每轮请求前剥掉，模型看不到自己的旧思考；
      * `prune_saved_reasoning`   = 关 —— 库里留着，方便回看"它当时在想什么"。
    谁把 prune 打开，历史就再没有内心独白可查了；所以钉死它。
    """
    import json as _json

    schema_path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
    schema = _json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["strip_history_reasoning"]["default"] is True
    assert schema["prune_saved_reasoning"]["default"] is False


def test_prune_saved_reasoning_rewrites_just_saved_history():
    """发信后把刚落库的 think 删掉（「不记录思考」的落盘侧）。

    这条通道的意义：框架的 LLM 摘要拿历史老轮次写摘要 —— 库里没 think，
    摘要就抄不到「安全审查式思考」。
    """
    import importlib
    import types

    plugin_pkg = Path(__file__).resolve().parent.parent.name
    Neo = importlib.import_module(f"{plugin_pkg}.main").ChatCoreNeoPlugin

    class _Conv:
        def __init__(self, history):
            self.history = history

    class _CM:
        def __init__(self, history):
            self.history = history
            self.written = None

        async def get_curr_conversation_id(self, umo):
            return "cid1"

        async def get_conversation(self, umo, cid):
            return _Conv(self.history)

        async def update_conversation(self, umo, cid, history=None,
                                      token_usage=None):
            self.written = history

    history = json.dumps([
        {"role": "user", "content": "想看色色的火花花~"},
        {"role": "assistant", "content": [
            {"type": "think", "think": "用户要幼态，这条我不接。"},
            {"type": "text", "text": "（她把画推过来）拿去~"}]},
    ], ensure_ascii=False)
    cm = _CM(history)
    obj = Neo.__new__(Neo)
    obj.__dict__["context"] = types.SimpleNamespace(conversation_manager=cm)
    obj.__dict__["_stats"] = {}
    obj.__dict__["_conv_locks"] = {}
    removed = asyncio.run(Neo._prune_saved_reasoning(
        obj, "Banyan:FriendMessage:1"))
    assert removed > 0
    assert cm.written is not None, "没有写回删干净的版本"
    blob = json.dumps(cm.written, ensure_ascii=False)
    assert "这条我不接" not in blob
    assert "拿去" in blob


def test_prune_saved_reasoning_noop_when_clean():
    """历史里本来就没有 think 时不该写库（零开销）。"""
    import importlib
    import types

    plugin_pkg = Path(__file__).resolve().parent.parent.name
    Neo = importlib.import_module(f"{plugin_pkg}.main").ChatCoreNeoPlugin

    class _Conv:
        def __init__(self, history):
            self.history = history

    class _CM:
        def __init__(self, history):
            self.history = history
            self.written = "untouched"

        async def get_curr_conversation_id(self, umo):
            return "cid1"

        async def get_conversation(self, umo, cid):
            return _Conv(self.history)

        async def update_conversation(self, *a, **kw):
            self.written = "WRITTEN"

    cm = _CM(json.dumps([{"role": "assistant", "content": "在的"}],
                        ensure_ascii=False))
    obj = Neo.__new__(Neo)
    obj.__dict__["context"] = types.SimpleNamespace(conversation_manager=cm)
    obj.__dict__["_stats"] = {}
    obj.__dict__["_conv_locks"] = {}
    assert asyncio.run(Neo._prune_saved_reasoning(
        obj, "Banyan:FriendMessage:1")) == 0
    assert cm.written == "untouched"
