# -*- coding: utf-8 -*-
"""切人格时的对话上下文隔离测试（per_persona / always_new / keep + 多路径 + 锁）。"""
from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(PLUGIN.parent))
_APP = Path(r"I:\Program Files\AstrBot\backend\app")
if _APP.is_dir():
    sys.path.insert(0, str(_APP))

plugin_main = importlib.import_module(f"{PLUGIN.name}.main")
Neo = plugin_main.ChatCoreNeoPlugin

from test_admin_api import _plugin  # noqa: E402
from test_admin_params import _collect, _invoke  # noqa: E402

from core import webadmin  # noqa: E402
from core.group_journal import GroupJournal  # noqa: E402


class _FakeConv:
    def __init__(self, cid: str, user_id: str, history: list | None = None):
        self.cid = cid
        self.user_id = user_id
        self.history = "[]" if history is None else str(history)
        self.persona_id = None


class _FakeConvMgr:
    """模拟 AstrBot 的 ConversationManager（支持多对话新建与切换）。"""

    def __init__(self, initial: dict[str, str] | None = None):
        self._curr: dict[str, str] = dict(initial or {})
        self._convs: dict[str, _FakeConv] = {}
        self._seq = 0
        self.calls: list[tuple] = []
        for umo, cid in self._curr.items():
            self._convs[cid] = _FakeConv(cid, umo)

    async def get_curr_conversation_id(self, umo: str) -> str | None:
        return self._curr.get(umo)

    async def get_conversation(self, umo: str, cid: str,
                               create_if_not_exists: bool = False):
        return self._convs.get(cid)

    async def new_conversation(self, umo: str, platform_id: str | None = None,
                               content=None, title=None, persona_id=None) -> str:
        self._seq += 1
        cid = f"cid-{self._seq}"
        self._convs[cid] = _FakeConv(cid, umo)
        self._curr[umo] = cid
        self.calls.append(("new", umo, cid, persona_id))
        return cid

    async def switch_conversation(self, umo: str, cid: str) -> None:
        assert cid in self._convs, f"目标对话不存在: {cid}"
        self._curr[umo] = cid
        self.calls.append(("switch", umo, cid))

    def drop(self, cid: str) -> None:
        self._convs.pop(cid, None)


def _bind_sync(mode: str = "per_persona", initial_cid: str = "cid-init"):
    p = _plugin()
    umo = "Sui:GroupMessage:1"
    cm = _FakeConvMgr({umo: initial_cid} if initial_cid else {})

    class _Ctx:
        conversation_manager = cm

    p.context = _Ctx()
    p.config["persona_switch_context_mode"] = mode
    p._inst_cfgs["Sui"]["persona_switch_context_mode"] = mode
    for name in ("_conv_mgr", "_conv_lock", "_switch_context_mode",
                 "_conv_exists", "_sync_session_persona_context_bg",
                 "_sync_session_persona_context",
                 "sync_instance_persona_contexts",
                 "on_waiting_llm_persona_sync",
                 "_persona_for", "_persona_ok", "_persona_denied",
                 "_apply_persona_switch", "apply_group_to_session",
                 "_maybe_set_group_card", "_set_group_card",
                 "_reenter_after_persona_switch", "_poke_sender",
                 "persona_switch_tool", "persona_command"):
        setattr(p, name, getattr(Neo, name).__get__(p))
    p._sender_id = getattr(Neo, "_sender_id")
    p._spawned = []

    def _spawn(coro):
        p._spawned.append(coro)
        coro.close()

    p._spawn = _spawn
    return p, cm, umo


class _Ev:
    def __init__(self, umo: str, text: str = "你好", uid: str = "179778575"):
        self.unified_msg_origin = umo
        self.message_str = text
        self._uid = uid
        self._extras: dict = {}
        self._results: list = []

    def is_private_chat(self):
        return "FriendMessage" in self.unified_msg_origin

    def get_sender_id(self):
        return self._uid

    def get_sender_name(self):
        return "测试用户"

    def get_group_id(self):
        return self.unified_msg_origin.rsplit(":", 1)[-1]

    def get_self_id(self):
        return "3473628708"

    def set_extra(self, k, v):
        self._extras[k] = v

    def get_extra(self, k, default=None):
        return self._extras.get(k, default)

    def plain_result(self, text: str):
        return text


