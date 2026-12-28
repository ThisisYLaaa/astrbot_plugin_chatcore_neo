# -*- coding: utf-8 -*-
"""同群 Bot 间自然互聊小剧场（Bot-to-Bot Peer Banter）。

设计纪律
--------
1. 纯 stdlib + `core.proactive` 时间工具，**零 `astrbot` 顶层导入**，可脱离框架单测。
2. 纯情绪（`emotion`）+ 随机数驱动，**零额外轻量 LLM 调用**。
3. **严禁**依赖 OneBot 回显触发；由 `main.py` 在 `on_llm_response` 内做进程内
   延迟交接（`synthesize_event(..., source="banter")` + `reenter_pipeline`），
   正常 OneBot 兄弟 bot 回显继续被 `_is_peer_bot_sender` 拦截，从结构上杜绝回声死循环。
4. 任何真人群友发言立刻递增 `human_seq`、取消待发定时器并结束当前小剧场，人类优先。
"""
from __future__ import annotations

import json
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .proactive import in_quiet_hours, parse_quiet_hours

DEFAULTS: dict[str, Any] = {
    "enabled_default": False,       # 严格按群 Opt-in，未登记群默认关闭
    "min_rounds": 2,
    "max_rounds": 5,
    "cameo_prob": 0.25,
    "cooldown_min": 40,
    "daily_cap": 10,
    "quiet_hours": "02:00-07:00",
    "delay_min_sec": 4.0,
    "delay_max_sec": 9.0,
    "proactive_banter_prob": 0.35,
    "chime_in_prob": 0.15,
    "min_emotion": 50,
    "turn_timeout_sec": 90.0,
}

_META_PREFIX_RE = re.compile(r"^(?:角色设定|人物设定|人设|扮演|你是)[：:\s]*")


@dataclass
class BanterPeer:
    inst: str
    umo: str
    persona_id: str
    display_name: str
    aliases: tuple[str, ...] = ()
    world: str = ""
    brief: str = ""
    emotion: int = 70


@dataclass
class BanterSession:
    session_id: str
    group_id: str
    round_idx: int
    max_rounds: int
    source: str                      # "proactive" | "chime_in" | "manual"
    participants: list[str] = field(default_factory=list)
    current_speaker: str = ""
    target_inst: str = ""
    last_speaker: str = ""
    topic: str = ""
    started_ts: float = 0.0
    last_activity_ts: float = 0.0
    human_seq: int = 0
    pending_task: Any = None


@dataclass
class BanterTurnPlan:
    session_id: str
    group_id: str
    speaker: BanterPeer
    partner: BanterPeer
    round_idx: int
    max_rounds: int
    is_opening: bool
    is_cameo: bool
    topic: str
    prompt_text: str
    banter_block: str
    delay_sec: float


def persona_brief(doc: Any, max_chars: int = 80) -> str:
    """从 PersonaDoc 提取简短角色摘要（注意：PersonaDoc 没有 `.description` 属性）。"""
    if doc is None:
        return ""
    raw = ""
    fm = getattr(doc, "skill_frontmatter", None)
    if isinstance(fm, dict):
        raw = str(fm.get("description") or "").strip()
    if not raw:
        lore = getattr(doc, "lore", None)
        raw = str(getattr(lore, "origin", "") or getattr(lore, "motivation", "") or "").strip()
    if not raw:
        raw = str(getattr(doc, "world", "") or "").strip()
    if not raw:
        return ""
    s = re.sub(r"\s+", " ", raw).strip()
    s = _META_PREFIX_RE.sub("", s).strip()
    if max_chars > 0 and len(s) > max_chars:
        s = s[: max(1, max_chars - 1)].rstrip("，。；、,.; ") + "…"
    return s


def mood_factor(emotion: int, min_emotion: int = 50) -> float:
    """情绪倍率：低于门槛返回 0.0；否则在 [0.75, 1.25] 间线性缩放（70 → 1.0）。"""
    try:
        e = max(0, min(100, int(emotion)))
    except Exception:
        e = 70
    try:
        me = max(0, min(100, int(min_emotion)))
    except Exception:
        me = 50
    if e < me:
        return 0.0
    if me >= 70:
        span = max(1, 100 - me)
        val = 1.0 + (e - me) * (0.25 / span)
    elif e <= 70:
        span = max(1, 70 - me)
        val = 0.75 + (e - me) * (0.25 / span)
    else:
        val = 1.0 + (e - 70) * (0.25 / 30.0)
    return max(0.75, min(1.25, val))


