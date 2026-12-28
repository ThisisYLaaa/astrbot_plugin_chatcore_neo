# -*- coding: utf-8 -*-
"""会话级动态 NSFW 状态机（轻量驻留 + 完整规则动态按需展开）。

设计目的
--------
1. `system_prompt` 仅常驻约 1 KB 的轻量守卫 `nsfw/gate.md`，无论日常聊天还是
   亲密推进，前缀字节保持恒定，彻底保住 DeepSeek Prefix KV Cache。
2. 当本状态处于开启态（`active=True`）时，仅在每轮动态段（`extra_user_content_parts` +
   `mark_as_temp()`，不落盘、不进滚动历史）附带注入完整的《露骨内容规范》（`policy_*`）。
3. 三路入口可控开启/关闭：
   * 用户关键词触发开启，回复正文可续期。连续 5 轮双方无匹配后，第 6 次请求仍未命中则关闭；
   * LLM 工具 `nsfw_state(action="on"|"off"|"status")`；
   * 管理员 QQ 指令 `/nsfw` 与 `/ccn nsfw`。

本模块不 import 任何 `astrbot` 依赖，可脱离框架直接单测。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

# 请求时先计入本轮，回复命中时清零。第 6 次请求仍未命中则关闭。
IDLE_CLOSE_THRESHOLD = 5

EXPLICIT_KEYWORD_RE = re.compile(
    r"R18|18\+|NSFW|写黄文|写色情|写肉|肉文|小黄文|成人向|限制级|开车|"
    r"再露骨|更露骨|露骨点|L[3-5]\b|做爱|性交|插进来|插进去|抽送|内射|射精|"
    r"射里面|射进来|口交|口活|深喉|乳交|足交|指交|后入|骑乘|高潮|潮吹|"
    r"自慰|手淫|发情|调教|捆绑|束缚|露出|排卵期|中出|颜射|"
    r"脱内裤|脱光|脱下来|裙底|下面那个|好久没做|想做爱|操我|操你|干我|干你|肏|"
    r"小穴|穴口|肉穴|蜜穴|湿穴|花心|花唇|阴蒂|蒂珠|花蒂|阴唇|阴道|私处|"
    r"肉棒|鸡巴|龟头|精液|白浊|淫水|爱液|"
    r"奶头|乳头|乳尖|乳肉|揉胸|揉奶|舔乳|吸奶|喂奶|大胸|摸下面|抠|掰开|湿透",
    re.IGNORECASE,
)


# 回复中常见的叙事用词和规则名称不能单独续期。
_AMBIGUOUS_REPLY_HITS = frozenset({
    "露出", "抠", "湿透", "脱下来", "开车", "掰开", "花心", "高潮", "束缚",
    "调教", "捆绑", "后入", "骑乘", "下面那个", "nsfw", "r18", "18+", "l3", "l4", "l5",
})


# 日常常见误触搭配：匹配显式露骨词前先掩码掉，避免普通聊天误开 10KB NSFW 规则
_BENIGN_EXPLICIT_RE = re.compile(
    r"露出(?:了)?(?:笑容|微笑|笑|表情|神情|眼神|耳朵|尾巴|马脚|破绽|开心|惊讶|头|脸)"
    r"|(?:在|去|准备|学会|练习|帮我)?开车(?:上班|回家|出门|出去|回来|小心|兜风|旅游|去|接)"
    r"|开(?:个)?车(?:去|回|送)"
    r"|抠(?:图|细节|门|脚|字|出来|下来|掉|鼻子)"
    r"|(?:下雨|淋雨|淋得|雨|汗|出汗|浇得|水)[^。！？\n]{0,8}湿透"
    r"|湿透(?:的)?(?:衣服|外套|鞋|头发|伞)"
    r"|(?:外套|大衣|羽绒服|风衣|夹克|鞋|鞋子|袜子|帽子|口罩|眼镜|围巾|手套)[^。！？\n]{0,6}脱下来"
    r"|把(?:外套|大衣|羽绒服|风衣|夹克|鞋|鞋子|帽子|口罩|围巾|手套)脱下来"
    r"|(?:剧情|音乐|电影|动画|歌|曲子|气氛|比赛|演出)(?:的)?高潮"
    r"|掰开(?:橘子|橙子|面包|苹果|饼干|巧克力|核桃|石榴)"
    r"|(?:太|很|真|有点|挺)?花心(?:的|大萝卜|男|渣)?",
    re.IGNORECASE,
)


def match_explicit_keyword(text: str) -> str:
    """返回消息中命中的第一个明显露骨关键词；未命中返回空串。"""
    s = str(text or "").strip()
    if not s:
        return ""
    masked = _BENIGN_EXPLICIT_RE.sub(" ", s)
    m = EXPLICIT_KEYWORD_RE.search(masked)
    return m.group(0) if m else ""


def _default_record() -> dict[str, Any]:
    return {
        "active": False,
        "idle_turns": 0,
        "source": "",
        "reason": "",
        "updated_at": 0.0,
    }


def _normalize_record(raw: Any) -> dict[str, Any]:
    out = _default_record()
    if not isinstance(raw, dict):
        return out
    out["active"] = bool(raw.get("active", False))
    try:
        out["idle_turns"] = max(0, int(raw.get("idle_turns") or 0))
    except (TypeError, ValueError):
        out["idle_turns"] = 0
    out["source"] = str(raw.get("source") or "")
    out["reason"] = str(raw.get("reason") or "")
    try:
        out["updated_at"] = float(raw.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        out["updated_at"] = 0.0
    return out


class NsfwStateStore:
    """按 UMO 持久化的动态 NSFW 状态存储（原子写入）。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._data: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        self._data = {}
        try:
            if not self.path.is_file():
                return
            raw = self.path.read_text(encoding="utf-8").strip()
            if not raw:
                return
            obj = json.loads(raw)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    key = str(k or "").strip()
                    if key:
                        self._data[key] = _normalize_record(v)
        except Exception:
            self._data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(5):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def get(self, umo: str) -> dict[str, Any]:
        key = str(umo or "").strip()
        if not key or key not in self._data:
            return _default_record()
        return dict(self._data[key])

    def is_active(self, umo: str) -> bool:
        return bool(self.get(umo).get("active", False))

    def set_active(
        self,
        umo: str,
        active: bool,
        *,
        source: str = "manual",
        reason: str = "",
    ) -> dict[str, Any]:
        key = str(umo or "").strip()
        rec = {
            "active": bool(active),
            "idle_turns": 0,
            "source": str(source or "manual"),
            "reason": str(reason or ""),
            "updated_at": time.time(),
        }
        if key:
            self._data[key] = rec
            self.save()
        return dict(rec)

    def on_assistant_reply(self, umo: str, text: str) -> None:
        """仅用本轮回复正文续期，不能开启状态或撤销手动关闭。"""
        cur = self.get(umo)
        if not cur["active"] or not cur["idle_turns"]:
            return
        if any(m.group().lower() not in _AMBIGUOUS_REPLY_HITS
               for m in EXPLICIT_KEYWORD_RE.finditer(text or "")):
            self.set_active(umo, True, source="assistant", reason="回复正文命中露骨词")

    def on_user_turn(
        self,
        umo: str,
        text: str,
        *,
        allowed: bool,
        hold_active: bool = False,
    ) -> dict[str, Any]:
        """在收到真实用户轮次时更新状态并返回一个包含变动信息的快照。"""
        if not allowed:
            return {
                "active": False,
                "changed": "",
                "hit": "",
                "idle_turns": 0,
                "reason": "not_allowed",
            }
        key = str(umo or "").strip()
        cur = self.get(key)
        hit = match_explicit_keyword(text)
        if hit:
            was_active = bool(cur.get("active", False))
            rec = self.set_active(
                key,
                True,
                source="keyword",
                reason=f"命中露骨词:{hit}",
            )
            return {
                "active": True,
                "changed": "" if was_active else "opened",
                "hit": hit,
                "idle_turns": 0,
                "reason": rec["reason"],
            }

        if not cur.get("active", False):
            return {
                "active": False,
                "changed": "",
                "hit": "",
                "idle_turns": 0,
                "reason": "",
            }

        if hold_active:
            return {
                "active": True,
                "changed": "",
                "hit": "",
                "idle_turns": int(cur.get("idle_turns") or 0),
                "reason": "plot_active",
            }

        idle = int(cur.get("idle_turns") or 0) + 1
        if idle > IDLE_CLOSE_THRESHOLD:
            reason = f"连续{IDLE_CLOSE_THRESHOLD}轮双方无有效命中，本次请求仍未命中，自动关闭"
            self.set_active(key, False, source="auto_expire", reason=reason)
            return {
                "active": False,
                "changed": "closed",
                "hit": "",
                "idle_turns": 0,
                "reason": reason,
            }

        rec = {
            "active": True,
            "idle_turns": idle,
            "source": str(cur.get("source") or ""),
            "reason": str(cur.get("reason") or ""),
            "updated_at": time.time(),
        }
        if key:
            self._data[key] = rec
            self.save()
        return {
            "active": True,
            "changed": "",
            "hit": "",
            "idle_turns": idle,
            "reason": rec["reason"],
        }