def test_per_persona_isolates_and_restores_conversations():
    """per_persona：首次纳入静默绑定，切 B 开新对话，切回 A 恢复旧对话。"""
    p, cm, umo = _bind_sync("per_persona", initial_cid="cid-init")
    p1, p2 = p.personas.all()[0], p.personas.all()[1]
    p._session_persona.set(umo, p1.id)
    p._live[umo] = [{"u": "1", "n": "甲", "t": "旧对话", "ts": 1}]

    # ① 首次纳入追踪（老会话升级）：绑定 curr_cid，不动现有对话
    r0 = asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))
    assert r0["action"] == "init_bind" and cm._curr[umo] == "cid-init"
    assert not cm.calls

    # ② 切到 p2：为 p2 新建独立对话（persona_id 必须为 None，避免撞框架内置人格）
    ev = _Ev(umo)
    p._session_persona.set(umo, p2.id)
    r1 = asyncio.run(p._sync_session_persona_context(umo, new_pid=p2.id, event=ev))
    assert r1["changed"] is True and r1["action"] == "new"
    cid_p2 = cm._curr[umo]
    assert cid_p2 != "cid-init"
    assert ("new", umo, cid_p2, None) in cm.calls
    assert umo not in p._live, "切人格应清掉群聊近期流水"
    assert ev.get_extra("_clean_group_context_session") is True
    assert ev.get_extra("_ccn_persona_switch_clean") is True

    # ③ 切回 p1：恢复 cid-init（而不是再新建）
    p._session_persona.set(umo, p1.id)
    r2 = asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))
    assert r2["changed"] is True and r2["action"] == "switch"
    assert cm._curr[umo] == "cid-init"
    assert ("switch", umo, "cid-init") in cm.calls

    # ④ 再切回 p2：恢复 cid_p2
    p._session_persona.set(umo, p2.id)
    r3 = asyncio.run(p._sync_session_persona_context(umo, new_pid=p2.id))
    assert r3["action"] == "switch" and cm._curr[umo] == cid_p2

    # ⑤ 若某个旧 cid 已被用户在 AstrBot 删掉 → 自动新建兜底而不是崩
    cm.drop("cid-init")
    p._session_persona.set(umo, p1.id)
    r4 = asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))
    assert r4["action"] == "new" and cm._curr[umo] != "cid-init"


def test_always_new_never_reuses_old_conversation():
    p, cm, umo = _bind_sync("always_new", initial_cid="cid-init")
    p1, p2 = p.personas.all()[0], p.personas.all()[1]
    p._session_persona.set(umo, p1.id)
    asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))

    p._session_persona.set(umo, p2.id)
    asyncio.run(p._sync_session_persona_context(umo, new_pid=p2.id))
    c2 = cm._curr[umo]

    p._session_persona.set(umo, p1.id)
    r = asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))
    assert r["action"] == "new"
    assert cm._curr[umo] not in ("cid-init", c2)


def test_keep_mode_shares_conversation():
    p, cm, umo = _bind_sync("keep", initial_cid="cid-init")
    p1, p2 = p.personas.all()[0], p.personas.all()[1]
    p._session_persona.set(umo, p1.id)
    asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))

    p._session_persona.set(umo, p2.id)
    r = asyncio.run(p._sync_session_persona_context(umo, new_pid=p2.id))
    assert r["changed"] is True and r["action"] == "keep"
    assert cm._curr[umo] == "cid-init"


def test_persona_command_and_reset_switch_context():
    """/persona <名称> 与 /persona reset 都会立刻切对话上下文。"""
    p, cm, umo = _bind_sync("per_persona", initial_cid="cid-init")
    p1, p2 = p.personas.all()[0], p.personas.all()[1]
    p._inst_cfgs["Sui"]["persona_current"] = p1.id
    p._session_persona.set(umo, p1.id)
    asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))

    async def _run_cmd(text: str):
        ev = _Ev(umo, text=text)
        out = []
        async for res in p.persona_command(ev):
            out.append(res)
        return out

    out1 = asyncio.run(_run_cmd(f"/persona {p2.id}"))
    assert any(p2.display_name in s for s in out1), out1
    assert cm._curr[umo] != "cid-init"

    out2 = asyncio.run(_run_cmd("/persona reset"))
    assert any("恢复默认人格" in s for s in out2), out2
    assert cm._curr[umo] == "cid-init"


def test_persona_switch_tool_reenter_carries_user_prompt_and_switches_cid():
    p, cm, umo = _bind_sync("per_persona", initial_cid="cid-init")
    p1, p2 = p.personas.all()[0], p.personas.all()[1]
    p._session_persona.set(umo, p1.id)
    asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))

    captured = {}

    async def _cap_reenter(event, umo_, doc, old_name="", user_prompt=""):
        captured["umo"] = umo_
        captured["pid"] = doc.id
        captured["user_prompt"] = user_prompt

    p._reenter_after_persona_switch = _cap_reenter
    p._spawn = lambda coro: asyncio.get_running_loop().create_task(coro)
    ev = _Ev(umo, text=f"换成{p2.display_name}，然后跟我打个招呼")
    import json

    async def _call():
        out = json.loads(await p.persona_switch_tool(ev, persona=p2.id))
        await asyncio.sleep(0)
        return out

    out = asyncio.run(_call())
    assert out["success"] is True
    assert cm._curr[umo] != "cid-init", "工具切换人格必须在重入前切走对话"
    assert captured["pid"] == p2.id
    assert "打个招呼" in captured["user_prompt"]


