# -*- coding: utf-8 -*-
"""对外可选扩展接口（供其它插件读会话状态 / 上交上下文行）。

原则：**没有注册者时零行为**——ccn 的 prompt、日志、行为一个字都不变。
本模块不 import 任何外部插件，只被 ccn 自己调用。
"""

from __future__ import annotations

import logging
from typing import Callable

logger = logging.getLogger("astrbot")

EXT_BEGIN = "<!-- shengli:ext:begin -->"
EXT_END = "<!-- shengli:ext:end -->"
MAX_LINE_BYTES = 360
MAX_TOTAL_BYTES = 600


class ExtApi:
    """只读快照 + 上下文供应商注册表。"""

    def __init__(self, plugin):
        self._plugin = plugin
        # name -> (priority, placement, fn), placement in {"dynamic", "stable"}
        self._suppliers: dict[str, tuple[int, str, Callable[..., str]]] = {}

    # ---------------- 只读快照 ----------------

    def active_persona(self, umo: str) -> str:
        """返回该会话当前绑定的人格 id；拿不到返回空串。"""
        try:
            fn = getattr(self._plugin, "_persona_for", None)
            doc = fn(umo) if callable(fn) else None
            return str(getattr(doc, "id", "") or "").strip()
        except Exception:
            return ""

    def session_snapshot(self, umo: str) -> dict:
        """会话级 NSFW / 发言模式 / 当前人格（不含主动消息压制；最终值由 collect 时传入）。"""
        try:
            is_private = ":FriendMessage:" in umo
            mode, nsfw = self._plugin._resolve_session_params(umo, is_private)
            return {
                "umo": umo,
                "nsfw": bool(nsfw),
                "mode": int(mode),
                "is_private": bool(is_private),
                "persona": self.active_persona(umo),
            }
        except Exception:
            return {}

    # ---------------- 上下文供应商 ----------------

    def register_context_supplier(self, name: str, fn, priority: int = 0,
                                  *, placement: str = "dynamic") -> None:
        pl = "stable" if str(placement or "").strip().lower() == "stable" else "dynamic"
        self._suppliers[str(name)] = (int(priority), pl, fn)

    def unregister_context_supplier(self, name: str) -> None:
        self._suppliers.pop(str(name), None)

    def suppliers(self) -> list[str]:
        return list(self._suppliers)

    def collect_context_lines(self, umo: str, *, nsfw=None, mode=None,
                              placement: str | None = None) -> list[str]:
        out: list[str] = []
        total = 0
        want = str(placement).strip().lower() if placement is not None else None
        for name, (_, pl, fn) in sorted(self._suppliers.items(), key=lambda kv: -kv[1][0]):
            if want is not None and pl != want:
                continue
            try:
                text = fn(umo, nsfw=nsfw, mode=mode) or ""
            except Exception:
                logger.warning("[ccn-ext] supplier %s failed", name, exc_info=True)
                continue
            text = str(text).strip()
            if not text:
                continue
            data = text.encode("utf-8")[:MAX_LINE_BYTES]
            text = data.decode("utf-8", "ignore")
            size = len(text.encode("utf-8"))
            if total + size > MAX_TOTAL_BYTES:
                break
            total += size
            out.append(text)
        return out
