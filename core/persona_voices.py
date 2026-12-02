# -*- coding: utf-8 -*-
"""人格音色：人格 id → TTS `voice_id`。

语义（2026-11-30 用户要求）
--------------------------
* 每个角色人格可以有自己的 TTS 音色（MiniMax 的 `voice_id`，例如克隆音色）；
* **没填 = 不发语音**：即使该会话打开了 `enable_tts`，只要当前生效人格没有
  音色，就只发文字 —— 不做任何"兜底音色"，因为那是别人格的声音，
  比没有更糟（用户明确要的就是这条）；
* 存储 `state/_persona_voices.json`，`{"<persona_id>": "<voice_id>"}`，
  与插件其余小映射表同构（`JsonMap`，改动即原子落盘）。

读取优先级（与记忆/人格同源）
----------------------------
会话 → `_persona_for(umo)` 得到当前人格 → 本表取 `voice_id`。
所以"某个会话切了人格"会自动换成那个人格的声音，不需要按会话单独配置。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .paths import STATE_DIR
from .sessionmap import JsonMap


class PersonaVoiceStore:
    """人格 → 音色 id。空值视为"没有音色"（调用方据此不发语音）。"""

    def __init__(self, path: Path | None = None) -> None:
        self.map = JsonMap(path or (STATE_DIR / "_persona_voices.json"))

    # ------------------------------------------------------------ 读
    def get(self, pid: str) -> str:
        """某人格的音色；没配过返回空串。"""
        key = str(pid or "").strip()
        if not key:
            return ""
        try:
            return str(self.map.get(key) or "").strip()
        except Exception:
            return ""

    def all(self) -> dict[str, str]:
        try:
            return {str(k): str(v or "").strip()
                    for k, v in self.map.items() if str(v or "").strip()}
        except Exception:
            return {}

    def has(self, pid: str) -> bool:
        return bool(self.get(pid))

    # ------------------------------------------------------------ 写
    def set(self, pid: str, voice: str) -> str:
        """写入（空串 = 清除）。返回最终值。"""
        key = str(pid or "").strip()
        val = str(voice or "").strip()
        if not key:
            raise ValueError("persona id 不能为空")
        if val:
            self.map.set(key, val)
        else:
            self.map.pop(key)
        return val

    def stats(self) -> dict:
        d = self.all()
        return {"personas": len(d), "path": str(self.map.path)}
