# -*- coding: utf-8 -*-
"""PromptAssembler —— 全插件**唯一**允许修改 `req` 的地方（方案 3.5）。

八分区契约
----------
| # | 分区 | 去向 | 稳定性 |
|---|---|---|---|
| 1 | 人格规则 | `req.system_prompt` 尾部 | 人格不变则字节稳定 |
| 1b | 说话风格（L2） | 同上 | 同上 |
| 1c | 关系行为（按档位） | 同上 | 同上 |
| 1d | 角色背景（lore.md 原文） | 同上 | 同上 |
| 2 | 世界观提示（一行） | 同上 | 同上 |
| 3 | 发言格式规范 | 同上 | 同上 |
| — | —— 以上构成可缓存前缀，**不得含时间戳** —— | | |
| 3.6 | 多人格同台（副人格规则） | `extra_user_content_parts` + `mark_as_temp()` | 开启同台才出现 |
| 4 | 数值状态（含思考锚点/结巴/时段） | `extra_user_content_parts` + `mark_as_temp()` | 每轮变 |
| 5 | 用户印象 | 同上 | 每 N 轮变 |
| 6 | 记忆召回块 | 同上 | 每轮变 |
| 7 | 引用回溯 / 连发合并 / 本轮对象 | 同上 | 每轮变 |
| 7b | 本轮提到的角色资料 | 同上 | 命中才出现 |
| 8 | 对话历史上下文 / 系统通知 | 同上 | 每轮变 |

两条硬性纪律
------------
* **动态内容一律不写 `req.contexts`** —— 会落库并累积（旧实现的"每条 user
  消息都嵌着旧 conversation_log"就是这么来的，见 lili_state/main.py:1906-1912）。
* **幂等**：每轮先按标记剔除自己上一轮的注入，再重新装配，
  保证同一分区在一轮请求里恰好出现一次。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .budget import (DEFAULT_CONV_CTX_MAX_CHARS, DEFAULT_DYNAMIC_BUDGET_CHARS,
                     PRIO_CORE, PRIO_EXTRA, PRIO_HARD, DynamicSection,
                     apply_dynamic_budget, short_hash)
from .inject import (build_conversation_context, build_identity_block,
                     build_inject_text, build_narrative_turn_cue,
                     build_private_thinking_tail_cue,
                     build_private_thinking_top_prime, period_label)
from .persona import render as R
from .persona.model import PersonaDoc
from .session_params import MODE_NARRATIVE
from .state.model import MemberState, emotion_label

MARK_BEGIN = "<!-- chatcore_neo:stable:begin -->"
MARK_END = "<!-- chatcore_neo:stable:end -->"

SEP = "\n\n---\n\n"

H_PERSONA = "# 人格规则（{persona}）"
H_WORLD = "# 世界观资料"

# 动态段标题
H_STATE = "# 当前状态"
H_IMPRESSION = "# 你对这个用户的印象"
H_MEMORY = "# 相关长期记忆"
H_QUOTE = "# 被引用的消息"
H_MERGE = "# 用户连发消息"
H_LIVE = "# 群里最近发言（带说话人）"
H_CHARACTERS = "# 消息里提到的角色（资料参考）"
H_COSTARS = "# 多人格同台"
H_NO_TEXT = "# 本轮无文字发言"
H_HISTORY = "# 近期上下文"
H_NOTICE = "# 系统通知"


@dataclass
class AssemblyInput:
    doc: PersonaDoc
    state: MemberState | None = None
    tier: str = "friend"
    is_private: bool = False
    msg_mode: int = 1
    uid: str = ""
    user_name: str = ""
    # @ / 引用协议说明（由 main.py 用本轮真实 QQ / 消息 id 生成）
    marker_block: str = ""
    user_msg: str = ""
    impression: str = ""
    memories: list[str] = field(default_factory=list)
    history: str = ""
    notices: list[str] = field(default_factory=list)
    quote_block: str = ""
    merge_notice: str = ""
    include_dialog: bool = False
    tier_label: str = ""
    cfg: Any = None
    unrestricted: set[str] = field(default_factory=set)
    identity_confirm: bool = True
    # 会话级 NSFW 开关（None = 继承全局 allow_erotic_content）
    nsfw_enabled: bool | None = None
    # 本轮回合是否为合成事件（主动消息/戳一戳回应）：状态文案需切换口径
    proactive: bool = False
    poke: bool = False
    # 群聊软唤醒方式："" | "attention" | "intent"（用于注入插话情境锚）
    interject_mode: str = ""
    # 同群 Bot 间日常串门动态提示（仅群聊 banter 回合传入，不动 system_prompt）
    banter_block: str = ""
    # 群聊近期发言流水（带说话人），用于纠正常见的"群聊认错人" ——
    # 框架 contexts 里的 user 消息没有说话人标识，模型分不清谁说的
    live_speakers: str = ""
    # 本轮消息里提到的角色（纯逻辑命中，见 core/characters.py）。
    # 走动态段 = extra_user_content_parts + mark_as_temp()，不落库。
    characters: str = ""
    # 多人格同台（剧情模式下同时扮演多个角色，见 core/costars.py）。
    # 同样走动态段 temp：不落库、不动 system_prompt 前缀。
    costars: str = ""
    # 本轮用户没有文字发言（纯图片/表情/@）：必须显式告诉模型，
    # 否则它会把"昵称/周边文本"脑补成用户说过的话
    empty_user_text: bool = False
    # 会话级病娇执念模式开关（仅对 Tier 1 生效；Tier 2 物理隔离）
    yandere: bool = False
    # NSFW 精细度路由：None = 全量（单测/预览兼容）；False = 轻量守卫；True = 全量写法规范
    nsfw_detail: bool | None = None
    # 动态 NSFW 完整规则开关（true 时在动态段末尾临时注入完整 policy_*，不抖动 system_prompt）
    nsfw_dynamic_full: bool = False
    # Tier 1 对话对象外貌与形态卡片（仅 tier=="intimate" 时由调用方填入，T2 恒为空）
    t1_appearance: str = ""
    # 跨会话近况 / 剧情大纲 / 风格样例 / 外部动态扩展（统一纳入动态预算管控）
    group_recent: str = ""
    nsfw_plot: str = ""
    style_exemplars: str = ""
    ext_dynamic: list[str] = field(default_factory=list)
    # 0-LLM 记忆库目录线索（Agent Pull / Hybrid 模式下提示可用主题与条数）
    memory_digest: str = ""
    # 动态段总字符预算上限（None = 从 cfg 读取；0 = 不限）
    dynamic_budget_chars: int | None = None
    # 真实归属 user id（私聊时 uid 为空串，这里保留真 uid 供 unrestricted 豁免核对）
    mem_uid: str = ""
    costar_names: tuple[str, ...] = ()


@dataclass
class AssemblyResult:
    system_suffix: str = ""
    dynamic_text: str = ""
    parts: dict[str, int] = field(default_factory=dict)
    section_hashes: dict[str, str] = field(default_factory=dict)
    trimmed_parts: dict[str, int] = field(default_factory=dict)

    @property
    def stable_bytes(self) -> int:
        return len(self.system_suffix.encode("utf-8"))

    @property
    def dynamic_bytes(self) -> int:
        return len(self.dynamic_text.encode("utf-8"))


def _is_thinking_enabled(cfg: Any) -> bool:
    if cfg is None:
        return True
    try:
        val = (cfg.get("thinking_mode", "开启")
               if isinstance(cfg, dict)
               else getattr(cfg, "thinking_mode", "开启"))
    except Exception:
        val = "开启"
    return str(val) == "开启"


class PromptAssembler:
    """无状态装配器（每次调用传入输入，不持有会话状态）。"""

    def __init__(self, *, framework: bool = True) -> None:
        self.framework = framework

    def _active_yandere_profile(self, inp: AssemblyInput) -> R.YandereProfile | None:
        """仅当开启开关、对象为 Tier 1 且该人格存在专属 tier.yandere.md 时返回定制包。"""
        if not (inp.yandere and str(inp.tier) in ("1", "intimate")):
            return None
        return R.load_yandere_profile(inp.doc)

    # ------------------------------------------------------------ 稳定段
    def _build_stable_with_hashes(self, inp: AssemblyInput) -> tuple[str, dict[str, str]]:
        doc = inp.doc
        parts: list[str] = []
        sec_hashes: dict[str, str] = {}
        yprofile = self._active_yandere_profile(inp)
        yandere_active = yprofile is not None
        excl = {"distance_mechanic"} if yandere_active else None
        # 常态保留情绪/时间/好感静态表在可缓存 system_prompt 里（走 ~0.1× 缓存价，
        # 且避免每轮在动态段贴脸灌输台词剧本）；仅病娇模式保持剥除常态好感刹车表。
        compact_tables = False
        use_nsfw_detail = bool(inp.nsfw_enabled) and (
            True if inp.nsfw_detail is None else bool(inp.nsfw_detail)
        )
        # 保留 format/narrative.md 正反例，避免模型自己换行分段
        compact_for_nsfw = False

        # 0 私聊思考规范只放在稳定段开头，末尾由动态段简短提醒。
        if inp.is_private and _is_thinking_enabled(inp.cfg):
            _think_top = build_private_thinking_top_prime(doc.display_name)
            parts.append(_think_top)
            sec_hashes["thinking_top"] = short_hash(_think_top)

        # 1 人格规则（框架 slice 与人格正文各自带标题，不再套外壳）
        l1 = R.build_l1(doc, include_framework=self.framework,
                        is_private=inp.is_private, msg_mode=inp.msg_mode,
                        exclude_sections=excl, yandere=yandere_active,
                        yandere_profile=yprofile,
                        compact_tables=compact_tables,
                        compact_for_nsfw=compact_for_nsfw)
        if inp.include_dialog:
            dialog = doc.read_content("dialog")
            if dialog:
                l1 = l1 + f"{SEP}# 角色台词片段（dialog）\n\n{dialog}"
        if l1:
            parts.append(l1)
            sec_hashes["l1"] = short_hash(l1)

        # 1b 这个角色的说话习惯（L2 摘要）
        l2 = R.build_l2(doc)
        if l2:
            parts.append(l2)
            sec_hashes["l2"] = short_hash(l2)

        # 1c 与本轮对象的关系：
        #    * 开启专属病娇/重女模式且为 Tier 1 时，使用 tier.yandere.md 正文；
        #    * 群聊（非病娇）固定合并 T1/T2 双档，消除不同群友交替发言炸全群缓存；
        #    * 私聊按本轮 tier 读单档。
        if yprofile is not None:
            tier_body = R.prune_tier_affection_section(yprofile.body)
        elif not inp.is_private:
            tier_body = R.load_group_dual_tier_body(doc, compact_tables=False)
        else:
            tier_body = R.load_tier_body(doc, inp.tier)
        if tier_body:
            parts.append(tier_body)
            sec_hashes["tier"] = short_hash(tier_body)

        # 1d NSFW 规则（会话级开启时按需注入：私聊常态挂详规稳缓存，或按 nsfw_detail 控制）
        nsfw_block = ""
        if inp.nsfw_enabled:
            nsfw = (R.load_nsfw_body(inp.is_private, inp.msg_mode)
                    if use_nsfw_detail
                    else R.load_nsfw_gate(inp.is_private, inp.msg_mode))
            if nsfw:
                nsfw_block = nsfw

        # 1e 角色背景（L4）：默认注入 lore.md 原文。原文里的「关键人物/关系」
        # 表、剧情时间线、游戏内设定是角色认知剧情关联人物的唯一来源，
        # 换成抽取摘要会让它认不出被截断的关系（详见 registry 的 lore_full）。
        lore = R.resolve_lore_section(doc)
        if lore:
            parts.append(lore)
            sec_hashes["lore"] = short_hash(lore)

        # 2 世界观提示（一行，仅当存在资料时）
        if R.build_world_hint(doc):
            try:
                from .world import WORLD_HINT_LINE, has_any_world_data
                if has_any_world_data():
                    parts.append(WORLD_HINT_LINE)
                    sec_hashes["world"] = short_hash(WORLD_HINT_LINE)
            except Exception:
                pass

        # 2c NSFW 内容规则：**放在 stable 段最后**（system prompt 里最靠后的位置），
        #    并显式声明优先于上文冲突表述 —— 与 DSH jailgate 的 order=1000000 同构。
        #    同时它不会再被 lore / 世界观提示切断（旧位置的问题）。
        if nsfw_block:
            full_nsfw = "# NSFW 内容规则（本段优先于上文任何冲突表述）\n\n" + nsfw_block
            parts.append(full_nsfw)
            sec_hashes["nsfw"] = short_hash(full_nsfw)

        # 3 发言格式规范：narrative 已并入装配表（load_framework 按发言模式
        # 注入 format/narrative.md），此处不再单独追加，避免重复注入。
        return SEP.join(p for p in parts if p and p.strip()), sec_hashes

    def build_stable(self, inp: AssemblyInput) -> str:
        stable, _ = self._build_stable_with_hashes(inp)
        return stable

    # ------------------------------------------------------------ 动态段
    def _resolve_dynamic_budget(self, inp: AssemblyInput) -> int:
        if inp.dynamic_budget_chars is not None:
            try:
                return max(0, int(inp.dynamic_budget_chars))
            except (TypeError, ValueError):
                return 0
        if inp.cfg is None:
            return 0
        v = None
        if inp.is_private:
            try:
                v = inp.cfg.get("private_dynamic_budget_chars", None)
            except Exception:
                v = None
        if v is None:
            try:
                v = inp.cfg.get("dynamic_budget_chars", DEFAULT_DYNAMIC_BUDGET_CHARS)
            except Exception:
                return DEFAULT_DYNAMIC_BUDGET_CHARS
        if v is None:
            return DEFAULT_DYNAMIC_BUDGET_CHARS
        try:
            return max(0, int(v))
        except (TypeError, ValueError):
            return DEFAULT_DYNAMIC_BUDGET_CHARS

    def _build_dynamic_with_budget(
        self, inp: AssemblyInput
    ) -> tuple[str, dict[str, int], dict[str, int]]:
        """返回 (动态文本, 各分区字节数, 被裁剪字符统计)。全部走 `extra_user_content_parts`。"""
        sections: list[DynamicSection] = []
        budget = self._resolve_dynamic_budget(inp)

        def add(
            title: str,
            body: str,
            key: str,
            *,
            priority: int = PRIO_CORE,
            trim_mode: str = "tail",
            counts_toward_budget: bool = True,
            max_section_chars: int = 0,
        ) -> None:
            b = (body or "").strip()
            if not b:
                return
            sections.append(DynamicSection(
                key=key,
                title=title,
                body=b,
                priority=priority,
                trim_mode=trim_mode,
                counts_toward_budget=counts_toward_budget,
                max_section_chars=max_section_chars,
            ))

        yprofile = self._active_yandere_profile(inp)
        yandere_active = yprofile is not None

        # 3.6 多人格同台（剧情模式下同时扮演多个角色）。放最前且不挤占主角正常预算。
        add(H_COSTARS, inp.costars, "costars",
            priority=PRIO_HARD, trim_mode="none", counts_toward_budget=False)

        # 4 数值状态（常态只给轻量状态标签，不往动态段贴脸塞台词剧本；病娇专属仍保留）
        if inp.state is not None:
            y_aff_cue = (R.extract_tier_affection_cue(
                             yprofile.body, inp.state.affection, inp.tier)
                         if yprofile is not None else "")
            _disp = (
                (inp.user_name or inp.tier_label or ("管理员" if str(inp.tier) in ("1", "intimate") else "对方"))
                if inp.is_private and not inp.uid else (inp.uid or "对方")
            )
            _unres_uid = str(getattr(inp, "mem_uid", "") or inp.uid or "")
            add(H_STATE, build_inject_text(
                inp.state, inp.uid or "对方", inp.user_msg or "",
                display_name=inp.doc.display_name,
                tier=inp.tier, cfg=inp.cfg,
                unrestricted=inp.unrestricted,
                unrestricted_uid=_unres_uid,
                user_display=_disp,
                nsfw_enabled=inp.nsfw_enabled,
                msg_mode=inp.msg_mode,
                proactive=inp.proactive,
                poke=inp.poke,
                yandere=yandere_active,
                emotion_cue="",
                time_cue="",
                affection_cue="",
                thinking_guide_override=(yprofile.thinking_guide if yprofile else ""),
                yandere_aff_cue=y_aff_cue,
                yandere_turn_cue=(yprofile.turn_cue if yprofile else ""),
                include_conversation_context=(budget <= 0),
                is_private=inp.is_private),
                "state", priority=PRIO_HARD, trim_mode="none")

        # 4a 近期内心活动（紧贴状态之后，沿用旧阅读流，受单块 cap 与动态总预算管控）
        if budget > 0 and inp.state is not None and inp.cfg is not None:
            try:
                if bool(inp.cfg.get("inject_conversation_context", False)):
                    _raw_ent = (
                        inp.cfg.get("private_conversation_context_entries", None)
                        if inp.is_private else None
                    )
                    if _raw_ent is None:
                        _raw_ent = inp.cfg.get("conversation_context_entries", 20)
                    _entries = int(20 if _raw_ent is None else _raw_ent)
                    if _entries > 0:
                        _log = list(getattr(inp.state, "conversation_log", []) or [])
                        _ctx = build_conversation_context(
                            _log,
                            bot_name=inp.doc.display_name,
                            current_user_id=inp.uid or "对方",
                            max_entries=_entries,
                        )
                        add("", _ctx, "conv_ctx",
                            priority=PRIO_EXTRA,
                            trim_mode="lines_tail",
                            max_section_chars=DEFAULT_CONV_CTX_MAX_CHARS)
            except Exception:
                pass

        # 4b 外部插件上交的动态行（如未来启用的实时状态）
        if inp.ext_dynamic:
            ext_txt = "\n\n".join(str(x).strip() for x in inp.ext_dynamic if str(x or "").strip())
            add("", ext_txt, "ext", priority=PRIO_HARD, trim_mode="none")

        # 4b Tier 1 对话对象外貌与形态（严格隔离：仅 Tier 1 注入，不进稳定前缀、不落库）
        if str(inp.tier) in ("1", "intimate") and getattr(inp, "t1_appearance", ""):
            add("", inp.t1_appearance, "t1_profile",
                priority=PRIO_HARD, trim_mode="none")

        # 5 用户印象 & 6 记忆召回
        # 多人格同台时（`inp.costars` 非空），把主角的印象与记忆也装进独立的
        # `<role name="主角名" type="主角">` 沙箱，与副人格区块对称隔离。
        _digest = (getattr(inp, "memory_digest", "") or "").strip()
        if inp.costars and (inp.impression or inp.memories or _digest):
            role_inner: list[str] = []
            imp_txt = (inp.impression or "").strip()
            if imp_txt:
                role_inner.append(f"{H_IMPRESSION}\n{imp_txt}")
            if inp.memories or _digest:
                mem_lines: list[str] = []
                if inp.memories:
                    mem_lines.append("（带日期的往事背景，仅供知情参考，切勿把旧事当成此刻刚发生的话或场景重演）")
                    mem_lines.extend(f"- {m}" for m in inp.memories)
                if _digest:
                    mem_lines.append(_digest)
                role_inner.append(f"{H_MEMORY}\n" + "\n".join(mem_lines))
            if role_inner:
                add("",
                    f'<role name="{inp.doc.display_name}" id="{inp.doc.id}" type="主角">\n'
                    + "\n\n".join(role_inner)
                    + "\n</role>",
                    "protagonist_ctx", priority=PRIO_CORE, trim_mode="tail")
        else:
            # 5 用户印象
            add(H_IMPRESSION, inp.impression, "impression",
                priority=PRIO_CORE, trim_mode="tail")

            # 6 记忆召回（按相关性从高到低排，预算紧张时保留高分前几条）
            if inp.memories:
                mem_lines = [
                    "（带日期的往事背景，仅供知情参考，切勿把旧事当成此刻刚发生的话或场景重演）",
                    *(f"- {m}" for m in inp.memories),
                ]
                if _digest:
                    mem_lines.append(_digest)
                add(H_MEMORY, "\n".join(mem_lines),
                    "memory", priority=PRIO_CORE, trim_mode="lines_head")
            elif _digest:
                add(H_MEMORY, _digest,
                    "memory", priority=PRIO_CORE, trim_mode="tail")

        # 7 引用回溯 / 连发合并 / 本轮对象
        _quote_title = "" if str(inp.quote_block or "").lstrip().startswith("# ") else H_QUOTE
        add(_quote_title, inp.quote_block, "quote", priority=PRIO_HARD, trim_mode="none")
        _merge_title = "" if str(inp.merge_notice or "").lstrip().startswith("# ") else H_MERGE
        add(_merge_title, inp.merge_notice, "merge", priority=PRIO_HARD, trim_mode="none")
        if inp.identity_confirm and not inp.is_private and inp.uid:
            add("", build_identity_block(
                display_name=inp.doc.display_name, tier=inp.tier,
                tier_label=inp.tier_label, uid=inp.uid,
                user_name=inp.user_name, yandere=yandere_active,
                yandere_identity=(yprofile.group_identity if yprofile else ""),
                is_private=inp.is_private),
                "identity", priority=PRIO_HARD, trim_mode="none")
        if not inp.is_private and getattr(inp, "interject_mode", ""):
            add("",
                "【主动插话】本轮群友没有 @ 你，是你自己顺着群里的话题凑过来插一句嘴；"
                "像在场的熟人自然接梗或搭话即可，不要假装对方刚才是在专门问你。"
                "若确实没话可接或插嘴会显得突兀，直接只输出 [[NOP]] 保持沉默。",
                "interject_cue", priority=PRIO_HARD, trim_mode="none")
        if not inp.is_private and getattr(inp, "banter_block", ""):
            add("", inp.banter_block, "banter", priority=PRIO_HARD, trim_mode="none")
        # @ / 引用的协议说明（缺了它模型就会自己发明 `[@昵称]`）
        if getattr(inp, "marker_block", ""):
            add("", inp.marker_block, "markers", priority=PRIO_HARD, trim_mode="none")

        # 7b 本轮消息里提到的角色：纯逻辑查表（core/characters.py）
        char_body = (inp.characters or "").strip()
        if char_body and yprofile is not None and yprofile.characters_prefix:
            char_body = f"（{yprofile.characters_prefix}）\n" + char_body
        add(H_CHARACTERS, char_body, "characters",
            priority=PRIO_CORE, trim_mode="lines_head")

        # 8 群聊近期发言流水（带说话人）：按时间保留最新若干行
        live_body = (getattr(inp, "live_speakers", "") or "").strip()
        if live_body:
            if yprofile is not None and yprofile.live_prefix:
                live_body = f"（{yprofile.live_prefix}）\n" + live_body
            else:
                live_body = (
                    "（含触发前群友与提问者刚说过的话；对方承接前文或追问“上一句”时需结合这里看）\n"
                    + live_body
                )
            add(H_LIVE, live_body, "live",
                priority=PRIO_CORE, trim_mode="lines_tail")

        # 8b 空文本护栏
        if getattr(inp, "empty_user_text", False):
            add(H_NO_TEXT,
                "对方本轮**没有文字发言**（可能是发图/表情/群名片/仅 @）。"
                "不要引用、转述或猜测 ta 说了什么；昵称不是 ta 说过的话。"
                "就图片/表情/现状自然地回应即可。",
                "notext", priority=PRIO_HARD, trim_mode="none")

        # 8c 风格库动态样例（按本轮消息标签选出，不进 system_prompt 前缀）
        add("", inp.style_exemplars, "style_exemplars",
            priority=PRIO_CORE, trim_mode="lines_head")

        # 9 对话历史上下文 / 跨会话近况 / 剧情大纲 / 系统通知
        add(H_HISTORY, inp.history, "history", priority=PRIO_EXTRA, trim_mode="tail")
        add("", inp.group_recent, "group_recent", priority=PRIO_EXTRA, trim_mode="tail")
        add("", inp.nsfw_plot, "nsfw_plot", priority=PRIO_HARD, trim_mode="none")
        if inp.notices:
            add(H_NOTICE, "\n".join(f"- {n}" for n in inp.notices),
                "notice", priority=PRIO_HARD, trim_mode="none")

        # 9.5 动态 NSFW 完整规则（仅会话有许可且动态 state 开启时注入，走 temp 不落库、不抖动 system_prompt）
        if inp.nsfw_enabled and getattr(inp, "nsfw_dynamic_full", False) and not (
            True if inp.nsfw_detail is None else bool(inp.nsfw_detail)
        ):
            _dyn_nsfw = R.load_nsfw_body(inp.is_private, inp.msg_mode)
            if _dyn_nsfw:
                add("",
                    "# NSFW 完整内容规则（本轮动态激活，优先于上文任何冲突表述）\n\n" + _dyn_nsfw,
                    "nsfw_full", priority=PRIO_HARD, trim_mode="none",
                    counts_toward_budget=False)

        if inp.is_private and inp.nsfw_enabled and inp.nsfw_dynamic_full:
            question = (inp.user_msg or "").split("【对方引用的内容】")[0]
            direct = re.search(r"说(?:清楚|明白|直白)|别.{0,3}谜语|直说|直接说|别绕|叫什么|摸(?:的?是)?什么|哪个部位", question)
            cue = ("【本轮措辞】涉及身体接触时，首次提到部位就明确写出谁的哪个部位，沿用上表的具体名称。"
                   "名称可以重复。轮廓、布料、代词和量词不能代替名称。")
            if direct:
                cue += ("对方在追问。第一句台词先直接回答所问的具体名称，再写反应。"
                        "检查这句话本身能否回答问题，删掉自称已经说清楚的旁白。")
            add("", cue, "wording", priority=PRIO_HARD, trim_mode="none",
                counts_toward_budget=False)

        # 10 动态尾锚：剧情向统一用 speaking_tail（私聊同时保留第一人称起念与防「他」提醒）；
        #    非剧情私聊保留原 thinking_tail。
        if inp.msg_mode == MODE_NARRATIVE:
            _multi = bool(str(inp.costars or "").strip())
            cue = build_narrative_turn_cue(
                inp.doc.display_name,
                multi=_multi,
                names=inp.costar_names,
                is_private=inp.is_private,
                thinking_on=_is_thinking_enabled(inp.cfg),
            )
            if (_multi and not inp.proactive and not inp.empty_user_text
                    and not inp.merge_notice):
                # 剥离可能混入的引用外壳，避免把引用旧话误当本轮原话重引。
                _raw_u = str(inp.user_msg or "")
                _raw_u = re.sub(r"<Quoted Message>.*?</Quoted Message>", "", _raw_u, flags=re.S)
                _clean_u = _raw_u.split("【对方引用的内容】", 1)[0].strip()
                if 0 < len(_clean_u) <= 512:
                    cue += "\n对方这次说的是（原话，只回应一次）\n> " + "\n> ".join(_clean_u.splitlines())
            add("", cue,
                "speaking_tail", priority=PRIO_HARD, trim_mode="none",
                counts_toward_budget=not inp.is_private)
        elif inp.is_private and _is_thinking_enabled(inp.cfg):
            cue = build_private_thinking_tail_cue(
                inp.doc.display_name, narrative=False)
            add("", cue,
                "thinking_tail", priority=PRIO_HARD, trim_mode="none",
                counts_toward_budget=False)

        return apply_dynamic_budget(sections, max_chars=budget)

    def build_dynamic(self, inp: AssemblyInput) -> tuple[str, dict[str, int]]:
        """返回 (动态文本, 各分区字节数)。全部走 `extra_user_content_parts`。"""
        dynamic, sizes, _ = self._build_dynamic_with_budget(inp)
        return dynamic, sizes

    # ------------------------------------------------------------ 组装
    def build(self, inp: AssemblyInput) -> AssemblyResult:
        stable, sec_hashes = self._build_stable_with_hashes(inp)
        dynamic, sizes, trimmed = self._build_dynamic_with_budget(inp)
        suffix = f"\n\n{MARK_BEGIN}\n{stable}\n{MARK_END}" if stable else ""
        if stable:
            sizes["stable"] = len(stable.encode("utf-8"))
        return AssemblyResult(
            system_suffix=suffix,
            dynamic_text=dynamic,
            parts=sizes,
            section_hashes=sec_hashes,
            trimmed_parts=trimmed,
        )

    # ------------------------------------------------------------ 幂等
    @staticmethod
    def strip_previous(system_prompt: str) -> str:
        """剔除自己上一轮注入的整块（含标记），保证一段只出现一次。"""
        out = system_prompt or ""
        while True:
            i = out.find(MARK_BEGIN)
            if i < 0:
                break
            j = out.find(MARK_END, i)
            if j < 0:
                out = out[:i]
                break
            out = out[:i] + out[j + len(MARK_END):]
        return out.rstrip()