def build_banter_open_prompt(partner_name: str, topic: str = "") -> str:
    """开场轮的自然情境文本（不使用 `[系统]` 方括号）。"""
    p = (partner_name or "对方").strip()
    t = (topic or "").strip()
    if t:
        return f"群里这会儿正好安静，顺口找同群的{p}聊聊「{t}」。"
    return f"群里这会儿正好安静，顺口找同群的{p}搭句话聊两句日常。"


def build_banter_reply_prompt(speaker_name: str, reply_text: str) -> str:
    """下一位 Bot 收到的上一位发言文本。"""
    sp = (speaker_name or "对方").strip()
    txt = (reply_text or "").strip()[:360]
    return f"{sp}：{txt}"


def build_banter_dynamic_block(
    *,
    peer_name: str,
    peer_brief: str = "",
    round_idx: int,
    max_rounds: int,
    is_opening: bool = False,
    is_cameo: bool = False,
    topic: str = "",
) -> str:
    """构建 `# 群聊日常串门` 动态段（只进 `extra_user_content_parts`，不动 system_prompt）。"""
    p = (peer_name or "群里熟人").strip()
    b = (peer_brief or "").strip()
    who = f"{p}（{b}）" if b else p
    lines = ["# 群聊日常串门"]
    if is_opening:
        t_part = f"可以顺口聊聊「{topic.strip()}」" if (topic or "").strip() else "随便找个贴合你自己的日常话头"
        lines.append(
            f"群里这会儿安静下来了，同群的熟人角色 {who} 也在群里。"
            f"{t_part}，用你自己平时的语气自然搭话，一两句短话就行。"
        )
        lines.append("对方是同群熟人（普通群友档位，不是你的专属特权对象），直接叫对方名字或外号就好。")
    elif is_cameo:
        lines.append(
            f"同群的 {who} 和群里的姐妹们正在闲聊，你刚好路过看见了，"
            "顺嘴插一句俏皮、接梗或打趣的话凑凑热闹，一两句短话即可。"
        )
        lines.append("对方是同群熟人（普通群友档位，不是你的专属特权对象），保持轻快群聊节奏。")
    else:
        lines.append(
            f"刚才说话的是同群熟人角色 {who}，对方是同群熟人（普通群友档位，不是你的专属特权对象）。"
            "顺着对方的话自然接茬、吐槽或聊两句日常，用一两句轻快短话保持群聊氛围。"
        )
    if not is_opening and round_idx >= max_rounds:
        lines.append(
            "这一句是这轮闲聊的收尾：顺着对方的话给个俏皮回应、吐槽或句号就好，留点余味，自然收住话题即可。"
        )
    lines.append("若此刻确实没什么想接的，只输出 [[NOP]] 即可。")
    return "\n".join(lines)


def match_peer_token(token: str, peers: list[BanterPeer]) -> BanterPeer | None:
    """按 inst / persona_id / display_name / aliases 匹配在群 Bot。"""
    tok = (token or "").strip().lower()
    if not tok or not peers:
        return None
    # 1) 精确匹配
    for p in peers:
        keys = [p.inst, p.persona_id, p.display_name, *p.aliases]
        if any((k or "").strip().lower() == tok for k in keys):
            return p
    # 2) 唯一子串匹配
    hits: list[BanterPeer] = []
    for p in peers:
        keys = [p.display_name, *p.aliases, p.inst]
        if any(tok in (k or "").strip().lower() for k in keys if (k or "").strip()):
            hits.append(p)
    return hits[0] if len(hits) == 1 else None


def parse_manual_banter_args(
    tokens: list[str], peers: list[BanterPeer]
) -> tuple[BanterPeer | None, BanterPeer | None, str]:
    """解析 `/ccn banter [角色A] [角色B] [话题...]`。

    从前向后最多贪心匹配 2 个不同角色；如果第 1 个词没匹配到任何角色，
    则两个角色都留空（随机挑），全部参数拼成话题。
    """
    clean = [str(t or "").strip() for t in tokens if str(t or "").strip()]
    if not clean:
        return None, None, ""
    first = match_peer_token(clean[0], peers)
    if first is None:
        return None, None, " ".join(clean)
    idx = 1
    second: BanterPeer | None = None
    if len(clean) >= 2:
        cand = match_peer_token(clean[1], peers)
        if cand is not None and cand.inst != first.inst:
            second = cand
            idx = 2
    topic = " ".join(clean[idx:]).strip()
    return first, second, topic


