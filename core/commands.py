# -*- coding: utf-8 -*-
"""CCN 聊天指令分发与处理：`/role`、`/cast`、`/mem`、`/ccn`。

设计原则：
  * 按职能拆分，全英文短指令，避免与 AstrBot 内置 `/persona` 冲突；
  * 全部子命令（含只读查询与写操作）统一要求 Tier-1 特权用户（私聊或等级 1）；
  * `main.py` 仅保留薄 `@filter.command(...)` 壳子转发到这里，避免巨型文件继续膨胀。
"""
from __future__ import annotations

from typing import Any

from astrbot.api import logger

from . import webadmin
from . import world as world_mod
from .banter import match_peer_token, parse_manual_banter_args
from .persona import authoring as A
from .persona import doctor as doctor_mod

_TIER1_DENIED = "该指令仅特权用户（等级 1）可用。"


def _inst_of_umo(umo: str) -> str:
    return str(umo or "").split(":", 1)[0]


def _is_private_event(event: Any) -> bool:
    fn = getattr(event, "is_private_chat", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    return "FriendMessage" in umo or "PrivateMessage" in umo


def _require_tier1(plugin: Any, event: Any) -> str | None:
    """统一鉴权：私聊直接视作 intimate，群聊必须命中当前实例 Tier-1 特权用户。"""
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if _is_private_event(event):
        tier = "intimate"
    else:
        sender_fn = getattr(plugin, "_sender_id", None)
        uid = sender_fn(event) if callable(sender_fn) else ""
        tier = plugin.privilege.tier(uid, scope=umo) if uid else "friend"
    return None if tier == "intimate" else _TIER1_DENIED


def _cmd_tokens(event: Any, cmd_name: str) -> list[str]:
    tokens = str(getattr(event, "message_str", "") or "").strip().split()
    if tokens and tokens[0].lstrip("/").lower() == cmd_name.lower():
        tokens = tokens[1:]
    return tokens


def _touch_inst(plugin: Any, umo: str) -> None:
    fn = getattr(plugin, "set_inst", None)
    if callable(fn):
        try:
            fn(umo)
        except Exception:
            pass


def _current_inst(plugin: Any, umo: str) -> str:
    return _inst_of_umo(umo) or str(getattr(plugin, "_default_inst", "") or "")


def _role_help() -> str:
    return (
        "🎭 /role 用法：\n"
        "  /role | /role info — 查看当前生效人格与实例\n"
        "  /role list [keyword] — 查看本实例可用人格\n"
        "  /role <name> [--all]（或 /role use <name> [--all]）— 切换当前实例人格"
        "（--all 同时解除本实例其他会话的单会话锁定）\n"
        "  /role pin <name> — 仅锁定当前会话人格（不动实例与 QQ 资料）\n"
        "  /role unpin — 解除当前会话锁定，恢复跟随实例\n"
        "  /role reload — 热重载人格与角色外号库"
    )


def _cast_help() -> str:
    return (
        "🎬 /cast 用法（多人格同台，仅剧情模式）：\n"
        "  /cast | /cast list — 查看当前同台阵容与状态\n"
        "  /cast add <name...>（别名 join）— 邀请副人格加入同台\n"
        "  /cast rm <name...>（别名 leave）— 让副人格离开同台\n"
        "  /cast set <name...> — 覆盖整套同台阵容\n"
        "  /cast clear — 清空阵容并关闭本会话同台"
    )


def _mem_help() -> str:
    return (
        "🧠 /mem 用法：\n"
        "  /mem | /mem stats — 查看记忆层统计与当前记忆组\n"
        "  /mem forget — 清空当前记忆组的长期记忆（含图谱条目）\n"
        "  /mem graph — 查看知识图谱统计\n"
        "  /mem graph find <query> — 检索图谱条目\n"
        "  /mem graph node <key> — 查看图谱节点与邻居\n"
        "  /mem group — 查看记忆组列表与当前归属\n"
        "  /mem group set <umo> <name> | rm <umo> — 调整会话记忆组\n"
        "  /mem impression [uid] — 查看对指定用户的 SFW/NSFW 印象"
    )


def _ccn_help() -> str:
    return (
        "🧭 CCN 指令总览：\n"
        "  /role — 切换实例人格、单会话锁定、热重载\n"
        "  /cast — 多人格同台阵容管理\n"
        "  /mem — 长期记忆、知识图谱、记忆组与印象\n"
        "  /ccn — 状态与诊断（status|state|stats|doctor|preview|world|mode|nsfw|banter|debug）\n"
        "  /character — 角色外号库管理\n"
        "  /nsfw — 当前会话动态 NSFW 状态开关（on|off|status）\n"
        "  /yandere — 当前会话专属模式开关\n"
        "  /tier1 — 主角外观/称谓档案"
    )


async def handle_role_command(plugin: Any, event: Any) -> str:
    """处理 `/role`：实例与单会话人格切换、列表查看、热重载。"""
    denied = _require_tier1(plugin, event)
    if denied:
        return denied

    umo = str(getattr(event, "unified_msg_origin", "") or "")
    _touch_inst(plugin, umo)
    args = _cmd_tokens(event, "role")
    sub = args[0].lower() if args else ""

    if not sub or sub in ("info", "current", "cur"):
        doc = plugin._persona_for(umo)
        if doc is None:
            return "当前没有任何可用人格"
        inst = _current_inst(plugin, umo)
        inst_pid = str(plugin._cfg("persona_current", "", inst=inst) or "").strip()
        lines = [f"当前人格：{doc.display_name}（{doc.id}）"]
        if umo in plugin._session_persona:
            lines.append("生效来源：单会话锁定（用 /role unpin 恢复跟随实例）")
        else:
            lines.append(f"生效来源：跟随实例「{inst or '默认'}」")
        lines.append(
            f"世界观：{doc.world or '（未绑定）'}　称谓：{doc.world_role or '-'}"
        )
        lines.append(f"实例默认（{inst or '默认'}）：{inst_pid or '（未设置）'}")
        lines.append("\n用法：/role help 查看子命令")
        return "\n".join(lines)

    if sub == "help":
        return _role_help()

    if sub in ("list", "ls"):
        docs = plugin.personas.all()
        inst = _inst_of_umo(umo)
        pool = getattr(plugin, "_persona_pool", None)
        if pool is not None and inst:
            docs = pool.available_docs(inst, docs)
        if not docs:
            return (
                f"📋 本实例（{inst}）没有授权任何人格。\n"
                "请到 WebUI「人格与角色 → 实例授权」把人格授权给该实例。"
            )
        kw = " ".join(args[1:]).strip().lower()
        if kw:
            docs = [
                d for d in docs
                if kw in " ".join([
                    d.id, d.display_name, *(d.aliases or ()), d.world or "",
                ]).lower()
            ]
            if not docs:
                return f"📋 实例「{inst or '默认'}」下没有匹配「{kw}」的可用人格。"
        cur = plugin._persona_for(umo)
        inst_pid = str(plugin._cfg("persona_current", "", inst=inst) or "").strip()
        header = f"📋 实例「{inst or '默认'}」可用人格"
        if kw:
            header += f"（筛选：{kw}）"
        body = [header + "："]
        for d in docs:
            marks = []
            if cur and d.id == cur.id:
                marks.append("← 当前")
            if inst_pid and d.id == inst_pid:
                marks.append("实例默认")
            mark = (" " + " / ".join(marks)) if marks else ""
            w = f"[{d.world}]" if d.world else "[无世界观]"
            body.append(f"  · {d.display_name}（{d.id}）{w}{mark}")
        body.append(
            f"\n共 {len(docs)} 个；/role <name> 切实例人格，/role pin <name> 仅锁定本会话"
        )
        return "\n".join(body)

    if sub == "pin":
        if len(args) < 2:
            return "用法：/role pin <name>"
        target = " ".join(args[1:]).strip()
        doc = plugin.personas.resolve(target)
        if doc is None:
            return plugin._not_found(target, umo)
        if not plugin._persona_ok(umo, doc):
            return plugin._persona_denied(umo)
        plugin._apply_persona_switch(umo, doc, event, sync_context=False)
        await plugin._sync_session_persona_context(umo, new_pid=doc.id, event=event)
        return (
            f"本会话已单独锁定人格为 {doc.display_name}（{doc.id}）\n"
            "（不影响实例其他会话与 QQ 头像/昵称；用 /role unpin 恢复跟随实例）"
        )

    if sub == "unpin":
        had_override = umo in plugin._session_persona
        plugin._session_persona.pop(umo)
        doc = plugin._persona_for(umo)
        if doc is not None:
            await plugin._sync_session_persona_context(umo, new_pid=doc.id, event=event)
        inst = _current_inst(plugin, umo)
        prefix = "已解除单会话锁定，" if had_override else ""
        return (
            f"{prefix}已恢复跟随实例「{inst or '默认'}」人格："
            f"{doc.display_name if doc else '（无）'}"
        )

    if sub == "reload":
        plugin.personas.reload()
        plugin.state.invalidate()
        plugin._char_seeded.clear()
        plugin.seed_characters()
        plugin.reload_characters()
        return f"已重新加载 {len(plugin.personas)} 个人格"

    # `/role use <name> [--all]` 或直接 `/role <name> [--all]`
    rest = args[1:] if sub == "use" else args
    force_all = any(t.lower() == "--all" for t in rest)
    name_parts = [t for t in rest if t.lower() != "--all"]
    if not name_parts:
        return "用法：/role <name> [--all]"

    target = " ".join(name_parts).strip()
    doc = plugin.personas.resolve(target)
    if doc is None:
        return plugin._not_found(target, umo)
    if not plugin._persona_ok(umo, doc):
        return plugin._persona_denied(umo)

    inst = _current_inst(plugin, umo)
    cleared_pins = 0
    if force_all and inst:
        sp_dict = (
            plugin._session_persona.as_dict()
            if hasattr(plugin._session_persona, "as_dict")
            else dict(plugin._session_persona)
        )
        prefix = inst + ":"
        for u in list(sp_dict):
            if str(u).startswith(prefix) and u != umo:
                plugin._session_persona.pop(u)
                cleared_pins += 1

    notice = plugin._apply_instance_persona_switch(
        inst, doc, current_umo=umo, event=event, sync_contexts=False
    )
    await plugin._sync_session_persona_context(umo, new_pid=doc.id, event=event)
    if inst:
        plugin._spawn(plugin.sync_instance_persona_contexts(inst, notice=notice))

    if force_all:
        hint = (
            f"\n（已同步解除本实例其余 {cleared_pins} 个单会话锁定）"
            if cleared_pins
            else "\n（已按 --all 同步本实例全部会话）"
        )
    else:
        sp_dict = (
            plugin._session_persona.as_dict()
            if hasattr(plugin._session_persona, "as_dict")
            else {}
        )
        pinned = [
            u for u in sp_dict
            if str(u).startswith((inst + ":") if inst else "") and u != umo
        ]
        if pinned:
            hint = (
                f"\n（本实例另有 {len(pinned)} 个会话保持单会话锁定未变动；"
                "加 --all 可全部拉齐，仅锁本会话用 /role pin <name>）"
            )
        else:
            hint = "\n（如需仅锁本会话不动实例，用 /role pin <name>）"

    return f"实例「{inst or '默认'}」人格已切换为 {doc.display_name}（{doc.id}）{hint}"


def handle_cast_command(plugin: Any, event: Any) -> str:
    """处理 `/cast`：多人格同台管理。"""
    denied = _require_tier1(plugin, event)
    if denied:
        return denied

    umo = str(getattr(event, "unified_msg_origin", "") or "")
    _touch_inst(plugin, umo)
    args = _cmd_tokens(event, "cast")
    head = args[0].lower() if args else ""

    if head == "help":
        return _cast_help()

    if head in ("join", "leave"):
        sub, rest = head, args[1:]
    else:
        sub, rest = "cast", args

    return plugin._handle_costar_command(
        umo, sub, rest, is_private=_is_private_event(event)
    )


async def handle_mem_command(plugin: Any, event: Any) -> str:
    """处理 `/mem`：长期记忆、知识图谱、记忆组与印象。"""
    denied = _require_tier1(plugin, event)
    if denied:
        return denied

    umo = str(getattr(event, "unified_msg_origin", "") or "")
    _touch_inst(plugin, umo)
    args = _cmd_tokens(event, "mem")
    sub = args[0].lower() if args else ""

    if not sub or sub == "stats":
        s = plugin.memory.stats()
        grp = plugin.groups.group_of(umo)
        return (
            "🧠 记忆层\n"
            f"启用={s.get('enabled')} 可用={s.get('available')} "
            f"provider={s.get('provider', '-')}\n"
            f"会话 {s.get('sessions', 0)} 个 / 原子 {s.get('atoms', 0)} 条 / "
            f"{s.get('bytes', 0)} B\n"
            f"召回 top_k={s.get('top_k', '-')} 下限={s.get('min_score', '-')} "
            f"半衰期={s.get('half_life_days', '-')}天\n"
            f"embedding 缓存 {s.get('cached', 0)} 条，失败 {s.get('failures', 0)} 次"
            + (f"\n最近错误：{s['last_error']}" if s.get("last_error") else "")
            + f"\n当前会话记忆组：{grp}\n（/mem help 查看子命令）"
        )

    if sub == "help":
        return _mem_help()

    if sub == "forget":
        key = plugin.groups.group_of(umo)
        r = plugin.memory.forget(key)
        plugin.memory.flush()
        n = r.get("atoms", 0) if isinstance(r, dict) else int(r or 0)
        return f"已清空本会话记忆（{n} 条，记忆键 {key}）"

    if sub == "graph":
        g = plugin.memory.graph.stats()
        r = plugin.memory.graph_retriever.report()
        if len(args) >= 3 and args[1].lower() == "node":
            key = args[2]
            nb = plugin.memory.graph.neighbors(key, limit=15)
            ents = plugin.memory.graph.entries_for_node(key, limit=8)
            return (
                f"🔗 节点 {key}\n邻居 {len(nb)} 个：\n"
                + "\n".join(f"  --{rel}--> {k} ({c:.2f})" for k, rel, c in nb)
                + f"\n条目 {len(ents)} 条：\n"
                + "\n".join(f"  · {e.content[:80]}" for e in ents)
            )
        if len(args) >= 3 and args[1].lower() == "find":
            hits = await plugin.memory.graph_retriever.search(" ".join(args[2:]), 5)
            if not hits:
                return "没找到相关图谱条目"
            return (
                "🔎 图谱检索命中：\n"
                + "\n".join(f"  [{h.final_score:.3f}] {h.content[:100]}" for h in hits)
            )
        types = "、".join(f"{k}={v}" for k, v in g["node_types"].items())
        rels = "、".join(f"{k}={v}" for k, v in g["relation_types"].items())
        return (
            "🕸️ 知识图谱\n"
            f"节点 {g['nodes']}（{types or '空'}）\n"
            f"边 {g['edges']}（{rels or '空'}）\n"
            f"条目 {g['entries']}，条目↔节点链接 {g['entry_links']}\n"
            f"倒排词 {g['tokens']}，文件 {g['bytes']} B\n"
            f"检索：{r['searches']} 次（关键词命中 {r['keyword_hits']}，"
            f"向量命中 {r['vector_hits']}）\n"
            f"待固化窗口 {len(plugin.memory._pending)} 个\n"
            "用法：/mem graph node <node_key> ｜ /mem graph find <查询>"
        )

    if sub in ("group", "groups"):
        if len(args) >= 4 and args[1].lower() == "set":
            plugin.groups.assign(args[2], args[3])
            return f"已把 {args[2]} 归入记忆组 {args[3]}（仅共享长期记忆，不改会话人格）"
        if len(args) >= 3 and args[1].lower() == "rm":
            plugin.groups.remove(args[2])
            return f"已把 {args[2]} 移出记忆组"
        g = plugin.groups.all_groups()
        st = plugin.groups.stats()
        lines = [f"🧩 记忆组（{st['groups']} 组 / {st['members']} 会话，仅共享长期记忆）"]
        for name, meta in g.items():
            lines.append(f"  · {name}　[主实例={meta.get('instance') or '-'}]")
            for u in meta.get("members") or []:
                lines.append(f"      {u}")
        lines.append(f"\n当前会话归组：{plugin.groups.group_of(umo)}")
        lines.append("用法：/mem group set <umo> <组名> ｜ /mem group rm <umo>")
        return "\n".join(lines)

    if sub in ("impression", "imp"):
        uid_fallback = (
            ""
            if _is_private_event(event)
            else plugin._sender_id(event)
        )
        target_uid = args[1] if len(args) >= 2 else (uid_fallback or umo)
        imp = plugin.state.load_impression(target_uid)
        r = plugin.impressions.report()
        return (
            f"🖊️ 印象（uid={target_uid}）\n"
            f"轮数={imp.get('msg_count', 0)} "
            f"更新时间={imp.get('updated', 0) or '（从未）'}\n"
            f"SFW：{imp.get('sfw') or '（空）'}\n"
            f"NSFW：{imp.get('nsfw') or '（空）'}\n"
            f"人工覆写：SFW={imp.get('sfw_custom') or '（无）'} "
            f"NSFW={imp.get('nsfw_custom') or '（无）'}\n"
            f"总结器：阈值={r['threshold']} 已更新={r['updated']} 错误={r['errors']}"
        )

    return f"未知 /mem 子命令：{args[0]}。用法见 /mem help"


def _ccn_debug(plugin: Any, umo: str, mod: str) -> str:
    m = mod.lower()
    if m == "attention":
        r = plugin.attention.explain(umo)
        pol_fn = getattr(plugin, "_interject_policy", None)
        pol = pol_fn(umo) if callable(pol_fn) else plugin.interject.effective(umo)
        sw = (
            f"注意力={'开' if pol.get('attention_enabled') else '关'} · "
            f"隐性意图={'开' if pol.get('intent_enabled') else '关'} · "
            f"不回复判定={'开' if pol.get('judge_enabled') else '关'}"
        )
        return (
            f"🎯 注意力状态（本会话｜{sw}）\n"
            f"当前概率={r['probability']} 冷却中={r['in_cooldown']} "
            f"空闲={r['idle_minutes']}分\n"
            f"基础={r['base']} + 加成={r['boosts']}\n"
            f"退避={r['backoff']} × 时段={r['time_multiplier']} "
            f"× 读空气={r['read_air']}\n"
            f"软触发落空 {r['soft_misses']} 次，他人近况 {r['others_recent']} 条"
        )

    if m == "segment":
        r = plugin.segmenter.report()
        stream_fn = getattr(plugin, "_stream_on", None)
        stream_on = bool(stream_fn()) if callable(stream_fn) else bool(
            plugin._cfg("enable_streaming", False)
        )
        off = (
            "流式传输已开启 → 子代理整体停用（文本边流边切，等不了 LLM 分段）\n"
            if stream_on else ""
        )
        return (
            "✂️ 分段子代理\n"
            + off
            + f"私聊启用={plugin.segmenter.enabled_for(is_private=True)} "
            f"阈值={plugin.segmenter.threshold_for(is_private=True)}\n"
            f"群聊启用={plugin.segmenter.enabled_for(is_private=False)} "
            f"阈值={plugin.segmenter.threshold_for(is_private=False)}\n"
            f"调用 {r['calls']} 采用 {r['used']} 回退 {r['fallback']} "
            f"因短跳过 {r['skipped_short']} 错误 {r['errors']}"
            + (f"\n最近错误：{r['last_error']}" if r["last_error"] else "")
        )

    if m == "poke":
        r = plugin.poke.report()
        return (
            "👉 戳一戳\n"
            f"启用={r['enabled']} 方式={r['reply_mode']} "
            f"概率={r['probability']} 冷却={r['cooldown']}s "
            f"只理自己={r['only_self']}\n"
            f"见到 {r['seen']} 次，回复 {r['replied']} 次"
            f"（跳过：非自己 {r['skipped_self']} / 冷却 "
            f"{r['skipped_cooldown']} / 概率 {r['skipped_prob']}）"
        )

    if m == "tts":
        r = plugin.tts.report()
        return (
            f"🔊 TTS\n启用={r['enabled']} 可用={r['available']} "
            f"provider={r['provider']} 仅私聊={r['only_private']}\n"
            f"调用 {r['calls']} 成功 {r['ok']} 失败 {r['failed']} "
            f"跳过 {r['skipped']}"
            + (f"\n最近错误：{r['last_error']}" if r["last_error"] else "")
        )

    if m == "merge":
        r = plugin.merge.report()
        return (
            f"📎 连发合并\n启用={r['enabled']} 时间窗={r['window']}s "
            f"触发条数={r['min_count']}\n"
            f"批次数={r['batches']} 已提示={r['notices']} "
            f"待处理={r['pending']}"
        )

    if m == "judge":
        return "⚖️ 判定 subagent\n" + str(plugin.judge.report())

    if m == "proactive":
        r = plugin.scheduler.report()
        return (
            "⏰ 主动消息调度\n"
            f"启用={r['enabled']} 已发={r['emitted']} 轮询={r['ticks']}\n"
            f"最小间隔={r['min_interval_min']}分 "
            f"空闲阈值={r['idle_threshold_min']}分 "
            f"免打扰={r['quiet_hours'] or '（未设）'}\n"
            f"跟踪会话 {r['tracked_sessions']} 个，当前候选 {r['candidates']} 个\n"
            f"错误 {r['errors']} 次"
        )

    if m == "banter":
        banter = getattr(plugin, "banter", None)
        if banter is None:
            return "🎭 群聊串门\n（未初始化）"
        r = banter.report()
        return (
            "🎭 群聊串门（Bot 间小剧场）\n"
            f"配置={r['settings_path'] or '（内存）'}\n"
            f"已启用群={r['enabled_groups'] or '（无）'}\n"
            f"进行中={r['active_groups'] or '（无）'}\n"
            f"统计={r['stats']}"
        )

    if m == "admin":
        paths = getattr(plugin, "web_paths", []) or []
        return (
            "🖥️ 管理台\n"
            "页面：WebUI → 插件 → ChatCore Neo → admin\n"
            f"接口前缀：{webadmin.API_PREFIX}/*（已注册 {len(paths)} 个）\n"
            + ("\n".join("  " + p for p in paths) if paths
               else "（未注册：enable_admin_page 关闭或注册失败）")
        )

    return "用法：/ccn debug <attention|segment|poke|tts|merge|judge|proactive|banter|admin>"


def handle_ccn_command(plugin: Any, event: Any) -> str:
    """处理 `/ccn`：状态总览、人格体检/预览、私聊格式、模块排障。"""
    denied = _require_tier1(plugin, event)
    if denied:
        return denied

    umo = str(getattr(event, "unified_msg_origin", "") or "")
    _touch_inst(plugin, umo)
    args = _cmd_tokens(event, "ccn")
    sub = args[0].lower() if args else ""

    if not sub or sub == "help":
        return _ccn_help()

    uid = "" if _is_private_event(event) else plugin._sender_id(event)

    if sub == "status":
        doc = plugin._persona_for(umo)
        inst = _current_inst(plugin, umo)
        src = "单会话锁定" if umo in plugin._session_persona else f"跟随实例「{inst or '默认'}」"
        ws = world_mod.stats()
        lines = [
            f"🧭 CCN 状态（实例：{inst or '默认'}｜来源：{src}）",
            f"人格：{doc.display_name}（{doc.id}）" if doc else "人格：（无）",
        ]
        if doc is not None:
            st = plugin.state.load(umo, doc.id, uid)
            lines.append(f"状态：{st.snapshot()}（日志 {len(st.conversation_log)} 条）")
        lines.append(f"世界观：{ws.text()}｜运行统计：{plugin._stats}")
        return "\n".join(lines)

    if sub == "state":
        doc = plugin._persona_for(umo)
        if doc is None:
            return "无人格"
        st = plugin.state.load(umo, doc.id, uid)
        return (
            f"📊 {doc.display_name}（{doc.id}）\n{st.snapshot()}"
            f"\n日志 {len(st.conversation_log)} 条"
        )

    if sub == "stats":
        p = getattr(plugin, "_last_parts", {})
        ws = world_mod.stats()
        return (
            f"📈 运行统计\n{plugin._stats}\n"
            f"世界观：{ws.text()}\n状态：{plugin.state.stats()}\n"
            f"事件模板：{plugin.templates.stats()['templates']}\n"
            f"最近一次分区块：{p}"
        )

    if sub == "doctor":
        rep = doctor_mod.run()
        return f"🩺 chatcore_neo doctor\n{rep.text(limit=40)}"

    if sub in ("preview", "diff"):
        doc = (
            plugin.personas.resolve(args[1])
            if len(args) >= 2
            else plugin._persona_for(umo)
        )
        if doc is None:
            return "找不到人格"
        p = A.preview(doc)
        msg = (
            f"📐 {doc.display_name}（{doc.id}）装配预览\n"
            f"  稳定段 {p['stable_bytes']} B"
            f"（框架 {p['framework_bytes']} + 人格 {p['persona_bytes']}）\n"
            f"  旧形态 {p['legacy_bytes']} B　"
            f"每轮省 {p['saved_bytes']} B（{p['saved_pct']}%）"
        )
        if sub == "preview":
            msg += "\n\n--- 稳定段开头 700 字 ---\n" + p["stable_text"][:700]
        return msg

    if sub == "world":
        return world_mod.tool_world_list(args[1] if len(args) >= 2 else "")

    if sub == "mode":
        mode_map = {"1": 1, "bracket": 1, "2": 2, "plain": 2}
        raw = args[1].strip().lower() if len(args) >= 2 else ""
        if raw not in mode_map:
            cur = plugin._cfg("private_msg_mode", 1)
            cur_label = "bracket (1=括号描写)" if int(cur or 1) == 1 else "plain (2=无括号)"
            return (
                f"当前全局私聊发言格式：{cur_label}\n"
                "用法：/ccn mode <bracket|plain|1|2>\n"
                "  bracket / 1 = 括号描写（允许（神态/动作）描写，可换行分段）\n"
                "  plain   / 2 = 无括号（格式同群聊，不换行、短句）\n"
                "说明：会话级覆盖见 WebUI「会话设置」"
            )
        mode = mode_map[raw]
        plugin.config["private_msg_mode"] = mode
        try:
            plugin.config.save_config()
        except Exception as e:
            logger.warning(f"[chatcore_neo] 保存配置失败: {e!r}")
        label = "括号描写" if mode == 1 else "无括号（同群聊）"
        return f"全局私聊发言格式已设为 {mode} = {label}"

    if sub == "nsfw":
        return handle_nsfw_command(plugin, umo, _is_private_event(event), args[1:])

    if sub == "banter":
        return handle_banter_command(plugin, event, args[1:])

    if sub == "debug":
        return _ccn_debug(plugin, umo, args[1] if len(args) >= 2 else "")

    return f"未知 /ccn 子命令：{args[0]}。用法见 /ccn help"


def handle_nsfw_command(plugin: Any, umo: str, is_private: bool,
                        args: list[str] | tuple[str, ...]) -> str:
    """处理 `/nsfw [on|off|status]` 与 `/ccn nsfw [on|off|status]`。"""
    from .nsfw_state import IDLE_CLOSE_THRESHOLD

    store = getattr(plugin, "_nsfw_state", None)
    if store is None:
        return "动态 NSFW 状态存储尚未初始化。"

    _, eff_nsfw = plugin._resolve_session_params(umo, is_private)
    act = (args[0].strip().lower() if args else "")

    if not act or act in ("status", "状态"):
        snap = store.get(umo)
        perm_txt = "已开放" if eff_nsfw else "未开放（需先在 WebUI「会话设置」开启）"
        st_txt = "已激活（每轮动态注入完整规则）" if (eff_nsfw and snap.get("active")) else "未激活（仅轻量守卫）"
        idle = int(snap.get("idle_turns") or 0)
        reason = snap.get("reason") or "无"
        return (
            f"🔞 会话动态 NSFW 状态：{st_txt}\n"
            f"会话权限：{perm_txt}｜双方未命中轮数：{idle}/{IDLE_CLOSE_THRESHOLD}｜原因：{reason}\n"
            "用法：/nsfw on | /nsfw off | /nsfw status"
        )

    if act in ("on", "开", "1", "true", "enable"):
        if not eff_nsfw:
            return (
                "当前会话未开放 NSFW 权限（群聊默认关闭），请先在 WebUI「会话设置」"
                "开启该会话 NSFW 权限后再激活状态。"
            )
        store.set_active(umo, True, source="command", reason="管理员指令")
        return (f"已开启当前会话动态 NSFW 状态（后续每轮动态注入完整规则，连续 {IDLE_CLOSE_THRESHOLD} 轮"
                "双方未命中且下次请求仍未命中时自动关闭，可用 /nsfw off 手动关闭）。")

    if act in ("off", "关", "0", "false", "disable"):
        store.set_active(umo, False, source="command", reason="管理员指令")
        return "已关闭当前会话动态 NSFW 状态（已退回轻量守卫，不改前缀缓存）。"

    return "用法：/nsfw [on|开|off|关|status|状态]"


def handle_banter_command(plugin: Any, event: Any,
                          args: list[str] | tuple[str, ...]) -> str:
    """处理 `/ccn banter [角色A] [角色B] [话题...] | stop | status | on | off | help`。"""
    if _is_private_event(event):
        return "群聊串门（/ccn banter）仅在群聊中使用。"

    banter = getattr(plugin, "banter", None)
    if banter is None:
        return "群聊串门模块尚未初始化。"

    umo = str(getattr(event, "unified_msg_origin", "") or "")
    gid = plugin._group_id_of_umo(umo)
    if not gid:
        return "未能识别当前群号，无法执行 /ccn banter。"

    sender_id = plugin._sender_id(event)
    raw_cmd = str(getattr(event, "message_str", "") or "")
    if not banter.claim_command(gid, sender_id, raw_cmd):
        return ""

    toks = [str(x).strip() for x in (args or []) if str(x).strip()]
    act = toks[0].lower() if toks else ""

    if act in ("help", "h", "帮助"):
        return (
            "🎭 /ccn banter 用法（同群 Bot 间小剧场）：\n"
            "  /ccn banter — 随机挑 2 个在群 Bot 开聊\n"
            "  /ccn banter [角色A] [角色B] [话题...] — 指定角色与话题开聊\n"
            "  /ccn banter stop — 立刻叫停当前群小剧场\n"
            "  /ccn banter status — 查看开关、冷却、今日次数与在群 Bot\n"
            "  /ccn banter on | off — 开关本群自动串门"
        )

    if act in ("stop", "停", "cancel", "end"):
        stopped = banter.abort_session(gid, reason="manual_stop")
        return "已叫停当前群的小剧场。" if stopped else "当前群没有正在进行的小剧场。"

    if act in ("on", "开", "enable", "true"):
        banter.set_group_enabled(gid, True)
        return f"已为本群（{gid}）开启 Bot 间自动串门。"

    if act in ("off", "关", "disable", "false"):
        banter.set_group_enabled(gid, False)
        return f"已为本群（{gid}）关闭 Bot 间自动串门（如正在进行已一并叫停）。"

    if act in ("status", "状态"):
        peers = plugin._banter_group_peers(gid)
        off_fn = getattr(plugin, "_banter_group_offline_peers", None)
        offline_peers = off_fn(gid) if callable(off_fn) else []
        st = banter.status_for_group(gid, peers)
        en_txt = "已开启" if st["enabled"] else "未开启"
        sess = st["active"]
        if sess:
            act_txt = (
                f"进行中（{sess['source']}，第 {sess['round']}/{sess['max_rounds']} 轮，"
                f"参与：{'、'.join(sess['participants'])}"
                + (f"，话题：{sess['topic']}" if sess.get("topic") else "")
                + "）"
            )
        else:
            act_txt = "空闲"
        cd = int(st["cooldown_remaining_sec"] or 0)
        cd_txt = f"{cd // 60}分{cd % 60}秒" if cd > 0 else "无冷却"
        qh_txt = (
            f"{st['quiet_hours']}（当前免打扰中）"
            if st["in_quiet_hours"]
            else (st["quiet_hours"] or "未设")
        )
        peer_lines = (
            "、".join(f"{p['display_name']}({p['inst']}, 情绪{p['emotion']})" for p in st["peers"])
            if st["peers"]
            else "（无）"
        )
        off_line = ""
        if offline_peers:
            off_txt = "、".join(f"{p.display_name}({p.inst})" for p in offline_peers)
            off_line = f"\n当前离线已跳过（{len(offline_peers)}）：{off_txt}"
        return (
            f"🎭 本群串门状态（{gid}）\n"
            f"自动串门：{en_txt}｜小剧场：{act_txt}\n"
            f"冷却剩余：{cd_txt}｜今日：{st['daily_count']}/{st['daily_cap']} 次\n"
            f"免打扰时段：{qh_txt}\n"
            f"在群在线 Bot（{len(st['peers'])}）：{peer_lines}"
            f"{off_line}"
        )

    peers = plugin._banter_group_peers(gid)
    off_fn = getattr(plugin, "_banter_group_offline_peers", None)
    offline_peers = off_fn(gid) if callable(off_fn) else []
    for tok in toks[:2]:
        if match_peer_token(tok, peers) is None:
            off = match_peer_token(tok, offline_peers)
            if off is not None:
                return f"「{off.display_name}（{off.inst}）」当前不在线，无法拉进小剧场。"
    first, second, topic = parse_manual_banter_args(toks, peers)
    plan, reason = banter.start_manual(gid, peers, first=first, second=second, topic=topic)
    if plan is None:
        if reason == "active":
            return "当前群已有进行中的小剧场，可先发 /ccn banter stop。"
        if reason == "insufficient_peers":
            return "当前群内在线可用 Bot 不足 2 位（需要至少 2 个在线实例）。"
        return f"无法启动小剧场（{reason}）。"
    plugin._schedule_banter_plan(plan)
    topic_txt = f"，话题：{topic}" if topic else ""
    return (
        f"🎭 已开启群聊小剧场：{plan.speaker.display_name} × {plan.partner.display_name}"
        f"（计划 {plan.max_rounds} 轮{topic_txt}）"
    )
