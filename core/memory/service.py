# -*- coding: utf-8 -*-
"""记忆服务：累积对话 → 固化（含图谱抽取）→ 双路召回。

完整链路（对齐旧 livingmemory）
------------------------------
写入侧::

    对话轮次 → 累积到阈值 → LLM 固化 → 记忆文档（summary/topics/key_facts/participants）
                                    ├→ 文档路：文档 embed → MemoryStore
                                    └→ 图谱路：确定性抽取 → 节点/边/条目 → 条目 embed

读取侧::

    query ─┬→ 文档路：MemoryStore 余弦 Top-K
           └→ 图谱路：BM25 + 条目向量 → RRF → 加权
                    ↓
             DualRoute 按查询意图加权融合 → 注入文本

**为什么不再"每轮存一条原子"**
旧实现存的是固化后的文档（1495 条 documents），不是原始轮次。
原始轮次信息密度低、噪音大，直接做向量召回质量差；
固化后每条都带总结与结构化字段，召回才准，图谱也才有输入。

**未固化的轮次会持久化**（`memory/_pending.json`），
因此重启不会丢掉还没攒够一个窗口的对话。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..db import to_f32
from ..graph import GraphExtractor, GraphRetriever, GraphStore, extract_into
from ..paths import MEMORY_DIR, inst_memory_dir
from .embedder import Embedder
from .hygiene import scrub_refusal_claims
from .nsfw import (NSFW_TAG, apply_nsfw_flag, is_nsfw_atom,
                   resolve_consolidated_nsfw, sync_graph_nsfw)
from .retrieval import DualRouteRetriever, RouteHit, asks_about_past
from .store import MemoryStore, cosine
from .summarizer import MemorySummarizer, clean_chat_markers

_DEGRADED_SPEAKER_RE = re.compile(
    r"^(★[^：\n]{1,20}☆|bot|Bot|BOT|[^\s：:]{1,12})\s*[：:]")

_MEM_SUMMARY_SPLIT_RE = re.compile(r"[。.]\s*Summary\s*:\s*", re.IGNORECASE)
_MEM_LEAD_TAG_RE = re.compile(r"^(?:Fact|Summary|Topic|Participant)\s*:\s*", re.IGNORECASE)
_MEM_BARE_HEAD_RE = re.compile(
    r"^(?:Participant|Topic)\s*:|^Participant\s+.+\s+co-occurs\s+with\s+",
    re.IGNORECASE,
)
_MEM_EDGE_FACT_RE = re.compile(
    r"^(?:Topic\s+.+?\s+describes\s+fact|Participant\s+.+?\s+is\s+linked\s+to\s+fact)\s+(.+)$",
    re.IGNORECASE,
)


def _format_memory_age(created_ts: float, now: float | None = None) -> str:
    """将记忆写入时间格式化为明确的时间锚点，防旧事串台成「刚刚发生」。"""
    try:
        ts = float(created_ts or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    if ts <= 0:
        return "[过往记录]"
    cur = time.time() if now is None else float(now)
    delta = max(0.0, cur - ts)
    if delta < 6 * 3600:
        return "[今天稍早 往事]"
    dt = datetime.fromtimestamp(ts)
    cur_dt = datetime.fromtimestamp(cur)
    days_diff = (cur_dt.date() - dt.date()).days
    if days_diff <= 0:
        return "[今天早些时候 往事]"
    if days_diff == 1:
        return f"[昨天 {dt:%m-%d} 往事]"
    if days_diff <= 30:
        return f"[{days_diff}天前 {dt:%m-%d} 往事]"
    return f"[{dt:%Y-%m-%d} 往事]"


def _format_memory_for_prompt(
    text: str,
    *,
    created_ts: float = 0.0,
    now: float | None = None,
    max_chars: int = 160,
) -> str:
    """提纯记忆条目的核心事实并前置时间锚点（省动态 token 且避免第一人称回忆串台）。"""
    s = str(text or "").strip()
    if not s:
        return ""
    m = _MEM_SUMMARY_SPLIT_RE.search(s)
    if m:
        head = s[:m.start()].strip()
        tail = s[m.end():].strip()
        if head and _MEM_BARE_HEAD_RE.match(head) and tail:
            if head.lower().startswith("topic:"):
                label = head.split(":", 1)[1].strip()
                s = f"{label}：{tail}" if (label and label not in tail) else tail
            else:
                s = tail
        elif head:
            em = _MEM_EDGE_FACT_RE.match(head)
            s = em.group(1).strip() if em else head
    s = _MEM_LEAD_TAG_RE.sub("", s).strip()
    if "\n- " in s:
        _first_para = s.split("\n- ", 1)[0].strip()
        if len(_first_para) >= 20:
            s = _first_para
    if max_chars > 0 and len(s) > max_chars:
        s = s[:max_chars].rstrip()
    age = _format_memory_age(created_ts, now=now)
    return f"{age} {s}" if s else age


def is_degraded_atom(atom_or_meta: Any) -> bool:
    """判断一条记忆原子是否处于「降级未量化」状态（含旧库漏记 degraded 标志的条目）。"""
    if isinstance(atom_or_meta, dict):
        md = atom_or_meta
        text = str(md.get("summary") or "")
    else:
        md = getattr(atom_or_meta, "metadata", None) or {}
        text = str(getattr(atom_or_meta, "text", "") or "")
    if not isinstance(md, dict):
        md = {}
    if md.get("manual"):
        return False
    if md.get("degraded") is True:
        return True
    topics = md.get("topics") or []
    if topics:
        return False
    if "\nbot：" in text or "\n- bot：" in text or text.startswith("bot："):
        return True
    facts = [str(f or "").strip() for f in (md.get("key_facts") or [])
             if str(f or "").strip()]
    summary = str(meta_summary := (md.get("summary") or "")).strip()
    if len(facts) < 2 and "\n" not in summary:
        return False
    if not facts or not summary:
        return False
    speakerish = sum(1 for f in facts if _DEGRADED_SPEAKER_RE.match(f))
    if speakerish < max(1, len(facts) - 1):
        return False
    head = facts[0].replace("\n", " ").strip()
    s_head = summary.replace("\n", " ").strip()
    return bool(head) and (s_head.startswith(head[:40])
                           or head.startswith(s_head[:40]))

PENDING_PATH = "memory/_pending.json"

# 取代降权：被更新记忆取代过的旧条目，在「问当前状态」的查询里乘以此系数。
# 不删、只压 —— 用户问「他以前住哪」时它还是正确答案。
SUPERSEDED_FACTOR = 0.35

# 取代判据：向量相似度下限（再叠加"至少共享一个 topic"）。
SUPERSEDED_SIM = 0.8
# 一次固化最多标记几条旧记忆被取代（防止一条新记忆把半库都压下去）。
SUPERSEDED_MAX = 3

# ---------------------------------------------------------------- 召回闸门
# 「嗯」「草」「哈哈」「？？？」这类消息**没有可召回的语义**：与任何记忆的
# 相似度都低，勉强命中的也基本是噪音，而 embedding 调用是既有钱又有延迟的
# （线上实测单次可拖 200ms~40s）。所以在 embedding 之前就把它们拦掉。
_GATE_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)   # 空白/标点/符号/emoji
_GATE_WORDS = frozenset({
    "嗯", "哦", "啊", "额", "呃", "唔", "哈", "嘿", "唉", "哎", "咦", "喂",
    "草", "艹", "靠", "6", "哈哈", "哈哈哈", "呵呵", "嘿嘿", "嗯嗯", "哦哦",
    "在吗", "在么", "在不在", "好的", "好啊", "笑死", "谢谢", "谢谢啦",
})
_GATE_CHARS = frozenset("嗯哦啊额呃唔哈嘿唉哎咦喂草艹靠6")


def recall_gate(query: str) -> bool:
    """返回 True = 这轮**跳过召回**（无实词的短消息）。

    判定刻意保守 —— **只要出现任意一个正常词就放行**，宁可多召回一次，
    也不误拦。拦的只有三种：
      * 剔掉空白/标点/符号/emoji 后什么都不剩（"？？？"、"……"、"😂"）；
      * 剩下的整体是个语气词（"嗯"、"草"、"在吗"、"好的"）；
      * 剩下的全是同一个语气字（"嗯嗯嗯嗯"、"哈哈哈哈哈"）。
    """
    text = (query or "").strip()
    if not text:
        return True
    core = _GATE_PUNCT.sub("", text)
    if not core:
        return True
    if core.casefold() in _GATE_WORDS:
        return True
    return all(ch in _GATE_CHARS for ch in core)

# 记忆人格策略（配置项 `memory_persona_policy`）：
#   0 关闭     —— 跨人格共享，仅按来源人格加前缀标注（默认，保持旧行为）
#   1 本命优先 —— 别人格记忆的排序分乘 PERSONA_OTHER_FACTOR 后仍保留
#   2 严格隔离 —— 只召回当前人格的记忆
PERSONA_POLICY_OFF = 0
PERSONA_POLICY_PREFER = 1
PERSONA_POLICY_STRICT = 2
PERSONA_OTHER_FACTOR = 0.5


class MemoryService:
    def __init__(self, embedder: Embedder, store: MemoryStore | None = None,
                 *, config: Any = None, context: Any = None,
                 graph_store: GraphStore | None = None,
                 summarizer: MemorySummarizer | None = None) -> None:
        self.embedder = embedder
        self.store = store or MemoryStore()
        self.config = config or {}
        self.context = context
        # 图谱与待固化缓冲**跟随 store 的根目录**。
        # 之前这里硬编码 MEMORY_DIR，导致测试注入临时 store 时，
        # 图谱仍写到真实 plugin_data 里 —— 一个根目录只能有一个来源。
        base = Path(getattr(self.store, "root", None) or MEMORY_DIR)
        self.graph = graph_store or GraphStore(base / "graph.db")
        self.summarizer = summarizer or MemorySummarizer(context, self.config)
        self.graph_retriever = GraphRetriever(self.graph, embedder, self.config)
        self.dual = DualRouteRetriever(self.config)
        self._pending: dict[str, list[dict]] = {}
        self._pending_path = base / "_pending.json"
        self._pending_dirty = False
        # 维度迁移：`_reembed_dim` 记录已处理过的向量维度（同一维度只扫一次），
        # `_reembed_task` 是后台重编码任务（同时在跑的只允许一个）。
        self._reembed_dim = 0
        self._reembed_task: Any = None
        self.stats_counters = {
            "turns": 0, "consolidated": 0, "degraded": 0,
            "graph_entries": 0, "graph_entry_vectors": 0, "recalls": 0,
            "recall_gated": 0, "reembedded": 0,
            "reembed_failed": 0, "superseded": 0, "manual_notes": 0,
            "edited": 0,
            "last_error": ""}
        self._load_pending()

    # ------------------------------------------------------------ 配置
    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            v = self.config.get(key, default)
        except Exception:
            return default
        return default if v is None else v

    def _int_cfg(self, key: str, default: int) -> int:
        try:
            return int(self._cfg(key, default) or 0)
        except (TypeError, ValueError):
            return default

    @property
    def enabled(self) -> bool:
        return bool(self._cfg("enable_memory", True))

    @property
    def available(self) -> bool:
        return self.enabled and self.embedder.available

    # ------------------------------------------------------------ 待固化缓冲
    def _load_pending(self) -> None:
        try:
            raw = self._pending_path.read_text(encoding="utf-8").strip()
            d = json.loads(raw) if raw else {}
            if isinstance(d, dict):
                self._pending = {k: list(v) for k, v in d.items()
                                 if isinstance(v, list)}
        except FileNotFoundError:
            pass
        except Exception:
            self._pending = {}

    def _save_pending(self) -> None:
        if not self._pending_dirty:
            return
        try:
            self._pending_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._pending_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._pending, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self._pending_path)
            self._pending_dirty = False
        except Exception:
            pass

    # ------------------------------------------------------------ 写入
    def note_turn(self, key: str, user_msg: str, reply: str,
                  *, persona: str = "", uid: str = "",
                  user_name: str = "", tier: str = "",
                  personas: list[str] | None = None,
                  speaker_reply: str = "",
                  source_umo: str = "",
                  nsfw: bool = False) -> int:
        """把一轮对话记进待固化缓冲，返回缓冲轮数。

        **不落向量、不建图** —— 固化时才做，避免为闲聊里的每句话付费。

        多人同台时可传入 `personas`（本轮参与的激活角色列表）与
        `speaker_reply`（带真实角色名前缀的现场记录）：同一条记录只存一份，
        各自凑够窗口时分别按各自第一人称固化进自己的 `persona_id`。

        **拒答轮整轮不入缓冲**：固化器只要看到「用户要 X ＋ 我拒绝了」，
        就会把它写成一条"我立的规矩"的记忆（2026-11-20 实测：正是这条
        链路产生了 atom `e3f51a35…`，之后每轮召回都在加固它）。
        连 user 那句一起丢 —— 只丢回复会留下"用户要过、我没接话"，
        同样会被总结成边界。
        """
        if not self.enabled:
            return len(self._pending.get(key, []) or [])
        _reply, _dropped = scrub_refusal_claims(reply or "")
        if _dropped or _reply.strip() in ("", "（没接话）"):
            self.stats_counters["refusal_turn_skipped"] = int(
                self.stats_counters.get("refusal_turn_skipped", 0)) + 1
            return len(self._pending.get(key, []) or [])
        buf = self._pending.setdefault(key, [])
        entry: dict[str, Any] = {
            "ts": time.time(),
            "user": (user_msg or "").strip()[:800],
            "reply": _reply.strip()[:800],
            "uid": str(uid or ""),
            "user_name": str(user_name or ""),
            "persona": str(persona or ""),
        }
        if tier and str(tier).strip():
            entry["tier"] = str(tier).strip()
        clean_ps = [str(p).strip() for p in (personas or []) if str(p).strip()]
        if clean_ps:
            entry["personas"] = list(dict.fromkeys(clean_ps))
        if speaker_reply and speaker_reply.strip():
            _sr, _ = scrub_refusal_claims(speaker_reply)
            if _sr.strip():
                entry["speaker_reply"] = _sr.strip()[:1200]
        src_umo = str(source_umo or "").strip()
        if src_umo:
            entry["umo"] = src_umo
        if nsfw:
            entry["nsfw"] = True
        buf.append(entry)
        self.stats_counters["turns"] += 1
        self._pending_dirty = True
        self._save_pending()
        return len(buf)

    @staticmethod
    def _turn_matches_persona(turn: dict, persona: str) -> bool:
        if not persona:
            return True
        ps = turn.get("personas")
        if isinstance(ps, list) and ps:
            return persona in ps
        return str(turn.get("persona") or "") == persona

    @staticmethod
    def _turn_matches_session(turn: dict, source_umo: str) -> bool:
        if not source_umo:
            return True
        return str(turn.get("umo") or "") == source_umo

    def pending_size(self, key: str, persona: str = "",
                     source_umo: str = "") -> int:
        """某个记忆键里待固化的条数；传 persona / source_umo 时只数对应缓冲。"""
        n = 0
        for t in self._pending.get(key, []):
            if (self._turn_matches_persona(t, persona)
                    and self._turn_matches_session(t, source_umo)):
                n += 1
        return n

    def should_consolidate(self, key: str, persona: str = "",
                           source_umo: str = "") -> bool:
        n = self.pending_size(key, persona, source_umo=source_umo)
        if n <= 0:
            return False
        turns = max(1, self._int_cfg("memory_consolidate_turns", 10))
        return n >= turns

    def _window_text(self, turns: list[dict], self_name: str = "",
                     tier_role: str = "",
                     tier1_uids: set[str] | None = None) -> str:
        lines = []
        has_multi = any(bool(t.get("speaker_reply")) for t in turns)
        bot_prefix = f"{self_name}：" if (has_multi and self_name) else "bot："
        t1_set = tier1_uids or set()
        role = (tier_role or "").strip()
        for t in turns:
            t_tier = str(t.get("tier") or "")
            t_uid = str(t.get("uid") or "")
            is_t1 = (t_tier in ("1", "intimate")) or (bool(t1_set) and t_uid in t1_set)
            who = role if (is_t1 and role) else (t.get("user_name") or t_uid or "用户")
            if t.get("user"):
                u_txt = clean_chat_markers(t["user"])
                if u_txt:
                    lines.append(f"{who}：{u_txt}")
            if t.get("speaker_reply"):
                sr_txt = clean_chat_markers(t["speaker_reply"])
                if sr_txt:
                    lines.append(sr_txt)
            elif t.get("reply"):
                r_txt = clean_chat_markers(t["reply"])
                if r_txt:
                    lines.append(f"{bot_prefix}{r_txt}")
        return "\n".join(lines)

    def _participants(self, turns: list[dict]) -> list[dict]:
        """从窗口里收集参与者（拿不到稳定 QQ 号时退回昵称）。"""
        out: list[dict] = []
        seen: set[str] = set()
        for t in turns:
            uid = str(t.get("uid") or "")
            name = str(t.get("user_name") or uid or "").strip()
            if not name:
                continue
            ik = uid or name
            if ik in seen:
                continue
            seen.add(ik)
            entry = {"display_name": name}
            if uid:
                entry["identity_key"] = uid
                entry["sender_id"] = uid
            out.append(entry)
        return out[:8]

    def _consume_pending(self, key: str, consumed: list[dict],
                         persona_id: str) -> None:
        """只移除刚刚被 `persona_id` 固化的轮次，不误删同组其他人格的缓冲。"""
        all_turns = self._pending.get(key) or []
        if not all_turns:
            return
        done_ids = {id(t) for t in consumed}
        kept: list[dict] = []
        for t in all_turns:
            if id(t) not in done_ids:
                kept.append(t)
                continue
            if not persona_id:
                continue
            ps = t.get("personas")
            if isinstance(ps, list) and ps:
                rem = [p for p in ps if p != persona_id]
                if rem:
                    t["personas"] = rem
                    kept.append(t)
        if kept:
            self._pending[key] = kept
        else:
            self._pending.pop(key, None)
        self._pending_dirty = True
        self._save_pending()

    def _summarizer_kwargs(self, *, persona_desc: str = "",
                           self_name: str = "", tier_role: str = "",
                           tier1_names: Any = None) -> dict[str, Any]:
        """按 summarizer.consolidate 签名安全拼装可选参数，兼容测试桩。"""
        kw: dict[str, Any] = {}
        try:
            sig = inspect.signature(self.summarizer.consolidate)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in params.values())
        except (TypeError, ValueError):
            params, has_varkw = {}, False
        clean_nicks = list(dict.fromkeys(
            str(x).strip() for x in (tier1_names or ()) if str(x).strip()
        ))
        for k, v in (("persona", persona_desc), ("self_name", self_name),
                     ("tier_role", tier_role), ("tier1_names", clean_nicks)):
            if v and (has_varkw or k in params):
                kw[k] = v
        return kw

    @staticmethod
    def _scrub_consolidation(result: dict, fallback_text: str) -> tuple[str, list[str], str, int]:
        """清洗摘要与 key_facts 中的拒答声明，返回 (summary, facts, doc_text, scrubbed_count)。"""
        summary = str(result.get("summary") or fallback_text[:300])
        summary, sd = scrub_refusal_claims(summary)
        facts: list[str] = []
        raw_facts = result.get("key_facts") or []
        for f in raw_facts:
            fc, _ = scrub_refusal_claims(str(f))
            if fc.strip():
                facts.append(fc.strip())
        scrubbed = 1 if (sd or len(facts) < len(raw_facts)) else 0
        doc_text = summary
        if facts:
            doc_text += "\n" + "\n".join(f"- {f}" for f in facts)
        return summary, facts, doc_text, scrubbed

    async def consolidate(self, key: str, *, session_id: str = "",
                          persona_id: str = "",
                          umo: str = "", source_umo: str = "",
                          persona_desc: str = "",
                          self_name: str = "", tier_role: str = "",
                          tier1_uids: Any = None) -> dict | None:
        """把缓冲里的一窗对话固化成一条记忆 + 一拍图谱。

        `persona_desc`：角色身份描述，透传给总结代理，
        让记忆以所扮演角色的第一人称落笔；为空则用通用口吻。
        `self_name`：多人同台时指定「我是记录中的哪个角色名」。
        `tier_role`：人格对核心对话对象（Tier 1）在世界观中的称谓（如「管理员」）。
        `tier1_uids`：Tier 1 用户的 uid 集合，用于把窗口中对应的 QQ 昵称替换为 `tier_role`。
        """
        all_turns = self._pending.get(key) or []
        if not all_turns:
            return None
        # 缓冲按人格与来源会话隔离固化：只固化当前 persona 与当前会话的 turns。
        # 只有缓冲里确实带 persona / personas 或 umo 时才严格隔离；全是旧格式时不过滤。
        has_tag = any(
            bool(str(t.get("persona") or "")) or bool(t.get("personas"))
            for t in all_turns
        )
        if persona_id and has_tag:
            turns = [t for t in all_turns
                     if self._turn_matches_persona(t, persona_id)]
        else:
            turns = list(all_turns)
        target_umo = str(source_umo or umo or "").strip()
        has_umo = any(bool(str(t.get("umo") or "")) for t in all_turns)
        if target_umo and has_umo:
            turns = [t for t in turns if str(t.get("umo") or "") == target_umo]
        if not turns:
            return None
        if not self.available:
            # embedding 不可用：保留缓冲，不清空（下次可用时再固化）
            return None

        try:
            # 固化前先洗窗口文本：总结器**看不到**拒答，就不会把它写成
            # "我立的规矩"（2026-11-20：正是这条链路把"幼态色图不接"
            # 写成了 importance 0.85 的记忆，之后每轮召回都在加固它）。
            t1_set = {str(x).strip() for x in (tier1_uids or ()) if str(x).strip()}
            text = scrub_refusal_claims(
                self._window_text(turns, self_name=self_name,
                                  tier_role=tier_role, tier1_uids=t1_set))[0]
            if not text.strip():
                return None
            sn = self_name if (self_name and any(bool(t.get("speaker_reply")) for t in turns)) else ""
            t1_nicks = [
                str(t.get("user_name") or "").strip()
                for t in turns
                if t.get("user_name") and (
                    str(t.get("tier") or "") in ("1", "intimate")
                    or (t1_set and str(t.get("uid") or "") in t1_set)
                )
            ]
            kw = self._summarizer_kwargs(
                persona_desc=persona_desc, self_name=sn, tier_role=tier_role,
                tier1_names=t1_nicks)
            result = await self.summarizer.consolidate(
                text, self._participants(turns), umo=umo or key, **kw)
            degraded = bool(result.get("degraded"))
            if degraded:
                self.stats_counters["degraded"] += 1

            summary, facts, doc_text, scrubbed = self._scrub_consolidation(result, text)
            if scrubbed:
                self.stats_counters["refusal_scrubbed"] = int(
                    self.stats_counters.get("refusal_scrubbed", 0)) + 1

            # 记下本轮说话人：不记的话 `recall_texts(uid=...)` 的过滤永不生效
            _uids = sorted({str(t.get("uid") or "") for t in turns
                            if t.get("uid")})
            # 记忆类型：固化器给的，决定半衰期（见 store.KIND_HALF_LIFE）。
            # 认不出来时退回 document（倍率 1.0，等价于旧行为）。
            kind = str(result.get("kind") or "document").strip().lower()
            if kind not in ("document", "dialog", "fact", "preference"):
                kind = "document"
            is_nsfw = resolve_consolidated_nsfw(result, turns, degraded=degraded)
            meta: dict[str, Any] = {
                "uids": _uids,
                "summary": summary,
                "topics": list(result.get("topics") or []),
                "key_facts": list(facts),
                "participants": [p.get("display_name") for p in self._participants(turns)],
                "participant_identities": self._participants(turns),
                "kind": kind,
                "importance": float(result.get("importance", 0.4) or 0.4),
                "session_id": session_id or key,
                "source_umo": target_umo or key,
                "persona_id": persona_id,
                "create_time": time.time(),
                "last_access_time": time.time(),
                "canonical_summary": summary,
                "turns": len(turns),
                "source_window": [t.get("ts") for t in turns],
                "degraded": degraded,
                "nsfw": is_nsfw,
            }
            if degraded:
                cap = self._int_cfg("memory_summary_max_chars", 4000)
                meta["degraded_source"] = text[:cap] if cap > 0 else text

            vec = await self.embedder.embed(doc_text)
            if vec:
                self._maybe_reembed(len(vec))
            # metadata 直接带进 add()：写入是即时的，事后补字段还得再回写一次
            if not doc_text.strip():
                # 整窗都是拒答声明 → 没有值得留下的东西。缓冲必须清掉，
                # 否则下一轮还会拿同一段文字去固化（白烧一次总结请求）。
                self._consume_pending(key, turns, persona_id)
                return None
            atom = self.store.add(key, doc_text, vec, persona=persona_id,
                                  uid="", kind=kind,
                                  importance=meta["importance"],
                                  tags=([NSFW_TAG] if is_nsfw else []),
                                  metadata=meta)
            if atom is None:
                self._consume_pending(key, turns, persona_id)
                return None

            memory_id = atom.id and abs(hash(atom.id)) % (10 ** 9) or 0
            meta["source_memory_id"] = memory_id
            atom.metadata["source_memory_id"] = memory_id
            # source_memory_id 是插入之后才算出来的 → 登记这一条并立刻回写
            self.store.touch(key, atom)
            self.store.save(key)

            # 取代检测：新记忆若"讲的是同一件事"，把旧的那条**降权保留**
            # （不删）—— 记忆是用户的资产，判错了也不能丢数据。
            if bool(self._cfg("memory_supersede", True)):
                try:
                    marked = self._mark_superseded(key, atom, vec)
                    if marked:
                        self.stats_counters["superseded"] += marked
                except Exception as e:
                    self.stats_counters["last_error"] = repr(e)

            await self._grow_graph(memory_id, doc_text, meta)

            # 顺手裁剪：`MemoryStore.prune` 之前没有任何生产调用点，
            # 记忆只增不减（长期跑下来 JSON 会一直膨胀）
            try:
                keep = self._int_cfg("memory_max_atoms", 2000)
                if keep > 0:
                    self.store.prune(key, keep=keep)
            except Exception:
                pass

            # 固化成功才清缓冲（仅清理本 persona 已固化的部分）
            self._consume_pending(key, turns, persona_id)
            self.stats_counters["consolidated"] += 1
            return {"memory_id": memory_id, "summary": summary,
                    "topics": meta["topics"], "facts": len(facts),
                    "degraded": bool(result.get("degraded")),
                    "nsfw": is_nsfw}
        except Exception as e:
            self.stats_counters["last_error"] = repr(e)
            return None

    async def remember(self, key: str, text: str, *, kind: str = "fact",
                       importance: float = 1.0, persona_id: str = "",
                       uid: str = "", user_name: str = "",
                       nsfw: bool = False) -> dict:
        """把一句话**立刻**写进长期记忆（importance 拉满）。

        与 `note_turn` 的分工：`note_turn` 只是攒缓冲、等攒够一轮才走 LLM 固化，
        适合"聊天顺带产生的记忆"；`remember` 是即时、精确的一条，用于
        「记住这件事」这类明确指令 —— 不经过 LLM 总结，就不会被总结改写成
        别的意思。

        返回 `{"ok": True, ...}` 或 `{"ok": False, "error": ...}`。
        """
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "empty"}
        # 手动记忆同样过拒答闸：embedding 与正文必须是同一份文本
        text = scrub_refusal_claims(text)[0].strip()
        if not text:
            return {"ok": False, "error": "refusal_only"}
        if not self.enabled:
            return {"ok": False, "error": "memory_disabled"}
        if not self.available:
            return {"ok": False, "error": "embedding_unavailable"}
        kind = str(kind or "fact").strip().lower()
        if kind not in ("document", "dialog", "fact", "preference"):
            kind = "fact"
        vec = await self.embedder.embed(text)
        if not vec:
            return {"ok": False, "error": "embedding_failed"}

        meta = {
            "summary": text,
            "topics": [],
            "key_facts": [text],
            "participants": [user_name] if user_name else [],
            "kind": kind,
            "importance": float(importance),
            "session_id": key,
            "persona_id": persona_id,
            "create_time": time.time(),
            "last_access_time": time.time(),
            "canonical_summary": text,
            "manual": True,
            "nsfw": bool(nsfw),
        }
        before = len(self.store.load(key))
        atom = self.store.add(key, text, vec, persona=persona_id, uid=uid,
                              kind=kind, importance=float(importance),
                              tags=([NSFW_TAG] if nsfw else []),
                              metadata=meta)
        if atom is None:
            # 整条都是拒答声明 → 不写（见 MemoryStore.add 的文档）
            return {"ok": False, "error": "refusal_only"}
        deduped = len(self.store.load(key)) == before

        memory_id = abs(hash(atom.id)) % (10 ** 9)
        meta["source_memory_id"] = memory_id
        atom.metadata["source_memory_id"] = memory_id
        self.store.touch(key, atom)
        self.store.save(key)

        # 手动记的也进图谱，否则图谱路（占 35% 权重）永远看不到它
        try:
            await self._grow_graph(memory_id, text, meta)
        except Exception as e:
            self.stats_counters["last_error"] = repr(e)

        # 手动记的多半是"当前状态"，顺手做取代检测
        if bool(self._cfg("memory_supersede", True)):
            try:
                marked = self._mark_superseded(key, atom, vec)
                if marked:
                    self.stats_counters["superseded"] += marked
            except Exception as e:
                self.stats_counters["last_error"] = repr(e)

        self.stats_counters["manual_notes"] += 1
        return {"ok": True, "id": atom.id, "text": atom.text, "kind": kind,
                "deduped": deduped}

    def _mark_superseded(self, key: str, new_atom, new_vec) -> int:
        """把"被新记忆取代"的旧记忆标上 `superseded_by`（**只降权，不删**）。

        判据刻意保守，两道都要过：向量相似度 ≥ `SUPERSEDED_SIM`，
        且至少共享一个 topic。只共享 topic 不相似（同一话题的另一件事）
        不算取代，只相似不共话题（换了说法讲另一件事）也不算。

        降权发生在**召回打分**里，而且只在问「当前状态」的查询上生效
        （`asks_about_past` 命中时照常召回），所以判错也不会让历史问不出来。
        """
        new_topics = {str(t) for t in ((new_atom.metadata or {}).get("topics")
                                      or [])}
        if not new_topics or not len(new_vec or ()):
            return 0
        marked = 0
        for a in self.store.load(key):
            if a.id == new_atom.id or not len(a.vec):
                continue
            if len(a.vec) != len(new_vec):
                continue          # 维度不符算不出余弦，别乱标
            if (a.metadata or {}).get("superseded_by"):
                continue          # 已经被更晚的记忆取代过了，别改指向
            if cosine(a.vec, new_vec) < SUPERSEDED_SIM:
                continue
            old_topics = {str(t) for t in ((a.metadata or {}).get("topics")
                                           or [])}
            if not (new_topics & old_topics):
                continue
            a.metadata["superseded_by"] = new_atom.id
            a.metadata["superseded_at"] = time.time()
            self.store.touch(key, a)
            marked += 1
            if marked >= SUPERSEDED_MAX:
                break
        if marked:
            self.store.save(key)
        return marked

    async def _grow_graph(self, memory_id: int, doc_text: str,
                          meta: dict) -> dict:
        """抽取并写入图谱；顺带给新条目补向量。"""
        g = extract_into(self.graph, memory_id, doc_text, meta, self.config)
        self.stats_counters["graph_entries"] += len(g.entries)

        # 条目向量：默认开，但有上限与开关（每次固化可能新增十几条）
        if bool(self._cfg("graph_embed_entries", True)) and g.entries:
            cap = max(0, self._int_cfg("graph_max_embed_per_memory", 12))
            vectored = []
            for entry in g.entries[:cap]:
                try:
                    v = await self.embedder.embed(entry.content)
                except Exception:
                    v = []
                if v:
                    entry.vec = v
                    vectored.append(entry)
                    self.stats_counters["graph_entry_vectors"] += 1
            # 向量是 upsert 之后才拿到的（embed 要 await），而写入已是即时的
            # → 必须显式补写一次，否则这些向量只活在内存里
            self.graph.save_entries(vectored)
        self.graph.save()
        return {"nodes": len(g.nodes), "edges": len(g.edges),
                "entries": len(g.entries)}

    # ------------------------------------------------------------ 维度迁移
    def _maybe_reembed(self, dim: int) -> None:
        """发现向量维度变了就起一个后台任务，分批重编码旧向量。

        只在**已经成功拿到向量**的路径上调用 —— 那时才知道当前维度。
        同一个维度只处理一次（否则每轮召回都要重扫一遍库）；库里没有
        维度不符的条目时连任务都不建，正常路径零开销。
        """
        if dim <= 0 or dim == self._reembed_dim:
            return
        self._reembed_dim = dim
        if self._reembed_task is not None and not self._reembed_task.done():
            return
        try:
            if self.store.count_stale(dim) <= 0:
                return
        except Exception:
            return
        try:
            self._reembed_task = asyncio.get_running_loop().create_task(
                self._reembed_worker(dim))
        except RuntimeError:                     # 没有运行中的事件循环
            self._reembed_task = None

    async def _reembed_worker(self, dim: int) -> None:
        """把维度不符的旧向量逐批重新编码（后台跑，不阻塞主链路）。

        编码不出来的条目**不删**，只记数并告警 —— 记忆是用户的资产，
        自动迁移失败不该变成自动删除。
        """
        batch = max(1, self._int_cfg("memory_reembed_batch", 32))
        total = self.store.count_stale(dim)
        if total <= 0:
            return
        # 陈旧缓存必须先清：否则 embed() 命中旧维度缓存，重编码等于没做。
        # 只在**缓存与原子同库**时清 —— 两者本就设计成同一个 memory.db，
        # 不同库说明是被测试/非常规装配拆开的，不该去动别人的缓存。
        try:
            if Path(getattr(self.embedder, "db_path", "")) == Path(self.store.db_path):
                self.embedder.purge_stale_cache(dim)
        except Exception:
            pass
        seen: set[str] = set()
        done = failed = 0
        while True:
            try:
                rows = self.store.stale_atoms(dim, limit=batch, skip=seen)
            except Exception:
                break
            if not rows:
                break
            touched: set[str] = set()
            for umo, atom in rows:
                seen.add(atom.id)
                text = (atom.text or "").strip()
                if not text:                     # 空正文无从编码，跳过
                    failed += 1
                    continue
                try:
                    vec = await self.embedder.embed(text)
                except Exception:
                    vec = []
                if not vec or len(vec) != dim:
                    failed += 1
                    continue
                atom.vec = to_f32(vec)
                self.store.touch(umo, atom)
                touched.add(umo)
                done += 1
            for umo in touched:
                self.store.save(umo)
            await asyncio.sleep(0)               # 让出事件循环，别独占
        self.stats_counters["reembedded"] += done
        self.stats_counters["reembed_failed"] += failed
        if failed:
            self._warn_reembed(total, done, failed)

    def _warn_reembed(self, total: int, done: int, failed: int) -> None:
        """重编码有失败时**显式告警**：静默失效的记忆用户是感知不到的。"""
        import logging
        logging.getLogger("astrbot").warning(
            f"[chatcore_neo] embedding 维度已变更：共 {total} 条记忆待重编码，"
            f"成功 {done} 条，{failed} 条重编码失败（正文为空或 embedding 调用失败），"
            f"这些记忆将无法被召回。可在管理页「记忆」里删除，或检查 embedding 配置。")

    # ------------------------------------------------------------ 召回
    async def recall_texts(self, key: str, query: str, *, persona: str = "",
                           uid: str = "", top_k: int | None = None,
                           persona_labels: dict | None = None,
                           policy: int | None = None,
                           include_nsfw: bool = True,
                           min_score_override: float | None = None,
                           max_chars_override: int | None = None) -> list[str]:
        """双路召回，返回可直接注入的文本行。

        `persona_labels`：pid → 显示名。当命中的记忆**不是当前人格**写的时，
        注入前加「来源人格」前缀标注，避免当前人格把别人格的第一人称记忆
        当成自己的亲身经历（会话内人格切换后扮演混乱）。

        `policy`：人格策略（缺省读配置 `memory_persona_policy`）——
        0 关闭（跨人格共享、仅标注）/ 1 本命优先（别人格降权保留）/ 2 严格隔离。
        """
        if not self.available or not (query or "").strip():
            return []
        # 闸门：无实词的短消息（"嗯"/"草"/"？？？"）不值得花 embedding 与噪音
        if bool(self._cfg("memory_recall_gate", True)) and recall_gate(query):
            self.stats_counters["recall_gated"] += 1
            return []
        k = top_k or self._int_cfg("memory_top_k", 5)
        if k <= 0:
            return []
        self.stats_counters["recalls"] += 1
        half_life = float(self._cfg("memory_decay_days", 30.0) or 30.0)
        min_score = (float(min_score_override) if min_score_override is not None
                     else float(self._cfg("memory_min_score", 0.35) or 0.35))
        # 分类差异化衰减 + 取代降权。取代降权只在**问当前状态**时生效：
        # 用户问「他以前住哪」的时候，被取代的旧记忆恰恰是正确答案。
        kind_decay = bool(self._cfg("memory_kind_decay", True))
        superseded_factor = (1.0 if asks_about_past(query)
                             else SUPERSEDED_FACTOR)

        # 人格策略：把 0/1/2 翻译成两条召回路各自能懂的参数
        if policy is None:
            try:
                policy = int(self._cfg("memory_persona_policy",
                                       PERSONA_POLICY_OFF) or 0)
            except (TypeError, ValueError):
                policy = PERSONA_POLICY_OFF
        policy = int(policy)
        strict = policy >= PERSONA_POLICY_STRICT
        other_factor = (PERSONA_OTHER_FACTOR
                        if policy == PERSONA_POLICY_PREFER else 1.0)
        prefer = persona if policy >= PERSONA_POLICY_PREFER else ""

        # 融合后的 FusedHit 不带来源信息，这里按融合 key 记下「来源人格」与写入时间
        src_map: dict[str, str] = {}
        ts_map: dict[str, float] = {}
        exclude_nsfw = not bool(include_nsfw)

        # 文档路
        doc_hits: list[RouteHit] = []
        # embed_dedup：文档路与图谱路用的是同一条 query，合并成一次
        # embedding 调用（缓存 miss 时线上实测一次调用可能拖 20~40s，
        # 没必要打两发）。
        qv = await self.embedder.embed_dedup(query)
        if qv:
            # 拿到向量才知道当前维度；若库里还躺着旧维度的向量，顺手起后台迁移
            self._maybe_reembed(len(qv))
            # 人格策略在 store 内落地：policy 0 不按 persona 过滤（persona 只用于
            # 标注来源）；1 把别人格降权但保留；2 只留当前人格。uid 维度始终过滤
            hits = self.store.recall(key, qv, top_k=max(k * 2, k),
                                     min_score=min_score,
                                     half_life_days=half_life,
                                     persona="", uid=uid,
                                     prefer_persona=prefer,
                                     other_factor=other_factor,
                                     strict_persona=strict,
                                     kind_decay=kind_decay,
                                     superseded_factor=superseded_factor,
                                     exclude_nsfw=exclude_nsfw)
            for atom, score in hits:
                # key 用 `source_memory_id`（与图谱条目的 doc_id 同源）：
                # 原来文档路用 atom.id、图谱路用 "g:<sha1>"，两个 key 空间
                # 不相交 → DualRoute 的 cross_route_bonus（"两路都命中"的
                # 交叉验证加成）永不触发。
                _mid = (atom.metadata or {}).get("source_memory_id")
                kk = str(_mid or atom.id)
                doc_hits.append(RouteHit(key=kk, score=score,
                                         content=atom.text,
                                         metadata=dict(atom.metadata or {})))
                if atom.persona:
                    src_map[kk] = atom.persona
                if getattr(atom, "ts", 0):
                    ts_map[kk] = float(atom.ts)

        # 图谱路
        graph_hits: list[RouteHit] = []
        if bool(self._cfg("enable_graph_retrieval", True)):
            try:
                gh = await self.graph_retriever.search(
                    query, max(k * 2, k), session_id=key or None,
                    persona_id=None, prefer_persona=prefer or None,
                    other_factor=other_factor, strict_persona=strict,
                    exclude_nsfw=exclude_nsfw)
                for r in gh:
                    kk = str(r.doc_id or f"g:{r.entry_key}")
                    graph_hits.append(RouteHit(
                        key=kk,
                        score=r.final_score,
                        content=r.content, source_memory_id=r.doc_id,
                        metadata=dict(r.metadata)))
                    _p = str((r.metadata or {}).get("persona_id") or "")
                    if _p:
                        src_map[kk] = _p
                    _ts = float(getattr(r, "created_ts", 0) or (r.metadata or {}).get("create_time") or 0)
                    if _ts and kk not in ts_map:
                        ts_map[kk] = _ts
            except Exception as e:
                self.stats_counters["last_error"] = repr(e)

        fused = self.dual.fuse(query, doc_hits, graph_hits, k=k,
                               diversify=bool(self._cfg("memory_mmr", True)))
        if fused:
            self.store.save(key)
        # 图谱条目自带 Summary，正文较长；只抽核心事实 + 时间锚点并收紧预算
        cap = (int(max_chars_override) if max_chars_override is not None
               else self._int_cfg("memory_inject_max_chars", 160))
        out = []
        for h in fused:
            t = (h.content or "").strip()
            if not t:
                continue
            # 回溯性止血：存量记忆里的拒答声明在**注入前**再削一道。
            # 数据显示这条通道比历史更顽固（记忆是"我认定自己是什么人"），
            # 而存量 atom 不清也靠这一道立刻止血。
            t, _dropped = scrub_refusal_claims(t)
            if _dropped:
                self.stats_counters["refusal_scrubbed"] = int(
                    self.stats_counters.get("refusal_scrubbed", 0)) + 1
            t = t.strip()
            if not t:
                continue
            t = _format_memory_for_prompt(
                t, created_ts=ts_map.get(h.key, 0.0), max_chars=cap)
            if not t:
                continue
            # 来源标注：跨人格共享防扮演混乱 —— 他人人格的记忆标名字，
            # 无 persona 的历史数据（迁移/旧格式）标"来源不明"，自己的不标
            src = src_map.get(h.key, "")
            if persona:
                if src and src != persona:
                    label = (persona_labels or {}).get(src) or src
                    t = f"[「{label}」视角的记录，仅供参考，不是你亲身经历的] {t}"
                elif not src:
                    t = f"[旧记录，来源人格不明，仅供参考] {t}"
            out.append(t)
        return out

    def _effective_policy(self, policy: int | None) -> int:
        if policy is not None:
            return int(policy)
        try:
            return int(self._cfg("memory_persona_policy",
                                 PERSONA_POLICY_OFF) or 0)
        except (TypeError, ValueError):
            return PERSONA_POLICY_OFF

    def build_digest(self, key: str, *, persona: str = "", uid: str = "",
                     policy: int | None = None,
                     include_nsfw: bool = True) -> str:
        """生成 0-LLM / 0-embedding 记忆库目录线索（薄索引 Push）。"""
        if not self.enabled or not key:
            return ""
        from ..agent_pull import build_memory_digest
        eff_policy = self._effective_policy(policy)
        atoms = self.store.load(key)
        return build_memory_digest(
            atoms, persona=persona, uid=uid,
            policy=eff_policy, include_nsfw=include_nsfw)

    def explore_graph(self, key: str, entity: str, *, persona: str = "",
                      policy: int | None = None, include_nsfw: bool = True,
                      hops: int = 1, limit: int = 10) -> dict:
        """按实体探索图谱关系与证据片段（严格继承 NSFW 与会话隔离）。"""
        if not self.enabled:
            return {"success": False, "error": "disabled",
                    "message": "长期记忆未开启。"}
        from ..graph.explore import explore_memory_graph
        eff_policy = self._effective_policy(policy)
        return explore_memory_graph(
            self.graph, entity,
            session_id=key or "", persona=persona,
            policy=eff_policy, include_nsfw=include_nsfw,
            hops=hops, limit=limit)

    # ------------------------------------------------------------ 遗忘
    def forget(self, key: str) -> dict:
        """清空某个记忆键。**连带清掉它派生出的图谱条目**。

        图谱条目是由记忆固化时抽出来的，只清记忆会留下孤儿节点/边 ——
        召回时图谱那一路仍会把"已经忘掉"的内容带回来，用户会看到
        `/persona forget` 之后记忆还在。
        （`GraphStore.forget_memory` 本来就是干这个的，之前没有任何生产调用点。）
        """
        dropped = 0
        try:
            for atom in list(self.store.load(key)):
                mid = (atom.metadata or {}).get("source_memory_id")
                if mid:
                    dropped += self.graph.forget_memory(int(mid))
            # 历史脱节兜底：某些图谱条目的 source_memory_id 与其派生原子的
            # 对不上（旧实现两路 mid 不同源），按原子 mid 删永远匹配不到，
            # 删完记忆图里还留着条目，图谱路照样召回 —— 用户会看到
            # "删了记忆 AI 还记得"。改成再按记忆键删一次，两路都兜住。
            dropped += self.graph.forget_session(key)
            if dropped:
                self.graph.save()
        except Exception:
            pass
        n = self.store.clear(key)
        self._pending.pop(key, None)
        self._pending_dirty = True
        self._save_pending()
        return {"atoms": n, "graph_dropped": dropped}

    def forget_atom(self, key: str, atom_id: str) -> dict:
        """删除**单条**记忆原子，并连带清掉它派生出的图谱条目。

        与 `forget(key)`（清空整个记忆键）不同 —— 这里给 WebUI 勾选删除用。
        图谱那一路必须跟着删：条目的 `source_memory_id` 由这条原子的固化产出，
        只删记忆会留下孤儿条目，图谱路照样把内容召回回来。

        注意这里**只按 `source_memory_id`** 联动，不能像 `forget()` 那样再兜底
        删整个 `session_id` —— 那会把同会话其它记忆派生出的图谱一起清掉。
        """
        atom = None
        for a in self.store.load(key):
            if a.id == atom_id:
                atom = a
                break
        if atom is None:
            return {"deleted": 0, "graph_dropped": 0}
        dropped = 0
        try:
            mid = (atom.metadata or {}).get("source_memory_id")
            if mid:
                dropped = int(self.graph.forget_memory(int(mid)) or 0)
                if dropped:
                    self.graph.save()
        except Exception:
            dropped = 0
        ok = self.store.forget(key, atom_id)
        return {"deleted": 1 if ok else 0, "graph_dropped": dropped}

    async def edit_atom(self, key: str, atom_id: str, text: str,
                        *, max_chars: int = 4000) -> dict:
        """改写单条记忆的正文（WebUI 手工纠错）。

        三件事必须一起做，少一件就会出现"改了但还查得到旧内容"：
          ① **重新算向量** —— 只改 `text` 不改 `vec`，召回会拿旧向量算相似度，
             结果与实际内容完全对不上，比不改更糟；
          ② 同步 `metadata.summary` / `canonical_summary` —— 图谱条目的正文是
             `Fact: {事实}. Summary: {摘要}`，摘要不改就还是旧内容；
          ③ 删掉旧图谱条目再按新正文重建（`key_facts` 一并换成新正文），
             否则图谱路会把旧记忆原样召回来。

        embedding 不可用时**拒绝写入**：宁可这次改不成，也不要留下一条
        向量与正文不符的记忆。成功返回 `{id, text, graph_dropped}`，
        失败返回 `{"error": ...}`（调用方按 `error` 判）。
        """
        new_text = (text or "").strip()
        if not new_text:
            return {"error": "empty"}
        if len(new_text) > max_chars:
            return {"error": "too_long", "limit": max_chars}
        atom = None
        for a in self.store.load(key):
            if a.id == atom_id:
                atom = a
                break
        if atom is None:
            return {"error": "not_found"}
        if new_text == (atom.text or "").strip():
            return {"error": "unchanged"}
        if not self.available:
            return {"error": "embedding_unavailable"}
        vec = await self.embedder.embed(new_text)
        if not vec:
            return {"error": "embedding_failed"}

        mid = (atom.metadata or {}).get("source_memory_id")
        dropped = 0
        if mid:
            try:
                dropped = int(self.graph.forget_memory(int(mid)) or 0)
            except Exception:
                dropped = 0

        atom.text = new_text
        atom.vec = to_f32(vec)
        atom.metadata["summary"] = new_text
        atom.metadata["canonical_summary"] = new_text
        atom.metadata["key_facts"] = [new_text]
        atom.metadata["degraded"] = False
        atom.metadata.pop("degraded_source", None)
        atom.metadata["manual_edit"] = True
        atom.metadata["edited_at"] = time.time()
        self.store.touch(key, atom)
        self.store.save(key)

        if mid:
            try:
                await self._grow_graph(int(mid), new_text, atom.metadata)
            except Exception as e:
                self.stats_counters["last_error"] = repr(e)
                try:
                    self.graph.save()      # 至少把"删旧条目"这一步落盘
                except Exception:
                    pass
        self.stats_counters["edited"] += 1
        return {"id": atom.id, "text": atom.text, "graph_dropped": dropped}

    async def refix_atom(self, key: str, atom_id: str, *, umo: str = "",
                         persona_desc: str = "", self_name: str = "",
                         tier_role: str = "",
                         tier1_uids: Any = None) -> dict:
        """把降级（或待重新量化）的记忆原子重新送入总结器量化，原地更新正文、向量与图谱。"""
        atom = None
        for a in self.store.load(key):
            if a.id == atom_id:
                atom = a
                break
        if atom is None:
            return {"error": "not_found"}
        if not self.available:
            return {"error": "embedding_unavailable"}

        md = dict(atom.metadata or {})
        src = str(md.get("degraded_source") or atom.text or "").strip()
        src = clean_chat_markers(scrub_refusal_claims(src)[0])
        if not src:
            return {"error": "empty"}
        # 若原记录是以 Tier 1 用户的 QQ 昵称开头的降级聊天记录，替换称谓前缀避免再次泄漏
        t1_set = {str(x).strip() for x in (tier1_uids or ()) if str(x).strip()}
        role = (tier_role or "").strip()
        t1_nicks: list[str] = []
        if t1_set:
            for item in (md.get("participant_identities") or []):
                if not isinstance(item, dict):
                    continue
                ik = str(item.get("identity_key") or item.get("sender_id") or "").strip()
                dn = str(item.get("display_name") or "").strip()
                if ik in t1_set and dn:
                    t1_nicks.append(dn)
                    if role and dn != role:
                        src = re.sub(rf"(?m)^(?P<pfx>(?:-\s+)?){re.escape(dn)}\s*[：:]",
                                     rf"\g<pfx>{role}：", src)

        participants = md.get("participant_identities") or [
            {"display_name": p} for p in (md.get("participants") or []) if p
        ]
        kw = self._summarizer_kwargs(
            persona_desc=persona_desc, self_name=self_name, tier_role=role,
            tier1_names=t1_nicks)
        result = await self.summarizer.consolidate(
            src, participants, umo=umo or key, **kw)
        if result.get("degraded"):
            return {"error": "still_degraded"}

        summary, facts, doc_text, _ = self._scrub_consolidation(result, src)
        if not doc_text.strip():
            return {"error": "empty_after_scrub"}

        vec = await self.embedder.embed(doc_text)
        if not vec:
            return {"error": "embedding_failed"}

        mid = md.get("source_memory_id")
        dropped = 0
        if mid:
            try:
                dropped = int(self.graph.forget_memory(int(mid)) or 0)
            except Exception:
                dropped = 0

        kind = str(result.get("kind") or "document").strip().lower()
        if kind not in ("document", "dialog", "fact", "preference"):
            kind = "document"
        imp = float(result.get("importance", 0.4) or 0.4)
        is_nsfw = resolve_consolidated_nsfw(result, [], degraded=False)

        atom.text = doc_text
        atom.vec = to_f32(vec)
        atom.kind = kind
        atom.importance = imp
        md["summary"] = summary
        md["canonical_summary"] = summary
        md["topics"] = list(result.get("topics") or [])
        md["key_facts"] = list(facts)
        md["kind"] = kind
        md["importance"] = imp
        md["degraded"] = False
        md.pop("degraded_source", None)
        md["refixed_at"] = time.time()
        atom.metadata = md
        apply_nsfw_flag(atom, is_nsfw)
        self.store.touch(key, atom)
        self.store.save(key)

        if mid:
            try:
                await self._grow_graph(int(mid), doc_text, atom.metadata)
            except Exception as e:
                self.stats_counters["last_error"] = repr(e)
                try:
                    self.graph.save()
                except Exception:
                    pass
        return {"id": atom.id, "text": atom.text, "kind": kind,
                "topics": md["topics"], "facts": len(facts),
                "graph_dropped": dropped, "nsfw": is_nsfw}

    def set_atom_nsfw(self, key: str, atom_id: str, nsfw: bool) -> dict:
        """切换单条记忆的 NSFW 标记，并同步更新图谱里的同源条目。"""
        atom = None
        for a in self.store.load(key):
            if a.id == atom_id:
                atom = a
                break
        if atom is None:
            return {"error": "not_found"}
        flag = apply_nsfw_flag(atom, bool(nsfw))
        self.store.touch(key, atom)
        self.store.save(key)
        mid = (atom.metadata or {}).get("source_memory_id")
        g_updated = 0
        if mid:
            try:
                g_updated = sync_graph_nsfw(self.graph, int(mid), flag)
            except Exception as e:
                self.stats_counters["last_error"] = repr(e)
        return {"id": atom.id, "nsfw": flag, "graph_updated": g_updated}

    def drop_pending(self, key: str, source_umo: str = "") -> int:
        """丢弃某记忆键里**尚未固化**的轮次（供 /reset 清上下文）。

        传 `source_umo` 时只清该来源会话的缓冲，不误删同组其他会话的未固化对话；
        不清的话，reset 前攒下的对话会在下一次固化时被写成记忆 ——
        用户会看到"reset 了却还被记得"。返回丢弃的轮数。
        """
        if not source_umo:
            turns = self._pending.pop(key, None) or []
            if turns:
                self._pending_dirty = True
                self._save_pending()
            return len(turns)
        turns = self._pending.get(key) or []
        if not turns:
            return 0
        kept = [t for t in turns if str(t.get("umo") or "") != source_umo]
        dropped = len(turns) - len(kept)
        if dropped > 0:
            if kept:
                self._pending[key] = kept
            else:
                self._pending.pop(key, None)
            self._pending_dirty = True
            self._save_pending()
        return dropped

    # ------------------------------------------------------------ 统计
    def stats(self) -> dict:
        gs = self.graph.stats()
        return {
            "enabled": self.enabled,
            "available": self.available,
            "top_k": self._int_cfg("memory_top_k", 5),
            "min_score": self._cfg("memory_min_score", 0.35),
            "half_life_days": self._cfg("memory_decay_days", 30.0),
            "consolidate_turns": self._int_cfg("memory_consolidate_turns", 10),
            **self.store.stats(),
            **self.stats_counters,
            "graph": gs,
            **self.embedder.stats(),
            **self.summarizer.report(),
        }

    def flush(self) -> None:
        self.store.save_all()
        self.graph.save()
        self._save_pending()
        self.embedder.flush()


def build_default(context: Any = None, config: Any = None,
                  inst: str = "") -> MemoryService:
    """按插件配置装配记忆服务。

    `inst` 非空时使用该实例的独立库（`instances/<inst>/memory/`）；
    为空时退回旧版单库（仅供迁移脚本与老测试使用）。
    """
    def cfg(key: str, default: Any) -> Any:
        try:
            v = config.get(key, default)
        except Exception:
            return default
        return default if v is None else v

    root = inst_memory_dir(inst) if inst else MEMORY_DIR
    root.mkdir(parents=True, exist_ok=True)
    store = MemoryStore(root)
    # 向量缓存跟着 store 的根走：否则测试注入临时 store 时缓存仍写真实
    # plugin_data（违反 memory/service.py 自己写下的"一个根只能有一个来源"）
    base = Path(getattr(store, "root", None) or root)
    embedder = Embedder(context,
                        provider_id=str(cfg("provider_embedding", "") or ""),
                        db_path=base / "memory.db")
    return MemoryService(embedder, store, config=config, context=context)
