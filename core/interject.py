# -*- coding: utf-8 -*-
"""插话与意图中心：注意力插话 / 隐性意图分析 / 不回复判定的两层配置与运行态。

架构对齐 `core/proactive.py`：
  * 功能级全局默认：`plugin_data/chatcore_neo/interject/settings.json`
  * 实例级分会话覆写：`instances/<inst>/interject/overrides.json`（严格 Opt-in，未显式开启的群聊默认关闭）

本模块不依赖任何 AstrBot 框架对象，可脱离框架独立单测。
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

from .judge import parse_list_cfg
from .paths import INTERJECT_DIR

logger = logging.getLogger("astrbot")

SETTINGS_PATH: Path = INTERJECT_DIR / "settings.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    # 注意力插话
    "bubble_base": 0.03,
    "active_cap": 0.30,
    "decay_minutes": 3.0,
    "hard_trigger_boost": 0.10,
    "cool_down_seconds": 20.0,
    "no_action_backoff": 0.5,
    "backoff_floor": 0.25,
    "followup_boost": 0.15,
    "others_window_seconds": 60.0,
    "others_density_threshold": 6,
    "hard_trigger_force": True,
    "wake_by_role": False,
    # 隐性意图分析
    "intent_interval_minutes": 30,
    "intent_timeout": 15,
    "intent_bump": 0.09,
    "intent_trigger_score": 70,
    "intent_prompt": "",
    # 不回复判定
    "judge_skip_private": True,
    "judge_attention_only": False,
    "judge_exempt_users": [],
    "judge_prompt": "",
    "judge_timeout": 5,
}

# 旧实例 config.json 键名 → 新 settings.json 键名
_LEGACY_KEY_MAP: dict[str, str] = {
    "attention_bubble_base": "bubble_base",
    "attention_active_cap": "active_cap",
    "attention_decay_minutes": "decay_minutes",
    "attention_hard_boost": "hard_trigger_boost",
    "attention_cooldown": "cool_down_seconds",
    "attention_backoff": "no_action_backoff",
    "attention_backoff_floor": "backoff_floor",
    "attention_followup_boost": "followup_boost",
    "attention_others_window": "others_window_seconds",
    "attention_others_limit": "others_density_threshold",
    "attention_hard_trigger_force": "hard_trigger_force",
    "attention_wake_by_role": "wake_by_role",
    "intent_interval_minutes": "intent_interval_minutes",
    "intent_timeout": "intent_timeout",
    "intent_bump": "intent_bump",
    "intent_trigger_score": "intent_trigger_score",
    "intent_prompt": "intent_prompt",
    "no_reply_judge_skip_private": "judge_skip_private",
    "no_reply_judge_attention_only": "judge_attention_only",
    "no_reply_judge_exempt_users": "judge_exempt_users",
    "no_reply_judge_prompt": "judge_prompt",
    "no_reply_judge_timeout": "judge_timeout",
}

OVERRIDE_BOOL_KEYS: tuple[str, ...] = (
    "attention_enabled",
    "intent_enabled",
    "judge_enabled",
)

OVERRIDE_FLOAT_SPECS: dict[str, tuple[float, float]] = {
    "bubble_base": (0.0, 1.0),
    "active_cap": (0.0, 1.0),
    "decay_minutes": (0.1, 1440.0),
    "cool_down_seconds": (0.0, 86400.0),
    "hard_trigger_boost": (0.0, 1.0),
    "intent_bump": (0.0, 1.0),
}

OVERRIDE_INT_SPECS: dict[str, tuple[int, int]] = {
    "intent_interval_minutes": (0, 1440),
    "intent_trigger_score": (0, 100),
}

OVERRIDE_OPT_BOOL_KEYS: tuple[str, ...] = ("judge_attention_only",)
OVERRIDE_STR_KEYS: tuple[str, ...] = (
    "intent_prompt",
    "judge_prompt",
)

OVERRIDE_KEYS: tuple[str, ...] = (
    *OVERRIDE_BOOL_KEYS,
    *OVERRIDE_FLOAT_SPECS.keys(),
    *OVERRIDE_INT_SPECS.keys(),
    *OVERRIDE_OPT_BOOL_KEYS,
    *OVERRIDE_STR_KEYS,
)


def _to_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _to_float(val: Any, default: float, lo: float, hi: float) -> float:
    if val in (None, ""):
        return default
    try:
        return max(lo, min(hi, float(val)))
    except (TypeError, ValueError):
        return default


def _to_int(val: Any, default: int, lo: int, hi: int) -> int:
    if val in (None, ""):
        return default
    try:
        return max(lo, min(hi, int(float(val))))
    except (TypeError, ValueError):
        return default


def normalize_settings(values: dict | None) -> dict[str, Any]:
    """归一化功能级全局默认参数并钳位边界。"""
    out = dict(DEFAULT_SETTINGS)
    out["judge_exempt_users"] = list(DEFAULT_SETTINGS["judge_exempt_users"])
    if not isinstance(values, dict):
        return out

    float_specs = {
        "bubble_base": (0.0, 1.0),
        "active_cap": (0.0, 1.0),
        "decay_minutes": (0.1, 1440.0),
        "hard_trigger_boost": (0.0, 1.0),
        "cool_down_seconds": (0.0, 86400.0),
        "no_action_backoff": (0.0, 1.0),
        "backoff_floor": (0.0, 1.0),
        "followup_boost": (0.0, 1.0),
        "others_window_seconds": (1.0, 3600.0),
        "intent_bump": (0.0, 1.0),
    }
    for k, (lo, hi) in float_specs.items():
        if k in values:
            out[k] = _to_float(values.get(k), float(out[k]), lo, hi)
    out["active_cap"] = max(float(out["bubble_base"]), float(out["active_cap"]))

    int_specs = {
        "others_density_threshold": (1, 500),
        "intent_interval_minutes": (0, 1440),
        "intent_timeout": (1, 120),
        "intent_trigger_score": (0, 100),
        "judge_timeout": (1, 120),
    }
    for k, (lo, hi) in int_specs.items():
        if k in values:
            out[k] = _to_int(values.get(k), int(out[k]), lo, hi)

    for k in ("hard_trigger_force", "wake_by_role",
              "judge_skip_private", "judge_attention_only"):
        if k in values and values.get(k) is not None:
            out[k] = _to_bool(values.get(k), bool(out[k]))

    for k in ("intent_prompt", "judge_prompt"):
        if k in values and values.get(k) is not None:
            out[k] = str(values.get(k) or "").strip()

    if "judge_exempt_users" in values:
        out["judge_exempt_users"] = parse_list_cfg(values.get("judge_exempt_users"))
    return out


def _atomic_write_json(path: Path, payload: Any, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=indent),
        encoding="utf-8",
    )
    tmp.replace(path)


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """读取全局功能默认参数；缺失或损坏时回退内置默认。"""
    target = Path(path) if path else SETTINGS_PATH
    try:
        raw = target.read_text(encoding="utf-8-sig").strip()
        if not raw:
            return normalize_settings({})
        return normalize_settings(json.loads(raw))
    except FileNotFoundError:
        return normalize_settings({})
    except Exception as e:
        logger.warning(f"[chatcore_neo] 插话与意图默认配置损坏，按默认处理: {e!r}")
        return normalize_settings({})


def save_settings(values: dict | None, path: Path | None = None) -> dict[str, Any]:
    """保存全局功能默认参数（原子替换），返回归一化后的配置。"""
    target = Path(path) if path else SETTINGS_PATH
    out = normalize_settings(values)
    try:
        _atomic_write_json(target, out, indent=2)
    except Exception as e:
        logger.warning(f"[chatcore_neo] 插话与意图默认配置写入失败: {e!r}")
    return out


def migrate_settings_from_cfg(cfg: Any, path: Path | None = None) -> bool:
    """仅在目标 settings.json 不存在时，从旧实例配置迁移默认参数。

    不会开启任何会话（严格保持 Opt-in 语义）。
    """
    target = Path(path) if path else SETTINGS_PATH
    if target.exists():
        return False
    extracted: dict[str, Any] = {}
    if cfg is not None:
        getter = getattr(cfg, "get", None)
        for old_key, new_key in _LEGACY_KEY_MAP.items():
            try:
                val = getter(old_key, None) if callable(getter) else cfg.get(old_key)
            except Exception:
                val = None
            if val is not None:
                extracted[new_key] = val
    save_settings(extracted, path=target)
    return True


def normalize_override(values: dict | None) -> dict[str, Any]:
    """归一化单会话覆写（空串/None 不落盘，表示继承全局）。"""
    out: dict[str, Any] = {}
    if not isinstance(values, dict):
        return out

    for k in OVERRIDE_BOOL_KEYS:
        if k in values and values.get(k) is not None:
            out[k] = _to_bool(values.get(k), False)

    for k, (lo, hi) in OVERRIDE_FLOAT_SPECS.items():
        v = values.get(k)
        if v not in (None, ""):
            try:
                out[k] = max(lo, min(hi, float(v)))
            except (TypeError, ValueError):
                pass

    for k, (lo, hi) in OVERRIDE_INT_SPECS.items():
        v = values.get(k)
        if v not in (None, ""):
            try:
                out[k] = max(lo, min(hi, int(float(v))))
            except (TypeError, ValueError):
                pass

    for k in OVERRIDE_OPT_BOOL_KEYS:
        if k in values and values.get(k) not in (None, ""):
            out[k] = _to_bool(values.get(k), False)

    for k in OVERRIDE_STR_KEYS:
        v = values.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()

    if "bubble_base" in out and "active_cap" in out:
        out["active_cap"] = max(out["bubble_base"], out["active_cap"])
    return out


class InterjectStore:
    """实例级分会话覆写存储 + 生效策略解析 + 轻量意图运行态。"""

    def __init__(
        self,
        overrides_path: Path,
        defaults: dict | None = None,
        scope: Callable[[str], bool] | None = None,
    ) -> None:
        self.overrides_path = Path(overrides_path)
        self.defaults: dict[str, Any] = normalize_settings(defaults)
        self._scope = scope
        self._overrides: dict[str, dict[str, Any]] = {}
        self._intent_last: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        try:
            raw = self.overrides_path.read_text(encoding="utf-8-sig").strip()
            d = json.loads(raw) if raw else {}
        except FileNotFoundError:
            self._overrides = {}
            return
        except Exception as e:
            logger.warning(f"[chatcore_neo] 分会话插话覆写文件损坏，按空处理: {e!r}")
            self._overrides = {}
            return
        if not isinstance(d, dict):
            self._overrides = {}
            return
        raw_ov = d.get("overrides") if "overrides" in d else d
        clean: dict[str, dict[str, Any]] = {}
        if isinstance(raw_ov, dict):
            for u, ov in raw_ov.items():
                su = str(u or "").strip()
                if su and isinstance(ov, dict):
                    norm = normalize_override(ov)
                    if norm:
                        clean[su] = norm
        self._overrides = clean

    def save(self) -> None:
        payload = {"version": 1, "overrides": self._overrides}
        try:
            _atomic_write_json(self.overrides_path, payload, indent=2)
        except Exception as e:
            logger.warning(f"[chatcore_neo] 分会话插话覆写写入失败: {e!r}")

    def in_scope(self, umo: str) -> bool:
        if self._scope is None:
            return True
        try:
            return bool(self._scope(umo))
        except Exception:
            return True

    def update_defaults(self, defaults: dict | None) -> None:
        self.defaults = normalize_settings(defaults)

    def overrides(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._overrides.items()}

    def override_for(self, umo: str) -> dict[str, Any]:
        return dict(self._overrides.get(str(umo), {}) or {})

    def set_override(
        self, umo: str, values: dict | None, *, replace: bool = False
    ) -> dict[str, dict[str, Any]]:
        """写入某会话覆写并落盘。

        replace=True：按整行表单语义直接覆盖（留空字段即恢复继承全局）。
        replace=False：合并更新，显式传入 None/"" 的键视为清除该项覆写。
        """
        u = str(umo or "").strip()
        if not u:
            return self.overrides()
        raw = values if isinstance(values, dict) else {}
        if replace:
            nxt = normalize_override(raw)
        else:
            cur = dict(self._overrides.get(u, {}) or {})
            for k in OVERRIDE_KEYS:
                if k in raw and raw[k] in (None, ""):
                    cur.pop(k, None)
            cur.update(normalize_override(raw))
            nxt = normalize_override(cur)
        if nxt:
            self._overrides[u] = nxt
        else:
            self._overrides.pop(u, None)
        self.save()
        return self.overrides()

    def clear_override(self, umo: str) -> dict[str, dict[str, Any]]:
        u = str(umo or "").strip()
        if u in self._overrides:
            self._overrides.pop(u, None)
            self.save()
        return self.overrides()

    def resolve(
        self, umo: str, defaults: dict | None = None
    ) -> dict[str, Any]:
        """解析某会话最终生效配置（默认 + 严格 Opt-in 三开关 + 会话覆写）。"""
        base = normalize_settings(defaults) if defaults is not None else dict(self.defaults)
        ov = self._overrides.get(str(umo), {}) or {}
        eff: dict[str, Any] = {
            **base,
            "attention_enabled": bool(ov.get("attention_enabled", False)),
            "intent_enabled": bool(ov.get("intent_enabled", False)),
            "judge_enabled": bool(ov.get("judge_enabled", False)),
            "overridden": bool(ov),
        }
        for k, v in ov.items():
            if k not in OVERRIDE_BOOL_KEYS:
                eff[k] = v
        eff["active_cap"] = max(
            float(eff.get("bubble_base", 0.03)),
            float(eff.get("active_cap", 0.30)),
        )
        return eff

    def sync_attention(self, attention: Any) -> None:
        """把全局默认与全部会话覆写同步到 AttentionManager。"""
        if attention is None:
            return
        d = self.defaults
        attention.bubble_base = float(d["bubble_base"])
        attention.active_cap = max(attention.bubble_base, float(d["active_cap"]))
        attention.decay_minutes = max(0.1, float(d["decay_minutes"]))
        attention.hard_trigger_boost = max(0.0, float(d["hard_trigger_boost"]))
        attention.cool_down_seconds = max(0.0, float(d["cool_down_seconds"]))
        attention.no_action_backoff = float(d["no_action_backoff"])
        attention.backoff_floor = float(d["backoff_floor"])
        attention.followup_boost = float(d["followup_boost"])
        attention.others_window_seconds = float(d["others_window_seconds"])
        attention.others_density_threshold = int(d["others_density_threshold"])
        if hasattr(attention, "sync_overrides"):
            attention.sync_overrides(self._overrides)
        else:
            for u, ov in self._overrides.items():
                attention.set_group_override(u, ov)

    def any_enabled(self, kind: str) -> bool:
        key = f"{kind}_enabled"
        return any(
            ov.get(key) is True
            for u, ov in self._overrides.items()
            if self.in_scope(u)
        )

    def summary(self) -> dict[str, int]:
        scoped = [ov for u, ov in self._overrides.items() if self.in_scope(u)]
        return {
            "attention_on": sum(1 for ov in scoped if ov.get("attention_enabled") is True),
            "intent_on": sum(1 for ov in scoped if ov.get("intent_enabled") is True),
            "judge_on": sum(1 for ov in scoped if ov.get("judge_enabled") is True),
            "configured_sessions": len(scoped),
        }

    def record_intent_result(
        self,
        umo: str,
        score: int,
        triggered: bool,
        *,
        msg_preview: str = "",
        ts: float | None = None,
    ) -> None:
        u = str(umo or "").strip()
        if not u:
            return
        self._intent_last[u] = {
            "score": int(score),
            "triggered": bool(triggered),
            "ts": float(ts if ts is not None else time.time()),
            "msg_preview": str(msg_preview or "")[:40],
        }

    def last_intent(self, umo: str) -> dict[str, Any] | None:
        rec = self._intent_last.get(str(umo or "").strip())
        return dict(rec) if rec else None

    def clear_runtime_state(self, umo: str) -> None:
        self._intent_last.pop(str(umo or "").strip(), None)


# ------------------------------------------------------------ 群聊识别与多 Bot 协同辅助

_CJK_CHAR = "\u4e00-\u9fff"
_SLUG_ALIAS_RE = re.compile(r"[_/\\]")
_SINGLE_NAME_PREFIX = "小阿大"
_SINGLE_NAME_SUFFIX = r"(?:姐|妹|酱|宝|小姐|大人|掌柜|天师|老师|同学|哥|弟|呢|呀|啊|嘛|吗|？|\?|！|!|,|，)"
_SINGLE_NAME_FALSE_WORDS: dict[str, tuple[str, ...]] = {
    "祀": ("祭祀", "享祀", "奉祀", "祠祀", "祀典", "合祀"),
    "黍": ("黄黍", "黑黍", "玉蜀黍", "黍米", "黍子"),
    "诀": ("秘诀", "口诀", "要诀", "诀别", "永诀", "诀窍", "心诀", "剑诀"),
    "明": ("明白", "明天", "明显", "明确", "聪明", "说明", "文明", "光明", "证明", "发明", "明早", "明晚"),
    "信": ("相信", "信息", "信任", "自信", "短信", "微信", "信号", "信用", "置信", "信件", "写信", "回信"),
    "令": ("命令", "指令", "口令", "下令", "令人", "法令", "时令", "县令"),
}
_PAIR_QUOTES = (
    ('"', '"'),
    ("“", "”"),
    ("‘", "’"),
    ("「", "」"),
    ("『", "』"),
)


def mentions_persona_name(
    text: str,
    display_name: str,
    aliases: tuple[str, ...] | list[str] | None = None,
) -> bool:
    """判断消息文本是否直接呼唤/提及某角色名或别名（含单字中文名误触防护）。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    candidates: list[str] = []
    dn = str(display_name or "").strip()
    if dn:
        candidates.append(dn)
    for a in (aliases or ()):
        s = str(a or "").strip()
        if s and not _SLUG_ALIAS_RE.search(s) and s not in candidates:
            candidates.append(s)

    for nm in candidates:
        if len(nm) >= 2:
            if nm.lower() in low:
                return True
        elif len(nm) == 1 and "\u4e00" <= nm <= "\u9fff":
            masked = raw
            for bad in _SINGLE_NAME_FALSE_WORDS.get(nm, ()):
                masked = masked.replace(bad, " " * len(bad))
            if nm not in masked:
                continue
            pat_affix = (
                rf"(?:[{_SINGLE_NAME_PREFIX}]{re.escape(nm)}"
                rf"|{re.escape(nm)}{_SINGLE_NAME_SUFFIX})"
            )
            if re.search(pat_affix, masked):
                return True
            pat_iso = rf"(?<![{_CJK_CHAR}]){re.escape(nm)}(?![{_CJK_CHAR}])"
            if re.search(pat_iso, masked):
                return True
    return False


