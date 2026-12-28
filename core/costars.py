# -*- coding: utf-8 -*-
"""多人格同台：会话级「额外登场人格」（副人格）。

语义
----
一个会话除了主角色，还能让若干**副人格**同时登场，由主模型一并扮演。
与旧 lili_state 的「多人同台」同源，但按本插件结构重写：

* **仅在剧情模式下生效**：会话生效发言模式为 `MODE_NARRATIVE`（见
  `core/session_params.py`）时才注入；切到「纯信息」自动静默、配置保留。
  闸门在 `main.on_llm_request`，本模块只负责存取与渲染。
* **写法纪律**：副人格规则每轮以 `extra_user_content_parts + mark_as_temp()`
  注入**动态段**（`PromptAssembler` 的 `costars` 分区）——绝不进
  `req.contexts`、也不进 `system_prompt` 前缀，因此不落对话记录、不破坏缓存。
* **不重复框架**：主装配已注入一份通用框架，副人格只渲染自身的
  「人格正文 + 说话习惯摘要」（`include_framework=False`）。

数据：`state/_session_costars.json`，`{"<umo>": ["<persona_id>", ...]}`。
"""
from __future__ import annotations

from typing import Any, Iterable

from .inject import affection_feel, depravity_feel, lewdness_feel
from .output import speaker_header_re
from .paths import STATE_DIR
from .persona import render as R
from .sessionmap import JsonMap
from .state.model import emotion_label

H_COSTARS = "# 多人格同台"

# 配置 `costar_max` 之外的硬上限兜底（防止坏配置把上下文撑爆）
HARD_MAX = 8


def _norm(pids: Iterable[Any] | None) -> list[str]:
    """去重 + 去空 + 保序。"""
    out: list[str] = []
    for p in pids or []:
        s = str(p or "").strip()
        if s and s not in out:
            out.append(s)
    return out


class CoStarStore:
    """会话 → 副人格 id 列表（落盘即原子写）。"""

    def __init__(self, path=None) -> None:
        self.map = JsonMap(path or (STATE_DIR / "_session_costars.json"))

    # ------------------------------------------------------------ 读
    def cast_of(self, umo: str) -> list[str]:
        try:
            v = self.map.get(umo)
        except Exception:
            return []
        return _norm(v) if isinstance(v, list) else []

    def all(self) -> dict[str, list[str]]:
        try:
            items = self.map.items()
        except Exception:
            return {}
        out: dict[str, list[str]] = {}
        for k, v in items:
            val = _norm(v) if isinstance(v, list) else []
            if val:
                out[str(k)] = val
        return out

    # ------------------------------------------------------------ 写
    def set(self, umo: str, pids: Iterable[Any] | None) -> list[str]:
        val = _norm(pids)
        if val:
            self.map.set(umo, val)
        else:
            self.map.pop(umo)
        return val

    def add(self, umo: str, pid: str) -> list[str]:
        return self.set(umo, [*self.cast_of(umo), pid])

    def remove(self, umo: str, pid: str) -> list[str]:
        return self.set(umo, [p for p in self.cast_of(umo) if p != pid])

    def clear(self, umo: str) -> list[str]:
        return self.set(umo, [])


# ---------------------------------------------------------------- 渲染与拆包

def strip_leading_speaker(text: str, names: Iterable[str] | None) -> tuple[str, str]:
    """剥离段首已知角色名牌（`【角色名】` / `[角色名]`），返回 `(角色名, 剩余正文)`。"""
    raw = str(text or "")
    rx = speaker_header_re(names)
    if rx is None or not raw:
        return "", raw
    lead_len = len(raw) - len(raw.lstrip())
    m = rx.match(raw, lead_len)
    if m is None:
        return "", raw
    name = m.group(0).strip().strip("【】[] \t")
    rest = raw[m.end():].lstrip()
    return name, rest


def _costar_state_block(doc: Any, st: Any, *, tier: str,
                        nsfw_enabled: bool, aff_cue: str = "") -> str:
    """渲染副人格自身的体感状态区块（去裸数值，与主角同口径）。"""
    if st is None:
        return ""
    try:
        aff = int(getattr(st, "affection", 65))
        emo = int(getattr(st, "emotion", 100))
        lewd = int(getattr(st, "lewdness", 20))
        dep = int(getattr(st, "depravity", 0))
    except (TypeError, ValueError):
        return ""
    aff_txt = affection_feel(aff, tier or "intimate")
    if aff_cue:
        aff_txt = f"{aff_txt}（{aff_cue}）"
    lines = [
        f"- 心情：{emotion_label(emo)}",
        f"- 对眼前这个人的感觉：{aff_txt}",
    ]
    if nsfw_enabled:
        body = lewdness_feel(lewd)
        dep_txt = depravity_feel(dep)
        if dep_txt:
            body = f"{body}，{dep_txt}"
        lines.append(f"- 身体感受：{body}")
    return f"### 当前感受（仅 {doc.display_name} 自身状态）\n" + "\n".join(lines)