def test_on_waiting_llm_persona_sync_catches_implicit_changes():
    """哪怕绕过显式入口改了人格，on_waiting_llm_persona_sync 也能在拉历史前兜底切走。"""
    p, cm, umo = _bind_sync("per_persona", initial_cid="cid-init")
    p1, p2 = p.personas.all()[0], p.personas.all()[1]
    p._session_persona.set(umo, p1.id)
    asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))

    # 模拟绕过所有入口直接改写映射
    p._session_persona.set(umo, p2.id)
    ev = _Ev(umo)
    asyncio.run(p.on_waiting_llm_persona_sync(ev))
    assert cm._curr[umo] != "cid-init"


def test_session_persona_webapi_and_group_lock():
    """WebUI「会话设置」单会话人格切换，以及入组锁门禁。"""
    p, cm, umo = _bind_sync("per_persona", initial_cid="cid-init")
    p1, p2 = p.personas.all()[0], p.personas.all()[1]
    umo2 = "Sui:GroupMessage:2"
    p.state.save(umo, p1.id, "1", p.state.load(umo, p1.id, "1"))
    p.state.save(umo2, p1.id, "1", p.state.load(umo2, p1.id, "1"))
    p._inst_cfgs["Sui"]["persona_current"] = p1.id

    # 先为 umo 绑定初始人格（真实会话会在首次请求或之前就已经绑定）
    p._session_persona.set(umo, p1.id)
    asyncio.run(p._sync_session_persona_context(umo, new_pid=p1.id))

    # 把 umo2 放进记忆组 G1
    p.groups.create("G1", persona=p1.id, instance="Sui")
    p.groups.assign(umo2, "G1")

    d = webadmin.build_session_params(p)
    by_u = {r["umo"]: r for r in d["rows"]}
    assert by_u[umo]["persona"]["locked"] is False
    assert by_u[umo2]["persona"]["locked"] is True
    assert by_u[umo2]["persona"]["group"] == "G1"

    # 独立会话 via 真实 HTTP 路由修改 → 切换成功并隔离对话
    seen = {}

    class _RegCtx:
        conversation_manager = cm

        def register_web_api(self, route, handler, methods, desc):
            seen[route] = handler

    p.context = _RegCtx()
    webadmin.register(p)
    h = next(fn for route, fn in seen.items()
             if route.endswith("/session-params/persona"))
    res = _invoke(h, body={"umo": umo, "persona": p2.id})
    assert p._session_persona.get(umo) == p2.id
    assert cm._curr[umo] != "cid-init"
    assert res["rows"]

    # 入组会话被锁：直接调函数与 HTTP 路由都必须拒绝
    try:
        webadmin.set_session_persona(p, umo2, p2.id)
        raise AssertionError("已入组会话必须拒绝单会话人格修改")
    except ValueError as e:
        assert "记忆组" in str(e) and "锁定" in str(e)
    err_res = _invoke(h, body={"umo": umo2, "persona": p2.id})
    # _invoke 只在 ok=True 时拆 data，报错时会返回原封信封或空
    assert p._session_persona.get(umo2) != p2.id


def test_group_journal_isolates_by_persona():
    """GroupJournal：不同人格的跨会话近况互相不可见。"""
    j = GroupJournal(Path(tempfile.mkdtemp()) / "_recent.jsonl")
    j.add("G", "Banyan:GroupMessage:2", "777", "对A说的话", "A的回复", persona="p1")
    j.add("G", "Banyan:GroupMessage:2", "777", "对B说的话", "B的回复", persona="p2")
    j.add("G", "Banyan:GroupMessage:2", "777", "旧版无标记", "旧回复")

    hits_p1 = j.recent("G", "777", exclude_umo="Banyan:FriendMessage:1", persona="p1")
    assert [h["a"] for h in hits_p1] == ["A的回复"]

    hits_p2 = j.recent("G", "777", exclude_umo="Banyan:FriendMessage:1", persona="p2")
    assert [h["a"] for h in hits_p2] == ["B的回复"]

    # 未传 persona 时仍返回全部（兼容旧行为）
    hits_all = j.recent("G", "777", exclude_umo="Banyan:FriendMessage:1")
    assert len(hits_all) == 3
