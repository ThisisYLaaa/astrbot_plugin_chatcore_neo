# -*- coding: utf-8 -*-
"""会话级发言参数：发言模式 + 额外规则集的解析与归一化。

数据放在 `state/_session_params.json`（JsonMap，键 = UMO）：

    {"<umo>": {"mode": 1|2, "rules": ["nsfw"]}}

* `mode`：1 = 剧情向（括号描写）；2 = 纯信息（无括号）。缺省 = 按会话类型默认。
* `rules`：额外规则列表（当前仅 "nsfw"）。缺省 = 按会话类型默认；[] = 明确全关。

解析规则（`resolve`）
----------------------
* 私聊默认：mode = 全局 `private_msg_mode`，nsfw = 开
* 群聊默认：mode = 2（纯信息），nsfw = 关
* 显式覆盖优先于默认；`rules` 一旦显式给出（含空数组）就整体覆盖默认集。

本模块可脱离框架单测，不 import 任何 astrbot 依赖。
"""
from __future__ import annotations

from typing import Any

# 合法发言模式
MODE_NARRATIVE = 1          # 剧情向（括号描写）
MODE_PLAIN = 2              # 纯信息（无括号）

# 已知的额外规则 id（未来扩展时在这里登记，WebUI 会读取这个常量）
# 注：病娇/重女开关已改为按 (会话, 人格) 独立配置与持久化的专属模式（不再属于全局/整会话 rules）。
RULE_IDS: tuple[str, ...] = ("nsfw",)
RULE_LABELS: dict[str, str] = {
    "nsfw": "NSFW",
}

MODE_LABELS: dict[int, str] = {
    MODE_NARRATIVE: "剧情向（括号描写）",
    MODE_PLAIN: "纯信息（无括号）",
}


def normalize_override(values: dict | None) -> dict:
    """把外部传入的覆盖参数归一化：只保留合法键、转成正确类型。

    非法值直接丢弃（null/空串 = 该键未设置，继承默认）。
    """
    out: dict = {}
    if not isinstance(values, dict):
        return out
    m = values.get("mode")
    if not isinstance(m, bool) and m in (MODE_NARRATIVE, MODE_PLAIN):
        out["mode"] = int(m)
    r = values.get("rules")
    if r is None or r == "":
        pass                            # 未设置，继承默认
    elif isinstance(r, (list, tuple, set)):
        ids = [str(x).strip() for x in r]

        def _ok(x: str):
            return x in RULE_IDS

        out["rules"] = [x for x in ids if _ok(x)]
    return out


def resolve_rules(is_private: bool, override: dict | None = None,
                  global_mode: int | None = None) -> tuple[int, set[str]]:
    """求某会话的最终生效 (发言模式, 额外规则集合)。

    私聊默认规则含 `nsfw`、不含 `yandere`；群聊默认规则为空集。
    显式覆盖的 `rules`（含空数组 `[]`）整体覆盖默认集。
    """
    ov = override or {}
    if is_private:
        eff_mode = int(ov.get("mode") or global_mode or MODE_NARRATIVE)
        default_rules = {"nsfw"}
    else:
        eff_mode = int(ov.get("mode") or MODE_PLAIN)
        default_rules = set()
    if eff_mode not in (MODE_NARRATIVE, MODE_PLAIN):
        eff_mode = MODE_NARRATIVE if is_private else MODE_PLAIN
    rules_ov = ov.get("rules")
    if rules_ov is not None:
        eff_rules = {str(x).strip() for x in rules_ov if str(x).strip() in RULE_IDS}
    else:
        eff_rules = default_rules
    return eff_mode, eff_rules


def resolve(is_private: bool, override: dict | None = None,
            global_mode: int | None = None) -> tuple[int, bool]:
    """求某会话的最终生效 (发言模式, 是否启用 nsfw)。

    `override` 为 `_session_params.json` 里该会话的值（已归一化或原始 dict）；
    `global_mode` 为配置文件里的 `private_msg_mode`（私聊默认发言模式）。
    """
    eff_mode, eff_rules = resolve_rules(is_private, override, global_mode=global_mode)
    return eff_mode, ("nsfw" in eff_rules)


