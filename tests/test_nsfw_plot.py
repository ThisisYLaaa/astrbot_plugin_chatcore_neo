# -*- coding: utf-8 -*-
"""NSFW 剧情 flag（发情向剧本）的行为契约。

三件事必须成立，缺一件这个功能就是坏的：

1. **大纲真的进了动态段**（`extra_user_content_parts` + `mark_as_temp()`）——
   走 contexts 会落库、被滚动窗口挤掉；走 `req.prompt` 会被烘焙进 user 消息；
2. **放 flag 之后必须消失**——不然普通聊天也会一直被剧情拽着走；
3. **`nsfw_plot_start` 在拿不到子代理时不能炸**，只能回一条可读失败，
   让角色按自己的节奏直接开始。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.nsfw_plot import (OUTLINE_MAX, PlotStore, build_block,  # noqa: E402
                            parse_outline)


# ---------------------------------------------------------------- 纯函数
def test_parse_outline_strips_fence_and_caps_length():
    raw = "```text\n① 暗示：借着递东西多停一秒\n② 按捺不住：坐到他腿上\n```"
    got = parse_outline(raw)
    assert got.startswith("①"), got
    assert "```" not in got

    long_raw = "①" + "字" * (OUTLINE_MAX * 2)
    assert len(parse_outline(long_raw)) == OUTLINE_MAX


def test_parse_outline_empty():
    assert parse_outline("") == ""
    assert parse_outline("   \n\n ") == ""


def test_build_block_has_premise_outline_rules():
    rec = {"premise": "半夜到录像店找他", "outline": "① 暗示\n② 按捺不住", "turns": 3}
    blk = build_block(rec)
    assert "半夜到录像店找他" in blk
    assert "② 按捺不住" in blk
    assert "第 3 轮" in blk
    # 两条纪律必须写进去：不许复述大纲、他的"将要"不许写成已经
    assert "不要复述" in blk
    assert "将要" in blk
    # 放 flag 的判据也要在（否则模型会一直挂着）
    assert "nsfw_plot_end" in blk
    assert "明确" in blk


def test_build_block_returns_empty_without_outline():
    assert build_block({}) == ""
    assert build_block({"premise": "x"}) == ""


# ---------------------------------------------------------------- 存储
def test_plot_store_roundtrip_and_persist():
    root = Path(tempfile.mkdtemp())
    path = root / "_nsfw_plot.json"
    st = PlotStore(path)
    umo = "Sui:FriendMessage:1"
    assert st.get(umo) is None and not st.active(umo)

    st.start(umo, premise="雨夜", outline="① 暗示", persona="arke", model="m")
    assert st.active(umo)
    assert st.get(umo)["premise"] == "雨夜"
    assert st.bump(umo) == 1 and st.bump(umo) == 2
    assert st.get(umo)["turns"] == 2

    # 落盘 → 新实例能读回（跨重载/重启）
    st2 = PlotStore(path)
    assert st2.active(umo)
    assert st2.get(umo)["outline"] == "① 暗示"

    rec = st2.stop(umo)
    assert rec and rec["premise"] == "雨夜"
    assert st2.get(umo) is None
    assert not PlotStore(path).active(umo)


def test_plot_store_ignores_empty_outline():
    """空大纲不算 flag —— 否则会有一堆"立了但什么都不注入"的僵尸条目。"""
    st = PlotStore(Path(tempfile.mkdtemp()) / "_nsfw_plot.json")
    st.start("u", premise="", outline="")
    assert st.get("u") is None


# ---------------------------------------------------------------- 接线
def _neo_with_store():
    from test_decision_chain import _neo
    p = _neo()
    p.__dict__["_nsfw_plot"] = PlotStore(
        Path(tempfile.mkdtemp()) / "_nsfw_plot.json")
    return p


def test_on_llm_request_injects_outline_as_temp_part():
    """flag 在线时，大纲必须作为 **temp 分块**进动态段（不落库）。"""
    from test_decision_chain import FakeEvent, _Req

    plugin_pkg = Path(__file__).resolve().parent.parent.name
    Neo = importlib.import_module(f"{plugin_pkg}.main").ChatCoreNeoPlugin
    p = _neo_with_store()
    umo = "Sui:GroupMessage:1"
    p._nsfw_plot.start(umo, premise="半夜到录像店找他",
                       outline="① 暗示：多停一秒\n② 按捺不住：坐到他腿上")

    ev = FakeEvent("在吗", umo=umo, uid="42", at_bot=True)
    req = _Req()
    req.contexts = []
    asyncio.run(Neo.on_llm_request(p, ev, req))

    parts = req.extra_user_content_parts or []
    holder = [x for x in parts
              if "半夜到录像店找他" in (getattr(x, "text", "") or "")]
    assert holder, "大纲没有进动态段"
    # `mark_as_temp()` 设的是 PrivateAttr `_no_save`（框架靠它决定不落库）
    assert getattr(holder[0], "_no_save", False), \
        "大纲没 mark_as_temp()，会落库并累积"
    assert "② 按捺不住" in holder[0].text
    # 轮数要往前走
    assert p._nsfw_plot.get(umo)["turns"] == 1


def test_on_llm_request_without_plot_injects_nothing():
    from test_decision_chain import FakeEvent, _Req

    plugin_pkg = Path(__file__).resolve().parent.parent.name
    Neo = importlib.import_module(f"{plugin_pkg}.main").ChatCoreNeoPlugin
    p = _neo_with_store()
    ev = FakeEvent("在吗", umo="Sui:GroupMessage:1", uid="42", at_bot=True)
    req = _Req()
    req.contexts = []
    asyncio.run(Neo.on_llm_request(p, ev, req))
    blob = "".join(getattr(x, "text", "") or ""
                   for x in (req.extra_user_content_parts or []))
    assert "NSFW 剧情·进行中" not in blob


def test_plot_end_clears_injection():
    """放下 flag 之后，下一轮不再注入（否则普通聊天被剧情绑架）。"""
    from test_decision_chain import FakeEvent, _Req

    plugin_pkg = Path(__file__).resolve().parent.parent.name
    Neo = importlib.import_module(f"{plugin_pkg}.main").ChatCoreNeoPlugin
    p = _neo_with_store()
    umo = "Sui:GroupMessage:1"
    p._nsfw_plot.start(umo, premise="前排", outline="① 暗示")
    asyncio.run(Neo.nsfw_plot_end_tool(p, FakeEvent("停", umo=umo, uid="42")))
    assert not p._nsfw_plot.active(umo)

    ev = FakeEvent("在吗", umo=umo, uid="42", at_bot=True)
    req = _Req()
    req.contexts = []
    asyncio.run(Neo.on_llm_request(p, ev, req))
    blob = "".join(getattr(x, "text", "") or ""
                   for x in (req.extra_user_content_parts or []))
    assert "NSFW 剧情·进行中" not in blob


def test_plot_start_without_provider_fails_softly():
    """拿不到子代理时：回一条可读失败，不能抛异常、不能立空 flag。"""
    from test_decision_chain import FakeEvent

    plugin_pkg = Path(__file__).resolve().parent.parent.name
    Neo = importlib.import_module(f"{plugin_pkg}.main").ChatCoreNeoPlugin
    p = _neo_with_store()
    p.__dict__["context"] = None          # 没有 context → resolve 不出来
    ev = FakeEvent("来吧", umo="Sui:FriendMessage:1", uid="42")

    async def _run():
        return await Neo.nsfw_plot_start_tool(p, ev, premise="雨夜")

    out = asyncio.run(_run())
    payload = json.loads(out)
    assert payload["success"] is False
    assert payload["error"] in ("outline_failed", "internal")
    assert not p._nsfw_plot.active(ev.unified_msg_origin)


def test_plot_tool_names_are_registered():
    """工具名必须与 `main.py` 真实注册的一致（否则 strip 名单白写）。"""
    import re
    main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(
        encoding="utf-8")
    registered = set(re.findall(r"@filter\.llm_tool\(\s*name=[\"\']([^\"\']+)",
                                main_src))
    for name in ("nsfw_plot_start", "nsfw_plot_end"):
        assert name in registered, f"{name} 没注册"
    from core.history_hygiene import DEFAULT_TOOL_NAMES
    for name in ("nsfw_plot_start", "nsfw_plot_end"):
        assert name in DEFAULT_TOOL_NAMES, f"{name} 不在工具结果剥离名单里"
