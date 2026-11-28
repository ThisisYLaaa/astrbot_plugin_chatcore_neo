# -*- coding: utf-8 -*-
"""风格注入钩子（`main.py::_style_inject`）的行为测试。

为什么单独一个文件：`test_style_bank.py` 只测 `core/style_bank.py` 的纯函数；
这里要造**真插件 + 真事件**跑 `on_llm_request`，验的是"到底注不注入"。

判据（实现里就是这么判的）：装配好的 system prompt 里出现 NSFW 规范正文时
（`露骨内容规范` / `已启用露骨内容模式`），说明 `load_nsfw_body` 这一轮被注入了
—— 也就是本轮是 NSFW 会话。这条判据不在别处另造开关。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(PLUGIN / "tests"))
# main.py 内部用相对导入，必须按**包名**导入（AstrBot 也是这么加载的）
sys.path.insert(0, str(PLUGIN.parent))

from core import paths as ccn_paths  # noqa: E402
from test_decision_chain import FakeEvent, Neo, _neo, _Req  # noqa: E402

#: 风格卡的段头（数据文件里自带；`render` 见缺才补）
CARD_HEAD = "【写作口径 · 风格卡】"


def _need_bank():
    """数据文件由人维护；不存在时跳过而不是失败。"""
    if not ccn_paths.STYLE_BANK.exists():
        from run_tests import Skip
        raise Skip(f"风格库不存在：{ccn_paths.STYLE_BANK}")


#: 替身 `_Req` 没有 model 字段，而风格注入现在有「模型名闸」——
#: 默认关键词是 deepseek，空模型名会被拦掉。所以这里显式给一个 deepseek 模型名，
#: 让既有用例继续验「注入逻辑本身」；闸门本身另有专门用例（见文件尾）。
DEFAULT_MODEL = "deepseek-v4.1-flash"


def _run(p, ev, req, model=DEFAULT_MODEL):
    """跑一次 `on_llm_request`；`model=None` 时不写 model 字段（模拟"取不到模型名"）。"""
    if model is not None:
        try:
            req.model = model
        except Exception:
            pass
    asyncio.run(Neo.on_llm_request(p, ev, req))
    return req


def test_style_injected_for_nsfw_round():
    """NSFW 轮（私聊默认开）：风格卡必须被追加到 system prompt **末尾**。"""
    _need_bank()
    p = _neo()
    ev = FakeEvent("亲我一下", private=True)
    req = _Req()
    _run(p, ev, req)
    assert p._last_error == "", f"注入抛异常: {p._last_error}"
    assert CARD_HEAD in req.system_prompt, req.system_prompt[-300:]
    assert "以下为风格样例" in req.system_prompt, "样例段没跟上"
    # 「只追加」：风格块必须排在 NSFW 规范正文**之后**（也就是提示词末尾那一段），
    # 而不是插进原文中间。`on_llm_request` 本就会重写 system_prompt（装配），
    # 所以这里不能拿"整串相等"当断言。
    nsfw_at = req.system_prompt.find("露骨内容规范")
    assert nsfw_at >= 0, "这一轮没有 NSFW 规范正文（判据就失效了）"
    assert req.system_prompt.index(CARD_HEAD) > nsfw_at, "风格块没追加在末尾"
    assert int(p._stats.get("style_injected", 0) or 0) >= 1


def test_style_not_injected_for_sfw_round():
    """非 NSFW 轮（群里默认关）：一个字都不许追加。"""
    _need_bank()
    p = _neo()
    ev = FakeEvent("在吗", umo="Sui:GroupMessage:1", uid="42", at_bot=True)
    req = _Req()
    _run(p, ev, req)
    assert p._last_error == "", f"注入抛异常: {p._last_error}"
    assert "露骨内容规范" not in req.system_prompt, "群聊轮不该有 NSFW 规范"
    assert CARD_HEAD not in req.system_prompt
    assert not p._stats.get("style_injected")


def test_style_injected_respects_enabled_switch():
    """开关关掉：NSFW 轮也不注入。"""
    _need_bank()
    p = _neo()
    p.config["style_bank_enabled"] = False
    ev = FakeEvent("亲我一下", private=True)
    req = _Req()
    _run(p, ev, req)
    assert CARD_HEAD not in req.system_prompt
    assert not p._stats.get("style_injected")


def test_style_injection_skips_missing_file_silently():
    """风格库缺失：安静跳过（不注入、不抛、不写 errors）。"""
    p = _neo()
    p._style_bank_path = lambda: str(Path(__file__).parent / "_nope_style.json")
    ev = FakeEvent("亲我一下", private=True)
    req = _Req()
    _run(p, ev, req)
    assert CARD_HEAD not in req.system_prompt
    assert p._last_error == "", p._last_error
    assert int(p._stats.get("errors", 0) or 0) == 0


def test_style_block_goes_to_system_prompt_not_dynamic():
    """只进 system prompt 稳定段，绝不进动态段（动态段会落库）。"""
    _need_bank()
    p = _neo()
    ev = FakeEvent("亲我一下", private=True)
    req = _Req()
    _run(p, ev, req)
    assert CARD_HEAD in req.system_prompt
    assert CARD_HEAD not in req.dynamic(), "风格块漏进动态段了"


# ───────────────────────── 模型名闸（只给 deepseek 注入） ─────────────────────────

def test_style_model_gate_blocks_grok():
    """模型名是 grok 时不注入（默认关键词只有 deepseek）。"""
    _need_bank()
    p = _neo()
    ev = FakeEvent("亲你一下", private=True)
    req = _Req()
    _run(p, ev, req, model="grok-4.7")
    assert CARD_HEAD not in req.system_prompt
    assert not p._stats.get("style_injected")


def test_style_model_gate_allows_deepseek_variants():
    """大小写/前缀不影响：DeepSeek-V4.1-Flash 也要命中。"""
    _need_bank()
    p = _neo()
    ev = FakeEvent("亲你一下", private=True)
    req = _Req()
    _run(p, ev, req, model="DeepSeek-V4.1-Flash")
    assert CARD_HEAD in req.system_prompt


def test_style_model_gate_is_editable():
    """关键词列表可改：加 kimi 之后 kimi-k3 也能命中。"""
    _need_bank()
    p = _neo()
    p.config["style_bank_model_keywords"] = "deepseek, kimi"
    ev = FakeEvent("亲你一下", private=True)
    req = _Req()
    _run(p, ev, req, model="kimi-k3")
    assert CARD_HEAD in req.system_prompt


def test_style_model_gate_empty_list_means_no_limit():
    """关键词留空 = 不限制模型，grok 也注入。"""
    _need_bank()
    p = _neo()
    p.config["style_bank_model_keywords"] = ""
    ev = FakeEvent("亲你一下", private=True)
    req = _Req()
    _run(p, ev, req, model="grok-4.7")
    assert CARD_HEAD in req.system_prompt


def test_style_model_gate_blocks_unknown_model():
    """取不到模型名（空）时不注入 —— 宁可不注入，也不要误伤别的模型。"""
    _need_bank()
    p = _neo()
    ev = FakeEvent("亲你一下", private=True)
    req = _Req()
    _run(p, ev, req, model=None)
    assert CARD_HEAD not in req.system_prompt