def describe(is_private: bool, override: dict | None = None,
             global_mode: int | None = None) -> dict:
    """给 WebUI 用：显式覆盖 + 解析后生效值 + 是否继承。"""
    mode, eff_rules = resolve_rules(is_private, override, global_mode)
    nsfw = "nsfw" in eff_rules
    ov = override or {}
    # 「继承」到底继承成什么，页面必须能直接显示出来 —— 否则私聊那行写着
    # 「继承（全局设置）」，用户看不出它实际是剧情向（2026-10-30 用户反馈）。
    default_mode = int(global_mode or MODE_NARRATIVE) if is_private else MODE_PLAIN
    if default_mode not in (MODE_NARRATIVE, MODE_PLAIN):
        default_mode = MODE_NARRATIVE if is_private else MODE_PLAIN
    overridden = bool(ov.get("mode")) or ov.get("rules") is not None
    return {
        "override_mode": ov.get("mode"),
        "override_rules": ov.get("rules"),
        "mode": mode,
        "mode_label": MODE_LABELS.get(mode, str(mode)),
        "rules": [r for r in RULE_IDS if r in eff_rules],
        "nsfw": nsfw,
        "inherited": not overridden,
        # 不填覆盖时会用到的（会话类型默认）取值，供页面显示「继承（…）」
        "default_mode": default_mode,
        "default_label": MODE_LABELS.get(default_mode, str(default_mode)),
        "default_nsfw": True if is_private else False,
        "default_rules": ["nsfw"] if is_private else [],
        # 该会话是否有显式覆盖（页面据此决定要不要给「清除」按钮）
        "overridden": overridden,
    }


def yandere_session_states(store: Any, umo: str) -> dict[str, bool]:
    """返回某会话下已记录的 `{persona_id: bool}`（过滤空键，只保留开启项）。"""
    if store is None or not umo:
        return {}
    try:
        raw = store.get(str(umo))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip(): True for k, v in raw.items()
            if str(k).strip() and bool(v)}


def get_session_yandere(store: Any, umo: str, persona_id: str) -> bool:
    """查询 `(umo, persona_id)` 是否开启该人格的专属病娇/重女模式。"""
    pid = str(persona_id or "").strip()
    if not pid:
        return False
    return bool(yandere_session_states(store, umo).get(pid, False))


def set_session_yandere(store: Any, umo: str, persona_id: str,
                        enabled: bool) -> dict[str, bool]:
    """设置 `(umo, persona_id)` 专属开关并落盘；全关时移除会话空键。"""
    u = str(umo or "").strip()
    pid = str(persona_id or "").strip()
    if store is None or not u or not pid:
        return {}
    cur = yandere_session_states(store, u)
    if enabled:
        cur[pid] = True
    else:
        cur.pop(pid, None)
    if cur:
        store.set(u, cur, persist=True)
    else:
        store.pop(u, persist=True)
    return cur


DEFAULT_YANDERE_TRANSITION_TURNS = 4


def set_yandere_transition(store: Any, umo: str, persona_id: str,
                           enabled: bool, *,
                           turns: int = DEFAULT_YANDERE_TRANSITION_TURNS) -> dict:
    """记录一次性的多轮模式切换过渡状态并落盘（覆盖未走完的旧切换）。"""
    u = str(umo or "").strip()
    pid = str(persona_id or "").strip()
    t = max(1, int(turns or DEFAULT_YANDERE_TRANSITION_TURNS))
    if store is None or not u or not pid:
        return {}
    raw = store.get(u)
    cur = dict(raw) if isinstance(raw, dict) else {}
    entry = {
        "enabled": bool(enabled),
        "turns_left": t,
        "total_turns": t,
        "anchor_set": False,
        "anchor_sigs": [],
    }
    cur[pid] = entry
    store.set(u, cur, persist=True)
    return dict(entry)


def consume_yandere_transition(store: Any, umo: str, persona_id: str, *,
                               tail_sigs: list[str] | tuple[str, ...] = ()
                               ) -> dict | None:
    """消费一轮过渡纠偏计数；首次消费时锁定切换前的上下文尾部指纹。"""
    u = str(umo or "").strip()
    pid = str(persona_id or "").strip()
    if store is None or not u or not pid:
        return None
    raw = store.get(u)
    if not isinstance(raw, dict) or not isinstance(raw.get(pid), dict):
        return None
    cur = dict(raw)
    entry = dict(cur[pid])
    rem = int(entry.get("turns_left") or 0)
    if rem <= 0:
        cur.pop(pid, None)
        if cur:
            store.set(u, cur, persist=True)
        else:
            store.pop(u, persist=True)
        return None

    total = max(1, int(entry.get("total_turns") or rem))
    step = max(1, total - rem + 1)
    if not entry.get("anchor_set"):
        entry["anchor_set"] = True
        entry["anchor_sigs"] = [str(s) for s in (tail_sigs or ()) if s]

    anchor_sigs = [str(s) for s in (entry.get("anchor_sigs") or []) if s]
    new_rem = rem - 1
    if new_rem <= 0:
        cur.pop(pid, None)
    else:
        entry["turns_left"] = new_rem
        cur[pid] = entry

    if cur:
        store.set(u, cur, persist=True)
    else:
        store.pop(u, persist=True)

    return {
        "enabled": bool(entry.get("enabled")),
        "step": step,
        "total": total,
        "turns_left_before": rem,
        "turns_left_after": max(0, new_rem),
        "anchor_sigs": anchor_sigs,
    }