class BanterManager:
    """管理所有群的串门配置、冷却、每日上限、人类打断与当前小剧场状态。"""

    def __init__(
        self,
        settings_path: Path | None = None,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self.settings_path = Path(settings_path) if settings_path is not None else None
        self._rng = rng or random.Random()
        self._defaults: dict[str, Any] = dict(DEFAULTS)
        self._groups: dict[str, dict[str, Any]] = {}
        self._last_mtime: float | None = None

        self._active: dict[str, BanterSession] = {}
        self._last_ended: dict[str, float] = {}
        self._daily: dict[str, tuple[str, int]] = {}
        self._human_seq: dict[str, int] = {}
        self._cmd_claims: dict[tuple[str, str, str], float] = {}
        self._stats: dict[str, int] = {
            "started": 0,
            "proactive_started": 0,
            "chime_started": 0,
            "manual_started": 0,
            "turns": 0,
            "cameos": 0,
            "completed": 0,
            "human_interrupted": 0,
            "nop_ended": 0,
            "timeout_expired": 0,
        }
        self.load(force=True)

    # ------------------------------------------------------------ 配置读写
    def load(self, *, force: bool = False) -> None:
        if self.settings_path is None:
            return
        try:
            st = self.settings_path.stat()
            mt = float(st.st_mtime)
        except FileNotFoundError:
            self._last_mtime = None
            return
        except Exception:
            return
        if not force and self._last_mtime is not None and mt == self._last_mtime:
            return
        try:
            raw = self.settings_path.read_text(encoding="utf-8-sig").strip()
            data = json.loads(raw) if raw else {}
        except Exception:
            return
        if not isinstance(data, dict):
            return
        merged_def = dict(DEFAULTS)
        raw_def = data.get("defaults")
        if isinstance(raw_def, dict):
            merged_def.update(raw_def)
        groups: dict[str, dict[str, Any]] = {}
        raw_groups = data.get("groups")
        if isinstance(raw_groups, dict):
            for gid, ov in raw_groups.items():
                if isinstance(ov, dict):
                    groups[str(gid).strip()] = dict(ov)
        self._defaults = merged_def
        self._groups = groups
        self._last_mtime = mt

    def save(self) -> None:
        if self.settings_path is None:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "defaults": dict(self._defaults),
            "groups": {k: dict(v) for k, v in self._groups.items()},
        }
        tmp = self.settings_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)
        try:
            self._last_mtime = float(self.settings_path.stat().st_mtime)
        except Exception:
            pass

    def policy_for(self, group_id: str) -> dict[str, Any]:
        self.load()
        gid = str(group_id or "").strip()
        pol = dict(self._defaults)
        ov = self._groups.get(gid)
        if isinstance(ov, dict):
            pol.update(ov)
        return pol

    def is_enabled(self, group_id: str) -> bool:
        self.load()
        gid = str(group_id or "").strip()
        ov = self._groups.get(gid)
        if isinstance(ov, dict) and "enabled" in ov:
            return bool(ov["enabled"])
        return bool(self._defaults.get("enabled_default", False))

    def set_group_enabled(self, group_id: str, enabled: bool) -> None:
        self.load()
        gid = str(group_id or "").strip()
        if not gid:
            return
        ov = dict(self._groups.get(gid) or {})
        ov["enabled"] = bool(enabled)
        self._groups[gid] = ov
        self.save()
        if not enabled:
            self.abort_session(gid, reason="disabled")

    # ------------------------------------------------------------ 命令去重
    def claim_command(
        self,
        group_id: str,
        sender_id: str,
        raw_cmd: str,
        *,
        now: float | None = None,
        window_sec: float = 3.0,
    ) -> bool:
        """同群多 Bot 同时收到 `/ccn banter` 时，仅允许第一个实例执行并回复。"""
        ts = float(time.time() if now is None else now)
        cutoff = ts - max(0.5, float(window_sec))
        for k in [k for k, v in self._cmd_claims.items() if v < cutoff]:
            self._cmd_claims.pop(k, None)
        key = (str(group_id or "").strip(), str(sender_id or "").strip(), (raw_cmd or "").strip())
        if key in self._cmd_claims:
            return False
        self._cmd_claims[key] = ts
        return True

    # ------------------------------------------------------------ 内部工具
    @staticmethod
    def _today_key(now: float, now_dt: datetime | None = None) -> str:
        dt = now_dt if now_dt is not None else datetime.fromtimestamp(now)
        return dt.strftime("%Y-%m-%d")

    def _daily_count(self, group_id: str, now: float, now_dt: datetime | None = None) -> int:
        today = self._today_key(now, now_dt)
        rec = self._daily.get(group_id)
        if not rec or rec[0] != today:
            return 0
        return int(rec[1])

    def _inc_daily(self, group_id: str, now: float, now_dt: datetime | None = None) -> int:
        today = self._today_key(now, now_dt)
        cnt = self._daily_count(group_id, now, now_dt) + 1
        self._daily[group_id] = (today, cnt)
        return cnt

    @staticmethod
    def _cancel_task(task: Any) -> None:
        if task is None:
            return
        try:
            done_fn = getattr(task, "done", None)
            cancel_fn = getattr(task, "cancel", None)
            if callable(cancel_fn) and (not callable(done_fn) or not done_fn()):
                cancel_fn()
        except Exception:
            pass

    def _expire_if_stale(self, group_id: str, now: float) -> None:
        sess = self._active.get(group_id)
        if sess is None:
            return
        pol = self.policy_for(group_id)
        timeout = max(10.0, float(pol.get("turn_timeout_sec", 90.0) or 90.0))
        if (now - sess.last_activity_ts) > timeout:
            self._cancel_task(sess.pending_task)
            self._active.pop(group_id, None)
            self._last_ended[group_id] = now
            self._stats["timeout_expired"] += 1

    def _filter_allowed_peers(self, group_id: str, peers: list[BanterPeer]) -> list[BanterPeer]:
        pol = self.policy_for(group_id)
        allow = pol.get("instances")
        if isinstance(allow, (list, tuple)) and allow:
            allow_set = {str(x).strip() for x in allow if str(x).strip()}
            return [p for p in peers if p.inst in allow_set]
        return list(peers)

    def _round_bounds(self, pol: dict[str, Any]) -> tuple[int, int]:
        try:
            lo = max(2, int(pol.get("min_rounds", 2) or 2))
        except Exception:
            lo = 2
        try:
            hi = max(lo, int(pol.get("max_rounds", 5) or 5))
        except Exception:
            hi = max(lo, 5)
        return lo, hi

    def _delay_range(self, pol: dict[str, Any]) -> tuple[float, float]:
        try:
            lo = max(0.0, float(pol.get("delay_min_sec", 4.0)))
        except Exception:
            lo = 4.0
        try:
            hi = max(lo, float(pol.get("delay_max_sec", 9.0)))
        except Exception:
            hi = max(lo, 9.0)
        return lo, hi

    def _weighted_pick(
        self,
        candidates: list[BanterPeer],
        min_emotion: int,
        *,
        ignore_mood: bool = False,
    ) -> BanterPeer | None:
        if not candidates:
            return None
        if ignore_mood:
            return self._rng.choice(candidates)
        weighted = [(p, mood_factor(p.emotion, min_emotion)) for p in candidates]
        weighted = [(p, w) for p, w in weighted if w > 0.0]
        if not weighted:
            return None
        total = sum(w for _, w in weighted)
        pick = self._rng.uniform(0.0, total)
        acc = 0.0
        for p, w in weighted:
            acc += w
            if pick <= acc:
                return p
        return weighted[-1][0]

    # ------------------------------------------------------------ 状态查询与打断
    def get_session(self, group_id: str, *, now: float | None = None) -> BanterSession | None:
        gid = str(group_id or "").strip()
        ts = float(time.time() if now is None else now)
        self._expire_if_stale(gid, ts)
        return self._active.get(gid)

    def is_active(self, group_id: str, *, now: float | None = None) -> bool:
        return self.get_session(group_id, now=now) is not None

    def human_seq(self, group_id: str) -> int:
        return int(self._human_seq.get(str(group_id or "").strip(), 0))

    def note_human_message(self, group_id: str, *, now: float | None = None) -> bool:
        """真人群友发言：递增序号；若有进行中/待发小剧场则立刻中止让位。"""
        gid = str(group_id or "").strip()
        if not gid:
            return False
        ts = float(time.time() if now is None else now)
        self._human_seq[gid] = self._human_seq.get(gid, 0) + 1
        sess = self._active.pop(gid, None)
        if sess is None:
            return False
        self._cancel_task(sess.pending_task)
        self._last_ended[gid] = ts
        self._stats["human_interrupted"] += 1
        return True

    def can_start(
        self,
        group_id: str,
        *,
        now: float | None = None,
        now_dt: datetime | None = None,
        force: bool = False,
    ) -> tuple[bool, str]:
        gid = str(group_id or "").strip()
        if not gid:
            return False, "no_group"
        ts = float(time.time() if now is None else now)
        dt = now_dt if now_dt is not None else datetime.fromtimestamp(ts)
        self._expire_if_stale(gid, ts)
        if gid in self._active:
            return False, "active"
        if force:
            return True, "ok"
        if not self.is_enabled(gid):
            return False, "disabled"
        pol = self.policy_for(gid)
        win = parse_quiet_hours(str(pol.get("quiet_hours") or ""))
        if in_quiet_hours(dt, win):
            return False, "quiet_hours"
        cd_sec = max(0.0, float(pol.get("cooldown_min", 40) or 0) * 60.0)
        last_end = float(self._last_ended.get(gid, 0.0) or 0.0)
        if last_end > 0.0 and (ts - last_end) < cd_sec:
            rem = int(cd_sec - (ts - last_end))
            return False, f"cooldown:{rem}s"
        cap = int(pol.get("daily_cap", 10) or 0)
        if cap > 0:
            cnt = self._daily_count(gid, ts, dt)
            if cnt >= cap:
                return False, f"daily_cap:{cnt}/{cap}"
        return True, "ok"

    # ------------------------------------------------------------ 触发入口
    def try_start_proactive(
        self,
        group_id: str,
        initiator_inst: str,
        peers: list[BanterPeer],
        *,
        now: float | None = None,
        now_dt: datetime | None = None,
    ) -> BanterTurnPlan | None:
        gid = str(group_id or "").strip()
        ts = float(time.time() if now is None else now)
        dt = now_dt if now_dt is not None else datetime.fromtimestamp(ts)
        ok, _ = self.can_start(gid, now=ts, now_dt=dt)
        if not ok:
            return None
        allowed = self._filter_allowed_peers(gid, peers)
        if len(allowed) < 2:
            return None
        initiator = next((p for p in allowed if p.inst == initiator_inst), None)
        if initiator is None:
            return None
        pol = self.policy_for(gid)
        min_emo = int(pol.get("min_emotion", 50) or 0)
        mf = mood_factor(initiator.emotion, min_emo)
        if mf <= 0.0:
            return None
        base_prob = float(pol.get("proactive_banter_prob", 0.35) or 0.0)
        if base_prob <= 0.0:
            return None
        if self._rng.random() >= min(0.95, base_prob * mf):
            return None
        others = [p for p in allowed if p.inst != initiator_inst]
        partner = self._weighted_pick(others, min_emo)
        if partner is None:
            return None
        min_r, max_r = self._round_bounds(pol)
        total_rounds = self._rng.randint(min_r, max_r)
        sid = uuid.uuid4().hex[:10]
        sess = BanterSession(
            session_id=sid,
            group_id=gid,
            round_idx=1,
            max_rounds=total_rounds,
            source="proactive",
            participants=[initiator.inst, partner.inst],
            current_speaker=initiator.inst,
            target_inst=partner.inst,
            last_speaker="",
            topic="",
            started_ts=ts,
            last_activity_ts=ts,
            human_seq=self.human_seq(gid),
        )
        self._active[gid] = sess
        self._inc_daily(gid, ts, dt)
        self._stats["started"] += 1
        self._stats["proactive_started"] += 1
        self._stats["turns"] += 1
        return BanterTurnPlan(
            session_id=sid,
            group_id=gid,
            speaker=initiator,
            partner=partner,
            round_idx=1,
            max_rounds=total_rounds,
            is_opening=True,
            is_cameo=False,
            topic="",
            prompt_text=build_banter_open_prompt(partner.display_name),
            banter_block=build_banter_dynamic_block(
                peer_name=partner.display_name,
                peer_brief=partner.brief,
                round_idx=1,
                max_rounds=total_rounds,
                is_opening=True,
                is_cameo=False,
            ),
            delay_sec=0.0,
        )

    def try_start_chime_in(
        self,
        group_id: str,
        speaker_inst: str,
        reply_text: str,
        peers: list[BanterPeer],
        *,
        now: float | None = None,
        now_dt: datetime | None = None,
    ) -> BanterTurnPlan | None:
        gid = str(group_id or "").strip()
        if not (reply_text or "").strip():
            return None
        ts = float(time.time() if now is None else now)
        dt = now_dt if now_dt is not None else datetime.fromtimestamp(ts)
        ok, _ = self.can_start(gid, now=ts, now_dt=dt)
        if not ok:
            return None
        allowed = self._filter_allowed_peers(gid, peers)
        if len(allowed) < 2:
            return None
        speaker = next((p for p in allowed if p.inst == speaker_inst), None)
        if speaker is None:
            return None
        pol = self.policy_for(gid)
        min_emo = int(pol.get("min_emotion", 50) or 0)
        eligible = [
            p for p in allowed
            if p.inst != speaker_inst and mood_factor(p.emotion, min_emo) > 0.0
        ]
        if not eligible:
            return None
        base_prob = float(pol.get("chime_in_prob", 0.15) or 0.0)
        if base_prob <= 0.0:
            return None
        best_mf = max(mood_factor(p.emotion, min_emo) for p in eligible)
        if self._rng.random() >= min(0.95, base_prob * best_mf):
            return None
        responder = self._weighted_pick(eligible, min_emo)
        if responder is None:
            return None
        min_r, max_r = self._round_bounds(pol)
        total_rounds = self._rng.randint(min_r, max_r)
        d_lo, d_hi = self._delay_range(pol)
        delay = self._rng.uniform(d_lo, d_hi)
        sid = uuid.uuid4().hex[:10]
        sess = BanterSession(
            session_id=sid,
            group_id=gid,
            round_idx=1,
            max_rounds=total_rounds,
            source="chime_in",
            participants=[speaker_inst, responder.inst],
            current_speaker=responder.inst,
            target_inst=speaker_inst,
            last_speaker=speaker_inst,
            topic="",
            started_ts=ts,
            last_activity_ts=ts,
            human_seq=self.human_seq(gid),
        )
        self._active[gid] = sess
        self._inc_daily(gid, ts, dt)
        self._stats["started"] += 1
        self._stats["chime_started"] += 1
        self._stats["turns"] += 1
        return BanterTurnPlan(
            session_id=sid,
            group_id=gid,
            speaker=responder,
            partner=speaker,
            round_idx=1,
            max_rounds=total_rounds,
            is_opening=False,
            is_cameo=False,
            topic="",
            prompt_text=build_banter_reply_prompt(speaker.display_name, reply_text),
            banter_block=build_banter_dynamic_block(
                peer_name=speaker.display_name,
                peer_brief=speaker.brief,
                round_idx=1,
                max_rounds=total_rounds,
                is_opening=False,
                is_cameo=False,
            ),
            delay_sec=delay,
        )

    def start_manual(
        self,
        group_id: str,
        peers: list[BanterPeer],
        *,
        first: BanterPeer | None = None,
        second: BanterPeer | None = None,
        topic: str = "",
        now: float | None = None,
    ) -> tuple[BanterTurnPlan | None, str]:
        gid = str(group_id or "").strip()
        ts = float(time.time() if now is None else now)
        ok, reason = self.can_start(gid, now=ts, force=True)
        if not ok:
            return None, reason
        if len(peers) < 2:
            return None, "insufficient_peers"
        if first is None and second is None:
            pair = self._rng.sample(peers, 2)
            first, second = pair[0], pair[1]
        elif first is not None and second is None:
            pool = [p for p in peers if p.inst != first.inst]
            if not pool:
                return None, "insufficient_peers"
            second = self._rng.choice(pool)
        elif first is None and second is not None:
            pool = [p for p in peers if p.inst != second.inst]
            if not pool:
                return None, "insufficient_peers"
            first = self._rng.choice(pool)
        elif first.inst == second.inst:
            return None, "same_peer"
        pol = self.policy_for(gid)
        min_r, max_r = self._round_bounds(pol)
        total_rounds = self._rng.randint(min_r, max_r)
        sid = uuid.uuid4().hex[:10]
        clean_topic = (topic or "").strip()
        sess = BanterSession(
            session_id=sid,
            group_id=gid,
            round_idx=1,
            max_rounds=total_rounds,
            source="manual",
            participants=[first.inst, second.inst],
            current_speaker=first.inst,
            target_inst=second.inst,
            last_speaker="",
            topic=clean_topic,
            started_ts=ts,
            last_activity_ts=ts,
            human_seq=self.human_seq(gid),
        )
        self._active[gid] = sess
        self._stats["started"] += 1
        self._stats["manual_started"] += 1
        self._stats["turns"] += 1
        return (
            BanterTurnPlan(
                session_id=sid,
                group_id=gid,
                speaker=first,
                partner=second,
                round_idx=1,
                max_rounds=total_rounds,
                is_opening=True,
                is_cameo=False,
                topic=clean_topic,
                prompt_text=build_banter_open_prompt(second.display_name, clean_topic),
                banter_block=build_banter_dynamic_block(
                    peer_name=second.display_name,
                    peer_brief=second.brief,
                    round_idx=1,
                    max_rounds=total_rounds,
                    is_opening=True,
                    is_cameo=False,
                    topic=clean_topic,
                ),
                delay_sec=1.5,
            ),
            "ok",
        )

    # ------------------------------------------------------------ 回合推进与结束
    def on_turn_completed(
        self,
        group_id: str,
        session_id: str,
        speaker_inst: str,
        reply_text: str,
        peers: list[BanterPeer],
        *,
        now: float | None = None,
    ) -> BanterTurnPlan | None:
        gid = str(group_id or "").strip()
        ts = float(time.time() if now is None else now)
        sess = self._active.get(gid)
        if sess is None or sess.session_id != session_id:
            return None
        if sess.human_seq != self.human_seq(gid):
            self.finish_session(gid, session_id=session_id, reason="human_interrupted", now=ts)
            return None
        if sess.round_idx >= sess.max_rounds:
            self.finish_session(gid, session_id=session_id, reason="completed", now=ts)
            return None

        peer_map = {p.inst: p for p in peers}
        speaker_peer = peer_map.get(speaker_inst)
        if speaker_peer is None:
            self.finish_session(gid, session_id=session_id, reason="speaker_missing", now=ts)
            return None

        pol = self.policy_for(gid)
        min_emo = int(pol.get("min_emotion", 50) or 0)
        cameo_prob = max(0.0, min(1.0, float(pol.get("cameo_prob", 0.25) or 0.0)))
        allowed = (
            list(peers)
            if sess.source == "manual"
            else self._filter_allowed_peers(gid, peers)
        )
        allowed_map = {p.inst: p for p in allowed}
        ignore_mood = (sess.source == "manual")

        next_round = sess.round_idx + 1
        next_speaker: BanterPeer | None = None
        is_cameo = False

        # 开场第 2 轮保证被搭话的对象先回应
        if next_round == 2 and sess.source in ("proactive", "manual") and sess.target_inst != speaker_inst:
            cand = allowed_map.get(sess.target_inst) or peer_map.get(sess.target_inst)
            if cand is not None:
                next_speaker = cand

        if next_speaker is None:
            others_outside = [
                p for p in allowed
                if p.inst not in sess.participants and p.inst != speaker_inst
            ]
            if others_outside and self._rng.random() < cameo_prob:
                picked = self._weighted_pick(others_outside, min_emo, ignore_mood=ignore_mood)
                if picked is not None:
                    next_speaker = picked
                    is_cameo = True
                    sess.participants.append(picked.inst)
                    self._stats["cameos"] += 1

        if next_speaker is None:
            # 优先挑最近开口过的另一位参与者（不是当前 speaker）
            part_cands = [
                allowed_map[iid]
                for iid in reversed(sess.participants)
                if iid != speaker_inst and iid in allowed_map
            ]
            if part_cands:
                next_speaker = part_cands[0]
            else:
                fallback = [p for p in allowed if p.inst != speaker_inst]
                next_speaker = self._weighted_pick(fallback, min_emo, ignore_mood=ignore_mood)

        if next_speaker is None:
            self.finish_session(gid, session_id=session_id, reason="no_next_peer", now=ts)
            return None

        sess.round_idx = next_round
        sess.last_speaker = speaker_inst
        sess.current_speaker = next_speaker.inst
        sess.target_inst = speaker_inst
        sess.last_activity_ts = ts
        sess.pending_task = None
        self._stats["turns"] += 1

        d_lo, d_hi = self._delay_range(pol)
        delay = self._rng.uniform(d_lo, d_hi)
        return BanterTurnPlan(
            session_id=sess.session_id,
            group_id=gid,
            speaker=next_speaker,
            partner=speaker_peer,
            round_idx=next_round,
            max_rounds=sess.max_rounds,
            is_opening=False,
            is_cameo=is_cameo,
            topic=sess.topic,
            prompt_text=build_banter_reply_prompt(speaker_peer.display_name, reply_text),
            banter_block=build_banter_dynamic_block(
                peer_name=speaker_peer.display_name,
                peer_brief=speaker_peer.brief,
                round_idx=next_round,
                max_rounds=sess.max_rounds,
                is_opening=False,
                is_cameo=is_cameo,
                topic=sess.topic,
            ),
            delay_sec=delay,
        )

    def set_pending_task(self, group_id: str, session_id: str, task: Any) -> None:
        sess = self._active.get(str(group_id or "").strip())
        if sess is not None and sess.session_id == session_id:
            sess.pending_task = task

    def finish_session(
        self,
        group_id: str,
        *,
        session_id: str = "",
        reason: str = "completed",
        start_cooldown: bool = True,
        now: float | None = None,
    ) -> bool:
        gid = str(group_id or "").strip()
        ts = float(time.time() if now is None else now)
        sess = self._active.get(gid)
        if sess is None:
            return False
        if session_id and sess.session_id != session_id:
            return False
        self._cancel_task(sess.pending_task)
        self._active.pop(gid, None)
        if start_cooldown:
            self._last_ended[gid] = ts
        if reason == "completed":
            self._stats["completed"] += 1
        elif reason == "nop":
            self._stats["nop_ended"] += 1
        elif reason == "human_interrupted":
            self._stats["human_interrupted"] += 1
        return True

    def abort_session(
        self,
        group_id: str,
        *,
        reason: str = "manual_stop",
        now: float | None = None,
    ) -> bool:
        return self.finish_session(
            group_id, reason=reason, start_cooldown=False, now=now
        )

    def stop_all(self) -> None:
        for gid in list(self._active.keys()):
            sess = self._active.pop(gid, None)
            if sess is not None:
                self._cancel_task(sess.pending_task)

    def status_for_group(
        self,
        group_id: str,
        peers: list[BanterPeer],
        *,
        now: float | None = None,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        gid = str(group_id or "").strip()
        ts = float(time.time() if now is None else now)
        dt = now_dt if now_dt is not None else datetime.fromtimestamp(ts)
        self._expire_if_stale(gid, ts)
        pol = self.policy_for(gid)
        sess = self._active.get(gid)
        cd_sec = max(0.0, float(pol.get("cooldown_min", 40) or 0) * 60.0)
        last_end = float(self._last_ended.get(gid, 0.0) or 0.0)
        rem_cd = max(0, int(cd_sec - (ts - last_end))) if last_end > 0.0 else 0
        win = parse_quiet_hours(str(pol.get("quiet_hours") or ""))
        return {
            "group_id": gid,
            "enabled": self.is_enabled(gid),
            "active": (
                {
                    "session_id": sess.session_id,
                    "source": sess.source,
                    "round": sess.round_idx,
                    "max_rounds": sess.max_rounds,
                    "current_speaker": sess.current_speaker,
                    "participants": list(sess.participants),
                    "topic": sess.topic,
                }
                if sess is not None
                else None
            ),
            "cooldown_remaining_sec": rem_cd,
            "daily_count": self._daily_count(gid, ts, dt),
            "daily_cap": int(pol.get("daily_cap", 10) or 0),
            "quiet_hours": str(pol.get("quiet_hours") or ""),
            "in_quiet_hours": in_quiet_hours(dt, win),
            "peers": [
                {
                    "inst": p.inst,
                    "display_name": p.display_name,
                    "persona_id": p.persona_id,
                    "emotion": p.emotion,
                }
                for p in peers
            ],
        }

    def report(self) -> dict[str, Any]:
        self.load()
        return {
            "settings_path": str(self.settings_path or ""),
            "enabled_groups": [gid for gid, ov in self._groups.items() if ov.get("enabled")],
            "active_groups": list(self._active.keys()),
            "stats": dict(self._stats),
        }
