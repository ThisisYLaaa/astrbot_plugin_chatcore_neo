# -*- coding: utf-8 -*-
"""状态数值模型：好感度 / 淫乱度 / 恶堕值 / 情绪。

移植自旧 `lili_state` 的 `emotion_label` / `lewdness_label` /
`build_state_snapshot` / `update_state`，**判定阈值与增减量保持一致**，
否则用户会立刻察觉"好感度涨得不一样了"。
"""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Any

# ---- 标签阈值（与旧实现逐值一致）----

def emotion_label(val: int) -> str:
    if val >= 70:
        return "开心"
    if val >= 40:
        return "平静"
    if val >= 20:
        return "烦躁"
    return "低落"


def lewdness_label(val: int) -> str:
    if val >= 100:
        return "满"
    if val >= 67:
        return "高"
    if val >= 34:
        return "中"
    return "低"


def affection_desc(val: int) -> str:
    if val >= 90:
        return "非常高"
    if val >= 80:
        return "高"
    if val >= 50:
        return "中"
    return "低"


# ---- 关键词表 ----

POS_KW = ["喜欢", "可爱", "厉害", "好棒", "好牛", "牛逼", "夸", "好厉害",
          "好可爱", "贴贴", "抱抱", "想你了", "爱你", "喜欢你", "好喜欢"]
NEG_KW = ["傻逼", "傻子", "蠢货", "真蠢", "滚开", "滚蛋", "给我滚", "快滚",
          "烦死了", "讨厌", "恶心", "垃圾", "废物", "骂你", "烦人"]
EXPLICIT_KW = [
    "舔", "插进", "抽送", "高潮", "潮吹", "射精", "内射", "口交",
    "乳尖", "奶头", "小穴", "肉棒", "阴蒂", "淫水", "爱液", "脱光",
    "揉胸", "揉奶", "发情", "调教", "做爱", "性交", "湿滑", "紧致", "腿心",
]

_POS_NEGATION_RE = re.compile(r"(?:一点都不|毫不|才不|不|没|别)$")
_NEG_SINGLE_BOUNDARY_RE = re.compile(r"(?<![\u4e00-\u9fff])(?:滚|蠢)(?![\u4e00-\u9fff])")


def _has_pos_kw(text: str) -> bool:
    s = str(text or "")
    for kw in POS_KW:
        start = 0
        while True:
            idx = s.find(kw, start)
            if idx < 0:
                break
            prefix = s[max(0, idx - 4):idx]
            if not _POS_NEGATION_RE.search(prefix):
                return True
            start = idx + len(kw)
    return False


def _has_neg_kw(text: str) -> bool:
    s = str(text or "")
    if any(kw in s for kw in NEG_KW):
        return True
    return bool(_NEG_SINGLE_BOUNDARY_RE.search(s))