def is_benign_call_prefix(prefix: str, rest: str) -> bool:
    """判断单符号叫醒词（`#` `$` `%` `&` `^`）是否实际为常见非叫醒文本。

    典型误触：`#“复古”特效`、`#话题#`、`$100`、`^ ^`、`&amp;`、`%50`。
    """
    p = str(prefix or "")
    r = str(rest or "")
    if len(p) != 1 or p.isalnum():
        return False
    if not r or not r.strip():
        return True
    lead = r[0]
    if p == "#":
        # `#“复古”特效` / `#"tag"` / `#话题#` / `#123`（编号）
        if lead in ('"', "“", "‘", "「", "『", "#", " ", "\t"):
            return True
        if any(r.startswith(op) for op, _ in _PAIR_QUOTES):
            return True
        head_tok = r.split()[0]
        if len(head_tok) >= 2 and head_tok.endswith("#"):
            return True
        if re.match(r"^\d+(?:\s|$|[,，。.!！?？])", r):
            return True
    elif p == "$":
        # `$100` / `$ENV` / `$$`
        if lead.isdigit() or lead in ("$", "{", "(", " ", "\t"):
            return True
        if re.match(r"^[A-Z_][A-Z0-9_]*\b", r):
            return True
    elif p == "^":
        # `^ ^` / `^_^` / `^^` / `^2`（容忍 `^   正文` 作为叫醒词，仅把纯颜文字/幂次判为无害）
        if lead in ("^", "_") or lead.isdigit() or r.lstrip().startswith(("^", "_")):
            return True
    elif p == "%":
        if lead.isdigit() or lead in ("%", " ", "\t"):
            return True
    elif p == "&":
        if lead in ("&", " ", "\t") or re.match(r"^[a-zA-Z0-9#]+;", r):
            return True
    return False