def build_block(main_doc: Any, costar_docs: Iterable[Any] | None, *,
                msg_mode: int = 1, is_private: bool = True,
                tier: str = "",
                nsfw_enabled: bool = False,
                costar_states: dict[str, Any] | None = None,
                costar_memories: dict[str, list[str]] | None = None,
                costar_impressions: dict[str, str] | None = None,
                include_lore_brief: bool = True) -> str:
    """渲染同台动态段正文；无副人格时返回空串（=不注入）。

    走 `build_l1(include_framework=False)` + `build_l2()`：只带副人格自身的
    正文/外貌与说话习惯，框架规则不再重复（主装配已注入一份）。
    按需附带副人格自己的关系档位规则（`tier.*.md`）、精简状态与背景摘要。
    每个副人格封装进独立 `<role>` 沙箱区块，附带其专属记忆与用户印象，
    防止单脑扮演时记忆与印象跨角色串台。
    """
    docs = [d for d in (costar_docs or []) if d is not None]
    if not docs or main_doc is None:
        return ""
    main_name = str(getattr(main_doc, "display_name", "") or main_doc.id)
    names = [str(getattr(d, "display_name", "") or d.id) for d in docs]
    all_tags = "、".join(f"【{n}】" for n in [main_name, *names])
    ex = names[0]
    if msg_mode == 1:
        fmt_rule = (
            f"多人同台发言格式：动作块写（描写），语言块直接写台词，自然换行、自由排列。"
            f"只在**开始说话或换人开口时**写一次【角色名】（合法名牌：{all_tags}；"
            f"例如【{ex}】台词），同一人连说多句无需重复写名牌；"
            "动作里提到别人不会改变说话人；"
            "即使是第一个开口的人或刚写过她的（动作）括号，开始说话、换人或换回来开口前都必须写一次【角色名】（别靠动作里的名字省略）；"
            "**本轮只做动作没开口的角色只写（描写），不要加【角色名】**。"
        )
    else:
        fmt_rule = (
            f"多人同台发言格式：**每条发言都以【角色名】开头**（合法名牌：{all_tags}；"
            f"例如【{ex}】（神态/动作）台词），不同角色可自然接话互动、按剧情需要出场，不必机械每轮挨个轮流点名。"
        )
    head = "\n".join([
        f"本次对话你**同时扮演**主角「{main_name}」"
        f"和额外角色：{'、'.join(names)}。",
        "以下每个角色的设定各自生效；请严格区分各自的身份、口吻、性格与称呼体系，"
        "不要在同一个角色的话里混入另一个角色。",
        "**记忆与印象严格隔离**：每个角色只能使用自己 `<role>` 区块内的状态、记忆与印象，"
        "严禁把主角或其他角色的私密记忆、图谱事实或态度借用到别的角色身上。",
        fmt_rule,
        "思考时按各自口吻顺着当下反应简短接力起念，不要在思考里列数值、字数或格式核对清单。",
    ])
    state_map = costar_states or {}
    mem_map = costar_memories or {}
    imp_map = costar_impressions or {}
    parts = [head]
    for d in docs:
        body = R.build_l1(d, include_framework=False,
                          is_private=is_private, msg_mode=msg_mode)
        l2 = R.build_l2(d)
        inner = [x for x in (body, l2) if x and x.strip()]
        cst = state_map.get(d.id)
        aff_cue = ""
        if tier:
            tier_body = R.load_tier_body(d, tier)
            if tier_body:
                if cst is not None:
                    aff_cue = R.extract_tier_affection_cue(
                        tier_body, int(getattr(cst, "affection", 65)), tier)
                    tier_body = R.prune_tier_affection_section(tier_body)
                if tier_body and tier_body.strip():
                    inner.append(tier_body.strip())
        if cst is not None:
            st_blk = _costar_state_block(
                d, cst, tier=tier, nsfw_enabled=nsfw_enabled, aff_cue=aff_cue)
            if st_blk:
                inner.append(st_blk)
        if include_lore_brief:
            lore = getattr(d, "lore", None)
            brief = lore.brief() if lore is not None and hasattr(lore, "brief") else ""
            if brief and brief.strip():
                inner.append(f"### 角色背景摘要（{d.display_name}）\n{brief.strip()}")
        imp = str(imp_map.get(d.id, "") or "").strip()
        if imp:
            inner.append(f"### 你对这个用户的印象（仅 {d.display_name} 可见）\n{imp}")
        mems = [str(m).strip() for m in (mem_map.get(d.id) or []) if str(m).strip()]
        if mems:
            inner.append(
                f"### 相关长期记忆（仅 {d.display_name} 亲历/可见，自然融入即可）\n"
                + "\n".join(f"- {m}" for m in mems)
            )
        seg = "\n\n".join(inner)
        if seg:
            parts.append(
                f'<role name="{d.display_name}" id="{d.id}" type="副人格">\n'
                f"## 额外角色：{d.display_name}（{d.id}）\n\n{seg}\n</role>"
            )
    return "\n\n".join(p for p in parts if p and p.strip())
