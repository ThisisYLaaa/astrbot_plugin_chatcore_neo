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
RULE_IDS: tuple[str, ...] = ("nsfw", "yandere")
RULE_LABELS: dict[str, str] = {
    "nsfw": "NSFW",
    "yandere": "病娇执念（仅Tier1）",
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
    if m in (MODE_NARRATIVE, MODE_PLAIN):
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
    yandere = "yandere" in eff_rules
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
        "yandere": yandere,
        "inherited": not overridden,
        # 不填覆盖时会用到的（会话类型默认）取值，供页面显示「继承（…）」
        "default_mode": default_mode,
        "default_label": MODE_LABELS.get(default_mode, str(default_mode)),
        "default_nsfw": True if is_private else False,
        "default_rules": ["nsfw"] if is_private else [],
        # 该会话是否有显式覆盖（页面据此决定要不要给「清除」按钮）
        "overridden": overridden,
    }