class GroupInterjectCoordinator:
    """同群多 Bot 软插话协同器：同条消息互斥认领 + 跨 Bot 冷却防抢答/防轮流接力。"""

    def __init__(
        self,
        claims: dict[str, tuple[str, float]] | None = None,
        last_map: dict[str, tuple[str, float]] | None = None,
    ) -> None:
        self.claims = claims if claims is not None else {}
        self.last_map = last_map if last_map is not None else {}

    def _prune(self, now: float) -> None:
        if len(self.claims) > 256:
            cutoff = now - 180.0
            for k in [k for k, v in list(self.claims.items()) if float(v[1]) < cutoff]:
                self.claims.pop(k, None)

    def claim(
        self,
        group_id: str,
        msg_id: str,
        inst: str,
        *,
        named: bool = False,
        cooldown_sec: float = 20.0,
        now: float | None = None,
    ) -> bool:
        """尝试为 `inst` 认领群内 `msg_id` 的软唤醒机会。"""
        gid = str(group_id or "").strip()
        mid = str(msg_id or "").strip()
        me = str(inst or "").strip()
        if not gid or not me:
            return True
        ts = float(now if now is not None else time.time())
        self._prune(ts)
        if mid:
            ck = f"{gid}:{mid}"
            existing = self.claims.get(ck)
            if existing is not None:
                owner, ets = existing
                if owner != me and (ts - float(ets)) < 120.0:
                    return False
        if not named and cooldown_sec > 0:
            last = self.last_map.get(gid)
            if last is not None:
                l_inst, l_ts = last
                if l_inst != me and (ts - float(l_ts)) < float(cooldown_sec):
                    return False
        if mid:
            self.claims[f"{gid}:{mid}"] = (me, ts)
        self.last_map[gid] = (me, ts)
        return True

    def release(self, group_id: str, msg_id: str, inst: str) -> None:
        """判定 NOP / 静默跳过时释放本实例持有的认领与冷却占位。"""
        gid = str(group_id or "").strip()
        mid = str(msg_id or "").strip()
        me = str(inst or "").strip()
        if gid and mid:
            ck = f"{gid}:{mid}"
            cur = self.claims.get(ck)
            if cur is not None and cur[0] == me:
                self.claims.pop(ck, None)
        if gid:
            last = self.last_map.get(gid)
            if last is not None and last[0] == me:
                self.last_map.pop(gid, None)
