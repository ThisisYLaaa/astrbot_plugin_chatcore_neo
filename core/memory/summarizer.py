# -*- coding: utf-8 -*-
"""记忆固化：把一段对话窗口总结成一条**带元数据的记忆**。

为什么必须有这一步
------------------
图谱不是直接从对话长出来的 —— 它需要 `topics` / `participants` / `key_facts`
这些**结构化字段**，而它们只能由 LLM 从原始对话里读出来。
旧库 1495 条 documents / 7354 条 atoms / 13.4 万条图谱条目，
全都是这条固化链路的产物。

固化产出（一条"记忆文档"）：

    {
      "summary":      "这段对话在讲什么（1~3 句）",
      "topics":       ["话题标签", ...]        # → topic 节点
      "key_facts":    ["可独立成立的事实", ...] # → fact 节点
      "participants": [{"display_name","identity_key"}, ...]  # → person 节点
      "importance":   0.0~1.0
    }

图谱抽取是这组字段的**确定性投影**（`core/graph/extract.py`），不需要第二次 LLM。

失败一律降级：总结失败就把原始文本当 summary、无 topics/facts，
图谱仍会生成一个 `summary` 节点兜底。**记忆不会因为总结失败而丢失。**
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from ..judge import resolve_subagent_provider
from .nsfw import parse_bool_flag

import logging

# 用 stdlib logger 而不是 `from astrbot.api import logger`：
# `core/*` 必须能**脱离框架**被 import（测试就是这么用的）。
# 名字取 "astrbot"，输出会并进框架自己的 logger，级别/格式一致。
logger = logging.getLogger("astrbot")
import time

SYSTEM = (
    "你是「对话记忆固化器」，同时是你所扮演角色的记忆化身。"
    "给定一段群聊/私聊记录（记录中标记为 `bot：` 的是你本人，"
    "即你所扮演的角色的发言），把这段对话总结成一条结构化记忆，"
    "供长期记忆库与知识图谱使用。\n\n"
    "记忆必须用**所扮演角色的第一人称（我）**写，而且要**带着角色的感情**写，"
    "不要写成冷冰冰的事实清单。summary 要像角色自己此刻在回忆这段经历："
    "带上当时的情绪、感受、语气与态度（开心、害羞、无奈、在意、别扭……），"
    "是「经历过的回忆」，不是「登记在案的事件」。\n"
    "称呼铁律（必须严格遵守）：\n"
    "  - 记忆是「我」写给自己的长期回忆，**严禁用第二人称「你」指代对话对象，也严禁用生硬的「对方」**！\n"
    "  - 提到说话对象时，必须始终使用记录中对应的中性身份称谓或名字（例如「管理员」「法厄同」「开拓者」「引航者」「主人」或具体的群友名字），"
    "不要省称或改用「他/她」（这类身份称谓可男可女，避免预设性别且防止后续回忆把人称带偏）。\n"
    "示范（带感情与正确称呼）：\n"
    "  - 好：管理员今天夸我厉害，夸得我心花怒放，嘴上说着不好意思，其实心里可美了\n"
    "  - 差：你今天夸我厉害。我回复了谢谢\n"
    "  - 差：对方今天夸了我厉害，我心里很开心\n"
    "key_facts 同样以第一人称带感情视角落笔，同样遵守称呼铁律（如「管理员夸我厉害，我嘴上谦虚心里却甜丝丝的」"
    "「小红说周末要来找我玩，我可盼着啦」），不要只写谁做了什么，也绝不能出现「你」或「对方」。\n\n"
    "输出格式（严格遵守）：一个 JSON 对象，不要代码块、不要解释：\n"
    "{\n"
    '  "summary": "这段对话在讲什么，1~3 句，以我（角色）的第一人称带感情地回忆",\n'
    '  "topics": ["话题标签1", "话题标签2"],\n'
    '  "key_facts": ["带感情视角、可独立成立的事实1", "事实2"],\n'
    '  "kind": "document",\n'
    '  "importance": 0.5,\n'
    '  "nsfw": false\n'
    "}\n\n"
    "要求：\n"
    "- `topics`：2~6 个短标签（如「SD画图」「音游」「周末安排」），不要整句\n"
    "- `key_facts`：1~8 条**能脱离上下文独立成立**的事实陈述，"
    "带「我」的感情与态度；但要具体，别空泛抒情，谁做了什么要写清\n"
    "- `kind`：这条记忆的性质，四选一（决定它被记得多久）：\n"
    "  ・`preference` 某个人的稳定喜好/厌恶/习惯（喜欢什么、讨厌什么、作息习惯）\n"
    "  ・`fact` 关于某人/某事的稳定事实（住哪、做什么工作、身体情况、叫什么）\n"
    "  ・`dialog` 一次性的闲聊、当时的情绪与打闹，过后意义不大\n"
    "  ・`document` 一段事件的完整记录或总结，以上都不像时的默认值\n"
    "- `importance`：0~1，日常闲聊 0.3~0.5，重要事件/偏好/承诺 0.7~0.9\n"
    "- `nsfw`：布尔值（true/false）。仅当对话或总结中包含**露骨色情/生理器官描写**，"
    "或**已经发生/正在进行的明确亲密情色身体动作描写**（如性交、抚摸敏感部位、脱衣、"
    "身体部位特写等）时才标 true；日常聊天、普通好感、撒娇、轻度暧昧、性暗示或擦边玩笑一律标 false\n"
    "- 只依据给定记录，**不要编造**没出现过的信息\n"
    "- 纯寒暄无实质内容的，`key_facts` 可以为空数组，但 `summary` 要写"
)

# `kind` 的合法取值（决定半衰期，见 `store.KIND_HALF_LIFE`）
KINDS = ("document", "dialog", "fact", "preference")

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_MARKER_RE = re.compile(r"\[\[(?:reply|at):[^\]]*\]\]")


def clean_chat_markers(text: str) -> str:
    """剔除 `[[reply:...]]` / `[[at:...]]` 等传输层协议标签，避免污染长期记忆。"""
    if not text:
        return ""
    cleaned = _MARKER_RE.sub("", str(text))
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in cleaned.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def parse_consolidation(raw: str) -> dict | None:
    """解析固化结果；解析不出来返回 None。"""
    txt = (raw or "").strip()
    if not txt:
        return None

    def _coerce(obj: Any) -> dict | None:
        if not isinstance(obj, dict):
            return None
        summary = str(obj.get("summary") or "").strip()
        topics = [str(x).strip() for x in (obj.get("topics") or [])
                  if str(x).strip()]
        facts = [str(x).strip() for x in (obj.get("key_facts") or [])
                 if str(x).strip()]
        try:
            imp = float(obj.get("importance", 0.5))
        except (TypeError, ValueError):
            imp = 0.5
        kind = str(obj.get("kind") or "").strip().lower()
        if kind not in KINDS:
            # 认不出来就退回 document —— 半衰期倍率 1.0，等价于旧行为
            kind = "document"
        if not summary and not facts and not topics:
            return None
        return {"summary": summary, "topics": topics[:6],
                "key_facts": facts[:8], "kind": kind,
                "importance": max(0.0, min(1.0, imp)),
                "nsfw": parse_bool_flag(obj.get("nsfw", False))}

    try:
        got = _coerce(json.loads(txt))
        if got:
            return got
    except Exception:
        pass
    m = _FENCE.search(txt)
    if m:
        try:
            got = _coerce(json.loads(m.group(1).strip()))
            if got:
                return got
        except Exception:
            pass
    i, j = txt.find("{"), txt.rfind("}")
    if 0 <= i < j:
        try:
            got = _coerce(json.loads(txt[i:j + 1]))
            if got:
                return got
        except Exception:
            pass
    return None


def fallback_consolidation(text: str, participants: list[dict] | None = None
                           ) -> dict:
    """总结不可用时的降级：清洗协议标记后以原文当 summary，facts 用首句兜底。"""
    t = clean_chat_markers(text or "")
    head = t[:300]
    facts = [ln.strip()[:200] for ln in t.splitlines() if len(ln.strip()) >= 4][:3]
    # 兜底：连一行都不够长时，把摘要本身当一条事实。
    # 图谱需要至少一个 fact 节点才有输入，宁可粗糙也不能空手。
    if not facts and head:
        facts = [head]
    return {"summary": head, "topics": [], "key_facts": facts,
            "kind": "document", "importance": 0.4, "nsfw": False,
            "degraded": True}


class MemorySummarizer:
    """把对话窗口固化成一条带元数据的记忆。"""

    def __init__(self, context: Any, config: Any) -> None:
        self.context = context
        self.config = config
        self.stats = {"calls": 0, "ok": 0, "degraded": 0, "errors": 0,
                      "last_error": ""}

    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            v = self.config.get(key, default)
        except Exception:
            return default
        return default if v is None else v

    async def consolidate(self, window_text: str,
                          participants: list[dict] | None = None,
                          umo: str = "", persona: str = "",
                          self_name: str = "",
                          tier_role: str = "",
                          tier1_names: Any = None) -> dict:
        """返回固化结果字典（永不为 None，失败走降级）。

        `persona`：角色身份描述（如「你扮演的角色是星绘……」），
        让总结以所扮演角色的第一人称落笔；为空时退化为通用口吻。
        `self_name`：多人同台时明确指出「你是记录里的哪一个角色」，
        使模型把 `{self_name}：` 当作本人、其余名字当作同场其他人。
        `tier_role`：人格对核心对话对象（Tier 1）在世界观中的称谓（如「管理员」），
        避免总结器把对方写成「你」「对方」或 QQ 昵称。
        `tier1_names`：对话中 Tier 1 用过的 QQ 昵称/外号，提醒模型正文里遇到也统一写成 `tier_role`。
        """
        text = clean_chat_markers(window_text or "")
        if not text:
            return fallback_consolidation("")

        self.stats["calls"] += 1
        _t0 = time.time()
        logger.info(
            f"[chatcore_neo] 记忆总结·开始 umo={umo!r} 窗口 {len(text)} 字 "
            f"参与人={len(participants or [])}")
        try:
            model = str(self._cfg("memory_summary_model", "") or "")
            timeout = float(self._cfg("memory_summary_timeout", 60) or 60)
            retries = max(1, int(self._cfg("memory_summary_retries", 2) or 2))
            # umo 必须透传：模型留空时要靠它解析"会话主模型"
            prov = resolve_subagent_provider(self.context, model, umo)
            if prov is None or not hasattr(prov, "text_chat"):
                raise RuntimeError("无可用 provider")
            cap = int(self._cfg("memory_summary_max_chars", 4000) or 4000)
            user = ""
            if persona:
                user += f"{persona}\n\n"
            if self_name:
                user += (
                    f"你是这段多人对话记录中的「{self_name}」。记录中以"
                    f"「{self_name}：」开头的是你本人的发言，其余角色名是同场其他人。\n"
                    f"请严格站在「{self_name}」的第一人称视角，把这段经历转述为"
                    "你自己的记忆（别人定下的约定或事件你也能记住，但要分清是别人做的还是你做的）。\n\n"
                )
            role = (tier_role or "").strip()
            t1_nicks = [str(x).strip() for x in (tier1_names or ())
                        if str(x).strip() and str(x).strip() != role]
            if role:
                nick_note = (
                    f"此外，若对话正文里提到「{' / '.join(t1_nicks)}」（或其中的简写/昵称），"
                    f"那只是他/她的 QQ 昵称，写入记忆时也**一律统一写成「{role}」**，不要把 QQ 昵称写进记忆。\n"
                    if t1_nicks else ""
                )
                user += (
                    f"对话对象称呼约定：「{role}」是你在当前世界观中对这位核心对话对象（特权用户）的固定称呼"
                    f"（注意：「{role}」是对方的称谓，不是你自己的身份，也不是群管理职位）。\n"
                    f"记录中标为「{role}：」的发言来自这位对话对象；在 summary 与 key_facts 中提到时"
                    f"必须始终直接称呼「{role}」，不要替换成「他/她」（「{role}」不限男女且可防记忆带偏人称），"
                    "严禁写成第二人称「你」、生硬的「对方」或 QQ 昵称。\n"
                    f"{nick_note}\n"
                )
            else:
                user += (
                    "称呼要求：在 summary 与 key_facts 中提到对话对象时，"
                    "必须始终使用记录中对应的具体称呼或名字，不要替换成「他/她」，"
                    "严禁使用第二人称「你」或生硬的「对方」。\n\n"
                )
            user += (f"【对话记录】\n{text[:cap]}\n\n"
                     "请输出 JSON 对象：")

            last_err: Exception | None = None
            for attempt in range(retries):
                try:
                    resp = await asyncio.wait_for(
                        prov.text_chat(system_prompt=SYSTEM, prompt=user, temperature=0),
                        timeout=timeout)
                    raw_out = getattr(resp, "completion_text", "") or ""
                    got = parse_consolidation(raw_out)
                    if not got:
                        raise ValueError(f"输出无法解析为 JSON: {raw_out[:120]!r}")
                    got["degraded"] = False
                    self.stats["ok"] += 1
                    logger.info(
                        f"[chatcore_neo] 记忆总结·完成 umo={umo!r} "
                        f"事实 {len(got.get('key_facts') or [])} 条 / "
                        f"话题 {len(got.get('topics') or [])} 个 "
                        f"耗时 {(time.time()-_t0)*1000:.0f}ms")
                    return got
                except Exception as e:
                    last_err = e
                    if attempt + 1 < retries:
                        logger.info(
                            f"[chatcore_neo] 记忆总结·重试({attempt + 1}/{retries - 1}) "
                            f"umo={umo!r} 原因={type(e).__name__}: {e!r}")
                        await asyncio.sleep(0.8)
            assert last_err is not None
            raise last_err
        except asyncio.TimeoutError:
            self.stats["errors"] += 1
            self.stats["degraded"] += 1
            self.stats["last_error"] = "timeout"
            logger.info(
                f"[chatcore_neo] 记忆总结·超时（降级规则切分）umo={umo!r} "
                f"窗口 {len(text)} 字 耗时 {(time.time()-_t0)*1000:.0f}ms")
            return fallback_consolidation(text, participants)
        except Exception as e:
            self.stats["errors"] += 1
            self.stats["degraded"] += 1
            self.stats["last_error"] = repr(e)
            logger.info(
                f"[chatcore_neo] 记忆总结·异常（降级规则切分）umo={umo!r} "
                f"窗口 {len(text)} 字 耗时 {(time.time()-_t0)*1000:.0f}ms "
                f"错误={e!r}")
            return fallback_consolidation(text, participants)

    def report(self) -> dict:
        return dict(self.stats)