@dataclass
class MemberState:
    """一个 (会话, 人格, 用户) 三元组的状态。"""
    affection: int = 65
    lewdness: int = 20
    depravity: int = 0
    emotion: int = 100
    stutter_done: bool = False
    conversation_log: list[dict[str, Any]] = field(default_factory=list)
    inject: str = ""          # 来自 _inject_overrides 的额外注入提示

    # ------------------------------------------------------------ 序列化
    @classmethod
    def from_dict(cls, d: dict[str, Any] | None,
                  *, default_affection: int = 65,
                  default_lewdness: int = 20,
                  default_depravity: int = 0) -> "MemberState":
        d = d or {}
        return cls(
            affection=int(d.get("affection", default_affection)),
            lewdness=int(d.get("lewdness", default_lewdness)),
            depravity=int(d.get("depravity", default_depravity)),
            emotion=int(d.get("emotion", 100)),
            stutter_done=bool(d.get("stutter_done", False)),
            conversation_log=list(d.get("conversation_log") or []),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "affection": self.affection,
            "lewdness": self.lewdness,
            "depravity": self.depravity,
            "emotion": self.emotion,
            "stutter_done": self.stutter_done,
            "conversation_log": self.conversation_log,
        }

    # ------------------------------------------------------------ 视图
    @property
    def emotion_label(self) -> str:
        return emotion_label(self.emotion)

    @property
    def lewdness_label(self) -> str:
        return lewdness_label(self.lewdness)

    def snapshot(self) -> str:
        """旧实现的单行状态快照（格式逐字保持一致）。"""
        return (f"好感:{self.affection}({affection_desc(self.affection)}) "
                f"情绪:{self.emotion_label}({self.emotion}) "
                f"淫乱:{self.lewdness_label}({self.lewdness}) "
                f"恶堕:{self.depravity}")

    def dynamic_block(self) -> str:
        """注入给模型的动态状态段（L3）。"""
        lines = [
            f"- 好感度：{self.affection}/100"
            f"（{affection_desc(self.affection)}；≥80 可撒娇，≥90 有占有欲，≤30 冷淡）",
            f"- 情绪值：{self.emotion}/100 → 当前【情绪】={self.emotion_label}",
            f"- 淫乱度：{self.lewdness}/100 → {self.lewdness_label}",
            f"- 恶堕值：{self.depravity}/100",
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------ 更新
    def update(self, llm_response: str, user_msg: str, *,
               enable_affection: bool = True, enable_lewdness: bool = True,
               rng: random.Random | None = None) -> dict[str, int]:
        """按旧实现的关键词规则更新数值。返回增减量（便于记录/测试）。"""
        r = rng or random
        em = self.emotion
        lewd = self.lewdness
        delta = {"emotion": 0, "affection": 0, "lewdness": 0, "depravity": 0}

        has_pos = _has_pos_kw(user_msg)
        has_neg = _has_neg_kw(user_msg)
        if has_pos:
            self.emotion = min(100, em + 8)
            delta["emotion"] = self.emotion - em
        if has_neg:
            before = self.emotion
            self.emotion = max(0, before - 10)
            delta["emotion"] += self.emotion - before

        if enable_affection:
            if has_pos:
                before = self.affection
                self.affection = min(100, before + 3)
                delta["affection"] += self.affection - before
            if has_neg:
                before = self.affection
                self.affection = max(0, before - 3)
                delta["affection"] += self.affection - before

        if enable_lewdness:
            is_explicit = (len(llm_response) > 100
                           and any(kw in llm_response for kw in EXPLICIT_KW))
            if is_explicit and self.emotion >= 40:
                before = self.lewdness
                self.lewdness = min(100, lewd + r.randint(5, 15))
                delta["lewdness"] = self.lewdness - before
                before_d = self.depravity
                self.depravity = min(100, self.depravity + r.randint(5, 15))
                delta["depravity"] = self.depravity - before_d
            if emotion_label(self.emotion) == "开心":
                self.lewdness = max(self.lewdness, 30)
            if self.lewdness >= 100:
                self.lewdness = 0
                self.depravity = 0
        return delta

    # ------------------------------------------------------------ 日志
    def append_user(self, content: str, uid: str) -> None:
        self.conversation_log.append(
            {"role": "user", "user_id": uid, "content": content,
             "time": int(time.time())})

    def append_assistant(self, thought: str, content: str = "") -> bool:
        """`content` = 回复原文（截断留档）。

        此前只存 40 字 thought，判定器（`_recent_msgs`）看不到 bot 实际
        说过什么，剧情连贯性也无从回溯。原文截 800 字防止日志膨胀。

        **安全拒答不入账**（返回 False）：拒答原文会被 `inject` 当成
        「近期内心活动」再注入下一轮，等于把"我上次拒绝了"这条前例
        亲手喂回模型（2026-11-20 grok-4.7 实测的自我加固回路的一端）。
        拒答本来就不该留档 —— 它不是角色的记忆。
        """
        from ..output import is_safety_refusal
        if is_safety_refusal(content) or is_safety_refusal(thought):
            return False
        entry: dict[str, Any] = {"role": "assistant",
                                 "time": int(time.time()),
                                 "lili_thought": thought}
        text = (content or "").strip()
        if text:
            entry["content"] = text[:800]
        self.conversation_log.append(entry)
        return True

    def scrub_refusals(self) -> int:
        """把日志里已经沉积的"安全拒答"条目清掉，返回清掉的条数。

        旧版本会把拒答原样写进日志（`content` 与 `lili_thought` 都带着），
        而 `scrub` 只在 `StateStore.load()` 时跑一次 —— 醒来即干净，
        下一次落盘就把磁盘上的旧账一起抹掉。幂等。
        """
        from ..output import is_safety_refusal
        if not self.conversation_log:
            return 0
        kept = []
        dropped = 0
        for e in self.conversation_log:
            if not isinstance(e, dict):
                kept.append(e)
                continue
            text = " ".join(str(e.get(k) or "")
                            for k in ("content", "lili_thought",
                                      "state_snapshot"))
            if is_safety_refusal(text):
                dropped += 1
                continue
            kept.append(e)
        if dropped:
            self.conversation_log = kept
        return dropped

    def groom(self, max_count: int, timeout_secs: int) -> None:
        """按旧实现裁剪对话日志：保留最近 N 条 + 超时窗口内的全部。"""
        if max_count <= 0 or not self.conversation_log:
            return
        now = int(time.time())
        cutoff = now - timeout_secs
        recent = [e for e in self.conversation_log if e.get("time", 0) >= cutoff]
        expired = [e for e in self.conversation_log if e.get("time", 0) < cutoff]
        keep = list(recent)
        budget = max(0, max_count - len(recent))
        if expired and budget > 0:
            expired.sort(key=lambda e: e.get("time", 0))
            keep = expired[-budget:] + keep
        seen: set = set()
        deduped = []
        for e in keep:
            sig = (e.get("role", ""),
                   e.get("content", e.get("lili_thought", "")),
                   e.get("time", 0))
            if sig not in seen:
                seen.add(sig)
                deduped.append(e)
        deduped.sort(key=lambda e: e.get("time", 0))
        self.conversation_log = deduped


def build_thought(state: MemberState) -> str:
    """把状态折成一句"内心活动"（旧 `build_bot_thought` 的等价物）。"""
    em_thoughts = {
        "开心": "心情挺好的",
        "平静": "没什么特别的感觉",
        "烦躁": "有点烦",
        "低落": "不太想说话",
    }
    thought = em_thoughts.get(state.emotion_label, "还行")
    if state.affection >= 90:
        thought += "，觉得对方人很好"
    elif state.affection >= 80:
        thought += "，聊得挺舒服"
    elif state.affection <= 30:
        thought += "，不太想理这个人"
    if state.lewdness_label in ("满", "高"):
        thought += "，有点想做坏事"
    elif state.lewdness_label == "中":
        thought += "，脑子里偶尔飘过色色的念头"
    return thought
