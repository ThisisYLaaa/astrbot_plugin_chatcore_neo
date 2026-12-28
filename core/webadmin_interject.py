# -*- coding: utf-8 -*-
"""WebUI「插话与意图中心」接口组装与变更逻辑。

把「注意力插话 / 隐性意图分析 / 不回复判定」的读取、全局默认保存、
分会话覆写、冷却重置以及总览子系统状态从 `core/webadmin.py` 拆出，
避免单文件继续膨胀。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .interject import (
    DEFAULT_SETTINGS,
    load_settings,
    normalize_settings,
    save_settings,
)


def _inst_of(umo: str) -> str:
    s = str(umo or "")
    return s.split(":", 1)[0] if ":" in s else ""


def _with_inst(plugin: Any, inst: str, fn):
    use_fn = getattr(plugin, "use_inst", None)
    end_fn = getattr(plugin, "end_inst", None)
    if inst and callable(use_fn):
        tok = use_fn(inst)
        try:
            return fn()
        finally:
            if callable(end_fn):
                end_fn(tok)
    return fn()


def _interject_store(plugin: Any):
    return getattr(plugin, "interject", None)


def build_interject(plugin: Any, *, settings_path: Path | None = None) -> dict[str, Any]:
    """聚合当前实例的插话/意图/不回复判定配置与实时状态。"""
    ij = _interject_store(plugin)
    if ij is not None:
        defaults = dict(getattr(ij, "defaults", None) or DEFAULT_SETTINGS)
        overrides = ij.overrides()
    else:
        defaults = load_settings(settings_path)
        overrides = {}

    att = getattr(plugin, "attention", None)
    try:
        snap_list = att.snapshot() if att is not None else []
    except Exception:
        snap_list = []
    snap = {
        str(r.get("umo")): dict(r)
        for r in snap_list
        if isinstance(r, dict) and r.get("umo")
    }

    intent_last_ts = getattr(plugin, "_intent_last", {}) or {}
    now = time.time()
    all_umos = sorted(set(snap.keys()) | set(overrides.keys()))
    rows: list[dict[str, Any]] = []
    for u in all_umos:
        if ij is not None and callable(getattr(ij, "in_scope", None)) and not ij.in_scope(u):
            continue
        if ij is not None:
            eff = ij.resolve(u, defaults=defaults)
            last_intent = ij.last_intent(u)
        else:
            eff = {
                **defaults,
                "attention_enabled": False,
                "intent_enabled": False,
                "judge_enabled": False,
                "overridden": False,
            }
            last_intent = None
        if u in snap:
            ex = snap[u]
        elif att is not None and callable(getattr(att, "explain", None)):
            try:
                ex = att.explain(u)
            except Exception:
                ex = {}
        else:
            ex = {}
        iv_sec = int(eff.get("intent_interval_minutes", 30) or 0) * 60
        last_due = float(intent_last_ts.get(u, 0.0) or 0.0)
        next_due_sec = (
            max(0, int(iv_sec - (now - last_due)))
            if (iv_sec > 0 and last_due > 0)
            else 0
        )
        rows.append({
            "umo": u,
            "attention_enabled": bool(eff.get("attention_enabled", False)),
            "intent_enabled": bool(eff.get("intent_enabled", False)),
            "judge_enabled": bool(eff.get("judge_enabled", False)),
            "overridden": bool(eff.get("overridden", False)),
            "last_intent": last_intent,
            "next_due_sec": next_due_sec,
            "probability": float(ex.get("probability", 0.0) or 0.0),
            "in_cooldown": bool(ex.get("in_cooldown", False)),
            "idle_minutes": ex.get("idle_minutes", 0.0),
            "base": ex.get("base", 0.0),
            "boosts": ex.get("boosts", 0.0),
            "backoff": ex.get("backoff", 1.0),
            "time_multiplier": ex.get("time_multiplier", 1.0),
            "read_air": ex.get("read_air", 1.0),
            "soft_misses": int(ex.get("soft_misses", 0) or 0),
            "others_recent": int(ex.get("others_recent", 0) or 0),
            "effective_bubble_base": ex.get("effective_bubble_base", eff.get("bubble_base")),
            "effective_active_cap": ex.get("effective_active_cap", eff.get("active_cap")),
            "effective_cooldown": ex.get("effective_cooldown", eff.get("cool_down_seconds")),
            "effective_decay": ex.get("effective_decay", eff.get("decay_minutes")),
        })

    if ij is not None and callable(getattr(ij, "summary", None)):
        summary = dict(ij.summary())
    else:
        summary = {
            "attention_on": 0,
            "intent_on": 0,
            "judge_on": 0,
            "configured_sessions": len(overrides),
        }
    summary["tracked_sessions"] = len(rows)
    summary["max_probability"] = round(
        max((float(r.get("probability", 0.0) or 0.0) for r in rows), default=0.0),
        4,
    )

    try:
        judge_rep = plugin.judge.report() if getattr(plugin, "judge", None) else {}
    except Exception:
        judge_rep = {}

    instances: list[dict[str, Any]] = []
    try:
        store = getattr(plugin, "_inst_store", None)
        live = set(store.live_ids()) if store is not None else set()
    except Exception:
        live = set()
    ids = [
        i
        for i in (
            list((getattr(plugin, "_inst_cfgs", {}) or {}).keys())
            or [getattr(plugin, "_default_inst", "")]
        )
        if i and (not live or i in live)
    ]
    for iid in ids:
        try:
            rt = plugin._rt(iid) if callable(getattr(plugin, "_rt", None)) else None
            rt_ij = getattr(rt, "interject", None) if rt is not None else ij
            sm = rt_ij.summary() if rt_ij is not None else {}
            instances.append({
                "id": iid,
                "attention_on": int(sm.get("attention_on", 0) or 0),
                "intent_on": int(sm.get("intent_on", 0) or 0),
                "judge_on": int(sm.get("judge_on", 0) or 0),
            })
        except Exception:
            instances.append({
                "id": iid,
                "attention_on": 0,
                "intent_on": 0,
                "judge_on": 0,
            })

    return {
        "defaults": normalize_settings(defaults),
        "overrides": overrides,
        "rows": rows,
        "summary": summary,
        "judge": judge_rep,
        "instances": instances,
    }


def set_interject_defaults(
    plugin: Any, values: dict | None, *, settings_path: Path | None = None
) -> dict[str, Any]:
    """保存全局默认参数并热更新所有已加载实例。"""
    saved = save_settings(values or {}, path=settings_path)
    applied = 0
    runtimes = getattr(plugin, "_runtimes", None)
    if isinstance(runtimes, dict) and runtimes:
        for rt in runtimes.values():
            rt_ij = getattr(rt, "interject", None)
            rt_att = getattr(rt, "attention", None)
            if rt_ij is not None:
                rt_ij.update_defaults(saved)
                rt_ij.sync_attention(rt_att)
                applied += 1
    else:
        ij = _interject_store(plugin)
        if ij is not None:
            ij.update_defaults(saved)
            ij.sync_attention(getattr(plugin, "attention", None))
            applied = 1
    return {
        "defaults": saved,
        "applied": applied,
        **build_interject(plugin, settings_path=settings_path),
    }


def set_interject_override(
    plugin: Any, umo: str, values: dict | None, *, replace: bool = True
) -> dict[str, Any]:
    """写入指定会话的插话/意图/不回复判定覆写并同步至 AttentionManager。"""
    u = str(umo or "").strip()
    if not u:
        raise ValueError("umo 不能为空")

    def _run() -> dict[str, Any]:
        ij = _interject_store(plugin)
        if ij is None:
            raise RuntimeError("interject 存储未初始化")
        ov = ij.set_override(u, values or {}, replace=replace)
        ij.sync_attention(getattr(plugin, "attention", None))
        return {"overrides": ov, **build_interject(plugin)}

    return _with_inst(plugin, _inst_of(u), _run)


def clear_interject_override(plugin: Any, umo: str) -> dict[str, Any]:
    """清除指定会话的全部插话/意图/不回复判定覆写。"""
    u = str(umo or "").strip()
    if not u:
        raise ValueError("umo 不能为空")

    def _run() -> dict[str, Any]:
        ij = _interject_store(plugin)
        if ij is None:
            raise RuntimeError("interject 存储未初始化")
        ov = ij.clear_override(u)
        ij.sync_attention(getattr(plugin, "attention", None))
        return {"overrides": ov, **build_interject(plugin)}

    return _with_inst(plugin, _inst_of(u), _run)


def reset_interject(plugin: Any, umo: str) -> dict[str, Any]:
    """重置指定会话的注意力冷却与隐性意图抽样计时。"""
    u = str(umo or "").strip()
    if not u:
        raise ValueError("umo 不能为空")

    def _run() -> dict[str, Any]:
        att = getattr(plugin, "attention", None)
        if att is not None:
            att.reset(u)
        ij = _interject_store(plugin)
        if ij is not None:
            ij.clear_runtime_state(u)
        last_map = getattr(plugin, "_intent_last", None)
        if isinstance(last_map, dict):
            last_map.pop(u, None)
        return {"reset": u, **build_interject(plugin)}

    return _with_inst(plugin, _inst_of(u), _run)


def interject_feature_rows(plugin: Any) -> list[dict[str, Any]]:
    """供总览页「子系统状态」使用的 3 行 Opt-in 状态。"""
    ij = _interject_store(plugin)
    try:
        sm = ij.summary() if ij is not None else {}
    except Exception:
        sm = {}
    out: list[dict[str, Any]] = []
    for title, key in (
        ("注意力插话", "attention_on"),
        ("隐性意图分析", "intent_on"),
        ("不回复判定", "judge_on"),
    ):
        cnt = int(sm.get(key, 0) or 0)
        out.append({
            "name": title,
            "enabled": cnt > 0,
            "gate": "interject（分会话开启）",
            "detail": f"{cnt} 个群已开启" if cnt else "尚无群聊开启",
        })
    return out
