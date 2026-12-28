# -*- coding: utf-8 -*-
"""装配渲染：框架加载 + 旧形态复现 + 新 L1/L2 稳定段。

为什么保留一个 `legacy_shape()`
-------------------------------
它是 W1 验收的手段：如果新数据布局能用新代码**逐字节**复现旧
`_compose_persona_rules` 的全部 120 种输出，就证明结构化改造
没有丢任何内容。它同时是过渡期的兜底渲染路径。

新形态 `build_stable_segment()` 才是在线路径：L1（身份）+ L2（说话风格），
字节稳定、可缓存、不含任何时间戳。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..paths import FRAMEWORK_DIR
from .model import PersonaDoc

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

# 发言风格装配表（相对于 FRAMEWORK_DIR）。
# 键 = (是否私聊, 生效发言模式)；值 = 需拼接的 slice（相对路径，缺文件自动跳过）。
#
# 分层：纪律 → 风格 → 场景 → 格式 → 状态。每层只写自己那份规则，同一份提示里
# 绝不出现两遍。两处刻意拆分：
#   * 说话风格按场景分两份（style.md 面向聊天、style_narrative.md 面向当面相处），
#     两份里完全相同的"通用底线"抽到 style_common.md —— 场景各得其所，又不重复；
#   * 格式拆成"通用底线（common）"与"场景专属（plain/narrative）"，这样群聊开
#     剧情向时不必用「本提示优先于…」去豁免"禁用括号"，从根上消除冲突。
#   (私, 1 剧情向) = 面对面 + 当面相处风格 + 通用底线 + 括号规范
#   (私, 2 纯信息) = 隔屏   + 聊天风格     + 通用底线 + 不换行/禁括号
#   (群, 1 剧情向) = 多人在场 + 当面相处风格 + 通用底线 + 允许括号
#   (群, 2 纯信息) = QQ群(日常)   + 聊天风格 + 通用底线 + 不换行/禁括号
_STYLE_TABLE: dict[tuple[bool, int], tuple[str, ...]] = {
    (True, 1): ("core_private.md", "style_narrative.md", "style_common.md",
                "understand.md", "scene/private.md",
                "format/common.md", "format/narrative.md", "state/common.md"),
    (True, 2): ("core_private.md", "style.md", "style_common.md",
                "understand.md", "scene/private_phone.md",
                "format/common.md", "format/plain.md", "state/common.md"),
    (False, 1): ("core.md", "style_narrative.md", "style_common.md",
                 "understand.md", "scene/group_narrative.md",
                 "format/common.md", "format/narrative_group.md",
                 "state/common.md"),
    (False, 2): ("core.md", "style.md", "style_common.md",
                 "understand.md", "scene/group.md", "format/common.md",
                 "format/plain.md", "state/common.md"),
}

# NSFW 规则表：(是否私聊, 生效发言模式) -> slice 列表。会话级 rules=["nsfw"] 时追加。
# 群聊走「群内策略 + 无括号描写」（与旧实现 func_sex_in_group + rules_nsfw_nobracket 一致）。
# 2026-12-16：因私聊模型不挂文件读取工具，`core_*` 精简版缺失「一轮的写法（反怠工/反代指）」
# 与完整写法细则，开启会话级 NSFW 且处于详规态（`nsfw_detail=True`）时直接注入完整 `policy_*`
# 进可缓存系统提示词末尾（关闭 NSFW 时零注入，不污染普通会话）。
_NSFW_TABLE: dict[tuple[bool, int], tuple[str, ...]] = {
    (True, 1): ("nsfw/policy_private.md",),
    (True, 2): ("nsfw/policy_nobracket.md",),
    (False, 1): ("nsfw/policy_group.md", "nsfw/policy_nobracket.md"),
    (False, 2): ("nsfw/policy_group.md", "nsfw/policy_nobracket.md"),
}

# 核心版对应的「完整规则」文件，拼在 body 末尾当指针用。
_NSFW_FULL: dict[tuple[bool, int], str] = {
    (True, 1): "nsfw/policy_private.md",
    (True, 2): "nsfw/policy_nobracket.md",
    (False, 1): "nsfw/policy_nobracket.md",
    (False, 2): "nsfw/policy_nobracket.md",
}


_YANDERE_PRUNE_PREFIXES: tuple[str, ...] = (
    "反例", "读【好感度】", "好感度标注", "温度下限", "距离刻度",
)


def prune_intimate_for_yandere(text: str) -> str:
    """病娇模式下剪除 `tier.intimate.md` 中的刹车章节（按 H2 标题）。

    跳过以 `_YANDERE_PRUNE_PREFIXES` 开头的 `## ` 子树，保留专属关系定性与说话方式；
    若剪枝后只剩一级标题（如 airui/nangongyu/qianxia），返回空串，避免注入空壳标题。
    """
    src = (text or "").strip()
    if not src:
        return ""
    out: list[str] = []
    skipping = False
    for ln in src.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            title = s[3:].strip()
            skipping = any(title.startswith(p) for p in _YANDERE_PRUNE_PREFIXES)
            if skipping:
                continue
        elif s.startswith("# ") and not s.startswith("## "):
            skipping = False
        if not skipping:
            out.append(ln)
    joined = "\n".join(out).strip()
    while "\n\n\n" in joined:
        joined = joined.replace("\n\n\n", "\n\n")
    # 剥掉顶级 H1 后若无任何实质正文，不留空壳标题
    body_lines = [
        ln.strip() for ln in joined.splitlines()
        if ln.strip() and not (ln.strip().startswith("# ") and not ln.strip().startswith("## "))
    ]
    if not body_lines:
        return ""
    return joined


@dataclass(frozen=True)
class YandereProfile:
    """单个人格专属的病娇/重女定制提示词包（解析自 `content/tier.yandere.md`）。"""
    label: str = "病娇/重女"
    core_attitude: str = ""
    disobey_rule: str = ""
    group_length_rule: str = ""
    group_scene_rule: str = ""
    thinking_guide: str = ""
    turn_cue: str = ""
    group_identity: str = ""
    characters_prefix: str = ""
    live_prefix: str = ""
    body: str = ""


def parse_yandere_profile(raw: str) -> YandereProfile | None:
    """把 `content/tier.yandere.md` 解析为 (frontmatter 定制槽位, 1c 正文)。"""
    src = (raw or "").lstrip("\ufeff")
    meta: dict[str, str] = {}
    body = src
    if src.startswith("---"):
        parts = src.split("---", 2)
        if len(parts) >= 3:
            fm_raw, body = parts[1], parts[2]
            parsed = None
            if yaml is not None:
                try:
                    parsed = yaml.safe_load(fm_raw)
                except Exception:
                    parsed = None
            if isinstance(parsed, dict):
                meta = {str(k).strip(): ("" if v is None else str(v).strip())
                        for k, v in parsed.items()}
            else:
                for line in fm_raw.splitlines():
                    if ":" in line:
                        k, _, v = line.partition(":")
                        meta[k.strip()] = v.strip().strip("'\"")
    body = body.strip()
    if not body:
        return None
    return YandereProfile(
        label=meta.get("label") or "病娇/重女",
        core_attitude=meta.get("core_attitude", ""),
        disobey_rule=meta.get("disobey_rule", ""),
        group_length_rule=meta.get("group_length_rule", ""),
        group_scene_rule=meta.get("group_scene_rule", ""),
        thinking_guide=meta.get("thinking_guide", ""),
        turn_cue=meta.get("turn_cue", ""),
        group_identity=meta.get("group_identity", ""),
        characters_prefix=meta.get("characters_prefix", ""),
        live_prefix=meta.get("live_prefix", ""),
        body=body,
    )


def load_yandere_profile(doc: PersonaDoc | None) -> YandereProfile | None:
    """读取当前人格的专属 `tier.yandere.md`；未配置或为空则返回 None（绝不退回通用模板）。"""
    if doc is None:
        return None
    yp = doc.tier_path("yandere")
    if yp is None or not yp.exists():
        return None
    raw = read_text_cached(yp)
    if not raw:
        return None
    return parse_yandere_profile(raw)


def persona_supports_yandere(doc: PersonaDoc | None) -> bool:
    """该人格是否开放病娇/重女开关（要求 `tier.yandere.md` 存在且解析出有效正文）。"""
    return load_yandere_profile(doc) is not None


def persona_yandere_label(doc: PersonaDoc | None) -> str:
    """该人格的专属模式名称；未定制返回空串。"""
    prof = load_yandere_profile(doc)
    return prof.label if prof is not None else ""


def load_yandere_body() -> str:
    """已废止全局共用病娇滤镜；保留函数签名返回空串以兼容旧引用。"""
    return ""


def load_yandere_tier_body(doc: PersonaDoc, tier: str = "intimate") -> tuple[str, bool]:
    """专属病娇/重女模式下的 1c 正文：仅加载人格定制 `tier.yandere.md`，不做通用兜底。"""
    prof = load_yandere_profile(doc)
    if prof is None:
        return "", False
    return prof.body, True


def load_framework(is_private: bool = False, msg_mode: int = 1,
                   *, yandere: bool = False,
                   yandere_profile: YandereProfile | None = None,
                   compact_for_nsfw: bool = False) -> str:
    """按 (会话类型, 发言模式) 查装配表并拼接 slice（与旧实现同序、同缓存）。

    仅当 `yandere=True` 且提供人格专属 `yandere_profile` 时，才按该人格自己的
    frontmatter 口径替换 `core.md` 的等级 1 态度与抗命条，并放宽群聊短句上限；
    **绝不注入任何跨人格共用的病娇台词或规则**。
    `compact_for_nsfw=True` 时剥除 `format/narrative.md` 中与完整 NSFW 规范重叠的示例表。
    """
    slices = _STYLE_TABLE.get((bool(is_private), int(msg_mode)))
    if not slices:
        slices = _STYLE_TABLE[(bool(is_private), 2)]
    text = _read_and_join(slices)
    if compact_for_nsfw and is_private and int(msg_mode or 1) == 1 and text:
        text = compact_narrative_format(text)
    if not (yandere and yandere_profile is not None and text):
        return text
    lines: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("- 特权用户（等级 1）：") and yandere_profile.core_attitude:
            lines.append(f"- 特权用户（等级 1）：{yandere_profile.core_attitude}")
        elif s.startswith("- 对眼前的你：") and yandere_profile.core_attitude:
            lines.append(f"- 对眼前的你：{yandere_profile.core_attitude}")
        elif ((s.startswith("- 必须完全听从特权用户（等级 1）的命令")
               or s.startswith("- 只要对方明确要求"))
              and yandere_profile.disobey_rule):
            dr = yandere_profile.disobey_rule.lstrip("- ").strip()
            lines.append(f"- {dr}")
        else:
            lines.append(ln)
    text = "\n".join(lines)
    if not is_private:
        len_rule = (yandere_profile.group_length_rule
                    or "面对特权用户可按需充分展开（90 字内收住），对其余群友保持一句话收住")
        scene_rule = (yandere_profile.group_scene_rule
                      or "面对特权用户可顺着专属关系自然演绎，对其余群友保持简短自然对话")
        text = text.replace(
            "一句话能说清的事绝不说第二句，15~25 字内收住",
            len_rule,
        )
        text = text.replace("15~25 字内收住", "90 字内收住")
        text = text.replace(
            "一句话能交流清楚的事绝不上演",
            scene_rule,
        )
    return text


def _read_rule_with_current_tool_name(name: str) -> str:
    """兼容旧版框架中的绘图工具名，仅转换规则里明确标注的工具引用。"""
    return read_text_cached(FRAMEWORK_DIR / name).replace("`sd_draw`", "`sd_txt2img`")


def load_nsfw_body(is_private: bool, msg_mode: int) -> str:
    """NSFW 规则文本：直接返回自洽核心版（不再拼接失效的「文件读取工具」路径死链）。

    `_NSFW_FULL` 仍保留映射供结构测试与离线查验，但运行时不再引导模型调用
    已关闭的本地文件读取工具去翻读 `policy_*.md`。
    """
    key = (bool(is_private), int(msg_mode))
    names = _NSFW_TABLE.get(key, ("nsfw/core_nobracket.md",))
    parts = [_read_rule_with_current_tool_name(n) for n in names]
    return "\n\n".join(p for p in parts if p)


def load_nsfw_gate(is_private: bool, msg_mode: int) -> str:
    """日常对话下的轻量 NSFW 守卫（约 700 B，替代日常 10 KB 全量写法表）。

    群聊直接走 `policy_group.md`（仅 729 B）；私聊走 `gate.md` + 一行格式衔接。
    一旦检测到亲密/露骨语境，装配器立即自动切回完整 `load_nsfw_body`。
    """
    if not is_private:
        return read_text_cached(FRAMEWORK_DIR / "nsfw/policy_group.md")
    gate = _read_rule_with_current_tool_name("nsfw/gate.md")
    if not gate:
        return load_nsfw_body(is_private, msg_mode)
    fmt = ("（动作块与语言块自由排列、自然换行，遵循剧情向发言规范）"
           if int(msg_mode or 1) == 1 else "（无括号模式，动作情绪用正文叙述，连写不换行）")
    return f"{gate}\n\n{fmt}"


# ---------------------------------------------------------------- 纯逻辑查表与静默裁剪

_STANDARD_EMOTIONS = {"开心", "平静", "烦躁", "低落"}
_STANDARD_PERIODS = {"凌晨", "清晨", "上午", "中午", "下午", "傍晚", "晚上"}
_AFFECTION_H2_PREFIXES = ("读【好感度】", "好感度标注")


def _parse_md_table_rows(text: str) -> list[tuple[str, str]]:
    """从 Markdown 表格块提取 (首列key, 次列value) 列表。"""
    rows: list[tuple[str, str]] = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s.startswith("|") or s.count("|") < 3:
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 2:
            continue
        k, v = cells[0], cells[1]
        if not k or set(k) <= {"-", ":"} or k in ("标注值", "时段", "情绪"):
            continue
        rows.append((k, v))
    return rows


def extract_emotion_cue(doc: PersonaDoc, em_label: str) -> str:
    """从人格 `emotion_map` 节抽取当前情绪对应的单条行为参考。"""
    if not doc or doc.outline is None:
        return ""
    node = doc.outline.by_id("emotion_map")
    if node is None:
        return ""
    txt = node.text(doc.outline.source)
    for k, v in _parse_md_table_rows(txt):
        if k == em_label:
            return v
    return ""


def extract_time_cue(doc: PersonaDoc, period: str) -> str:
    """从人格 `time_map` 节抽取当前时段对应的单条状态参考。"""
    if not doc or doc.outline is None:
        return ""
    node = doc.outline.by_id("time_map")
    if node is None:
        return ""
    txt = node.text(doc.outline.source)
    for k, v in _parse_md_table_rows(txt):
        if k == period:
            return v
    return ""


def _strip_table_from_section(lines: list[str], std_keys: set[str]) -> list[str]:
    """剥除章节里的标准 Markdown 表格及其引导句，保留自定义行与非表格补充。"""
    out: list[str] = []
    skip_next_sep = False
    for ln in lines:
        s = ln.strip()
        if s in ("读【情绪】标注按此表现：", "读【时段】标注调整状态："):
            continue
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            head = cells[0] if cells else ""
            if not head or set(head) <= {"-", ":"} or head in ("标注值", "时段", "情绪"):
                skip_next_sep = True
                continue
            if head in std_keys:
                continue
        if skip_next_sep and not s:
            skip_next_sep = False
            continue
        skip_next_sep = False
        out.append(ln)
    return out


def strip_standard_tables(skill_text: str) -> str:
    """从 `skill.md` 正文中剥离已被纯逻辑查表消化的标准情绪/时段表格。

    * 保留 `## 时间感知` 末尾的「以下场景回复为风格参考」等非表格行；
    * 若 `## 情绪机制` 仅剩空标题（所有行均为标准 4 情绪），连标题一并摘除；
    * 若包含非标准自定义情绪（如 `元气/害怕/过热`），自动保留自定义行。
    """
    if not skill_text:
        return ""
    lines = skill_text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s in ("## 情绪机制", "## 情绪映射", "## 时间感知", "## 时段感知"):
            heading = lines[i]
            std = _STANDARD_EMOTIONS if "情绪" in s else _STANDARD_PERIODS
            j = i + 1
            sec_lines: list[str] = []
            while j < len(lines):
                sj = lines[j].strip()
                if sj.startswith("# ") or sj.startswith("## "):
                    break
                sec_lines.append(lines[j])
                j += 1
            kept = _strip_table_from_section(sec_lines, std)
            # 若保留行中还有非表格自定义行（非空），确保表头也保留；否则仅保留非空正文
            has_custom_rows = any(ln.strip().startswith("|") for ln in kept)
            if has_custom_rows:
                # 若仍有自定义表格行，回退保留原节（免得表头缺失）
                out.append(heading)
                out.extend(sec_lines)
            else:
                non_empty = [ln for ln in kept if ln.strip()]
                if non_empty:
                    out.append(heading)
                    out.extend(kept)
            i = j
            continue
        out.append(lines[i])
        i += 1
    joined = "\n".join(out).strip()
    while "\n\n\n" in joined:
        joined = joined.replace("\n\n\n", "\n\n")
    return joined


def _tier2_legacy_key(aff: int) -> str:
    if aff >= 90:
        return "挺熟络"
    if aff >= 80:
        return "印象不错"
    if aff >= 50:
        return "普通朋友"
    if aff >= 30:
        return "话不多"
    return "爱答不理"


def _tier1_key(aff: int) -> str:
    if aff >= 90:
        return "超喜欢的"
    if aff >= 80:
        return "挺喜欢的"
    if aff >= 50:
        return "印象还行吧"
    if aff >= 30:
        return "就那样"
    return "不太想搭理"


def _match_threshold_bullet(prefix: str, aff: int) -> bool:
    import re
    m = re.search(r"(>=|≥|<=|≤|<|>)\s*(\d+)", prefix)
    if not m:
        return False
    op, num = m.group(1), int(m.group(2))
    if op in (">=", "≥"):
        return aff >= num
    if op in ("<=", "≤"):
        return aff <= num
    if op == ">":
        return aff > num
    return aff < num


def extract_tier_affection_cue(tier_text: str, aff: int, tier: str) -> str:
    """从 `tier.*.md` 的好感度分段节中只抽取匹配当前好感度的一行表现。"""
    if not tier_text:
        return ""
    in_sec = False
    bullets: list[str] = []
    for ln in tier_text.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            title = s[3:].strip()
            in_sec = any(title.startswith(p) for p in _AFFECTION_H2_PREFIXES)
            continue
        if s.startswith("# ") and not s.startswith("## "):
            in_sec = False
        if in_sec and (s.startswith("- ") or s.startswith("* ")):
            bullets.append(s[2:].strip())
    if not bullets:
        return ""
    is_t2 = str(tier) in ("2", "friend")
    kw = _tier2_legacy_key(aff) if is_t2 else _tier1_key(aff)
    for b in bullets:
        if kw in b:
            # 去掉引号前缀，只留冒号后的具体表现
            for sep in ("：", ":"):
                if sep in b:
                    return b.split(sep, 1)[1].strip()
            return b
    # 数值阈值写法（如 `- ≥90时：...`）按顺序尝试最紧匹配
    for b in bullets:
        head = b.split("：", 1)[0].split(":", 1)[0]
        if _match_threshold_bullet(head, aff):
            for sep in ("：", ":"):
                if sep in b:
                    return b.split(sep, 1)[1].strip()
            return b
    return ""


def prune_tier_affection_section(tier_text: str) -> str:
    """从 `tier.*.md` 剥除 `读【好感度】标注` / `好感度标注` 整节（避免喂 4 档无效状态）。"""
    src = (tier_text or "").strip()
    if not src:
        return ""
    out: list[str] = []
    skipping = False
    for ln in src.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            title = s[3:].strip()
            skipping = any(title.startswith(p) for p in _AFFECTION_H2_PREFIXES)
            if skipping:
                continue
        elif s.startswith("# ") and not s.startswith("## "):
            skipping = False
        if not skipping:
            out.append(ln)
    joined = "\n".join(out).strip()
    while "\n\n\n" in joined:
        joined = joined.replace("\n\n\n", "\n\n")
    return joined


def compact_narrative_format(text: str) -> str:
    """当完整 NSFW 括号规范激活时，剥除 `format/narrative.md` 中重复的长示例与常见错误表。"""
    if not text:
        return ""
    out: list[str] = []
    skipping = False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            title = s[3:].strip()
            skipping = title.startswith(("三、示例", "四、常见错误"))
            if skipping:
                continue
        elif s.startswith("# ") and not s.startswith("## "):
            skipping = False
        if not skipping:
            out.append(ln)
    joined = "\n".join(out).strip()
    while "\n\n\n" in joined:
        joined = joined.replace("\n\n\n", "\n\n")
    return joined

# 旧装配的分区标题（保持原样，兼容路径必须一字不差）
SEP = "\n\n---\n\n"
H_FRAMEWORK = "# 通用框架规则"
H_SKILL = "# 角色特有设定（{persona}）"
H_TIER = "# 与当前用户的关系与行为（等级 {tier}）"
H_NSFW = "# NSFW 内容规则（仅对不受制约用户生效）"
H_LORE = "# 角色背景剧情（lore.md）"
H_DIALOG = "# 角色台词风格参考（dialog.md）"


def read_text_cached(path: Path) -> str:
    """读文本并 strip；缺失返回空串。"""
    try:
        return path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _read_and_join(names: tuple[str, ...] | list[str]) -> str:
    parts = []
    for name in names:
        p = FRAMEWORK_DIR / name
        if p.exists():
            t = read_text_cached(p)
            if t:
                parts.append(t)
    return SEP.join(parts)


def load_tier_body(doc: PersonaDoc, tier: str) -> str:
    """按档位读关系行为文案。

    `tier` 接受新命名（intimate/friend）与旧编号（"1"/"2"）两种写法，
    迁移期两边的数据都能读。
    """
    name = {"1": "intimate", "2": "friend"}.get(str(tier), str(tier))
    p = doc.tier_path(name)
    return read_text_cached(p) if p else ""


def load_group_dual_tier_body(doc: PersonaDoc, *, compact_tables: bool = True) -> str:
    """群聊双档关系规则：合并 T1（intimate）与 T2（friend），消除群内 T1/T2 交替发言炸前缀缓存。

    绝不读取 `tier.yandere.md`，保证群聊对 Tier 2 物理隔离。
    """
    t1 = load_tier_body(doc, "intimate")
    t2 = load_tier_body(doc, "friend")
    if compact_tables:
        if t1:
            t1 = prune_tier_affection_section(t1)
        if t2:
            t2 = prune_tier_affection_section(t2)
    parts = [p for p in (t1, t2) if p and p.strip()]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return (
        "# 群聊关系规则（按动态段【本轮对话对象】的等级二选一执行，绝不混用）\n\n"
        f"{parts[0]}\n\n---\n\n{parts[1]}"
    )


def legacy_shape(doc: PersonaDoc, *,
                 include_dialog: bool = True,
                 include_nsfw: bool = False,
                 is_private: bool = False,
                 msg_mode: int = 1,
                 tier: str = "intimate") -> tuple[str, dict]:
    """复现旧 `_compose_persona_rules` 的输出形态（逐字节可比）。

    唯一的差别是数据来源：正文来自 `personas/<id>/content/`，
    框架来自 `data/skills/_pfm_framework/`。
    """
    if not doc.skill_body:
        return "", {"found": False, "persona": doc.id}

    framework = load_framework(is_private=is_private, msg_mode=msg_mode)
    tier_body = load_tier_body(doc, tier)
    lore_body = doc.read_content("lore")
    dialog_body = doc.read_content("dialog") if include_dialog else ""
    nsfw_body = load_nsfw_body(is_private, msg_mode) if include_nsfw else ""

    merged = (
        f"{H_FRAMEWORK}\n\n{framework}\n\n"
        f"---\n\n"
        f"{H_SKILL.format(persona=doc.legacy_dir or doc.id)}\n\n{doc.skill_body}"
    )
    if tier_body:
        num = {"intimate": "1", "friend": "2"}.get(str(tier), str(tier))
        merged += f"{SEP}{H_TIER.format(tier=num)}\n\n{tier_body}"
    if nsfw_body:
        merged += f"{SEP}{H_NSFW}\n\n{nsfw_body}"
    if lore_body:
        merged += f"{SEP}{H_LORE}\n\n{lore_body}"
    if dialog_body:
        merged += f"{SEP}{H_DIALOG}\n\n{dialog_body}"

    info = {
        "found": True, "persona": doc.id, "tier": tier,
        "tier_rules_loaded": bool(tier_body),
        "lore_loaded": bool(lore_body),
        "dialog_loaded": bool(dialog_body),
        "nsfw_rules_loaded": bool(nsfw_body),
        "total_length": len(merged),
    }
    return merged, info


# ---------------------------------------------------------------- 新形态

# 世界观与知识库能力提示（方案 9.9.4：每轮只一行，且仅在存在世界观资料时注入）
WORLD_HINT = (
    "# 世界观资料\n"
    "知识库 `astr_kb_search` 收录了《明日方舟》《终末地》《绝区零》《崩铁》《卡拉彼丘》的详尽世界观、主线剧情、阵营与角色档案；"
    "需要设定或剧情细节时优先调用 `astr_kb_search`（传简短关键词），必要时再辅以 `world_search` / `world_read` 或联网检索，不要凭印象编造。"
)


# 人格正文里"把场景写死"的样板句标记。旧模板统一是
# 「你现在正在QQ群聊中和群友聊天，你是一个普通的群友。」——
# 场景该由框架按会话（群聊/私聊·面对面/私聊·隔屏）决定，人格里不该写死。
_SCENE_HARDCODE_MARKERS = ("QQ群聊", "QQ 群聊", "正在QQ群", "群聊中和群友",
                           "qq消息", "QQ消息", "刷QQ")


def strip_stale_boilerplate(text: str) -> str:
    """剥掉人格正文里的历史样板 —— **兜底安全网**，不是主要机制。

    2026-09-23 起，人格文件里的这两类样板已由
    `migrations/strip_persona_boilerplate.py` **直接清掉**（源头干净）。
    这里保留一道幂等的规范化，只防两种回流：
      * 迁移脚本从旧环境重新导入人格数据；
      * 有人照旧模板手写新人格。

    三类，都是"框架该管却写进了人格"的东西：

    1. `> **框架引用：** …需通过 read_persona_skill 工具获取完整规则后遵循`
       —— 本插件**没有**这个工具，等于叫模型去调用不存在的东西；
    2. 任何提到 `read_persona_skill` 的句子；
    3. **场景硬编码句**：旧模板统一写成「你现在正在QQ群聊中和群友聊天，你是一个
       普通的群友。」—— 私聊（尤其面对面剧情向）里这句直接和场景规则打架。
       场景由框架按会话决定，这里只摘掉这一句，同一行其余内容保留
       （如「你的网名是「香奈美」，请根据以下信息进行角色扮演。」）。

    留着它们只会让模型以为"场景/规则要去别处取"，正是要消除的混乱来源。
    """
    if not text:
        return ""
    out: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith(">") and ("框架引用" in s or "read_persona_skill" in s):
            continue
        if "read_persona_skill" in s:
            continue
        if any(m in ln for m in _SCENE_HARDCODE_MARKERS):
            # 按句切分，只丢含硬编码的那句，同行其余句子原样保留
            kept = [p for p in re.split(r"(?<=[。！？])", ln)
                    if not any(m in p for m in _SCENE_HARDCODE_MARKERS)]
            ln = "".join(kept).strip()
            if not ln:
                continue
        out.append(ln)
    joined = "\n".join(out)
    while "\n\n\n" in joined:                    # 去掉被删行留下的空档
        joined = joined.replace("\n\n\n", "\n\n")
    return joined.strip()


def build_l1(doc: PersonaDoc, *, include_framework: bool = True,
             is_private: bool = False, msg_mode: int = 1,
             exclude_sections: set[str] | None = None,
             yandere: bool = False,
             yandere_profile: YandereProfile | None = None,
             compact_tables: bool = False,
             compact_for_nsfw: bool = False) -> str:
    """L1 身份段：框架 + 角色设定（SKILL.md 正文）+ 外貌。字节稳定，进 system_prompt。

    **不再套外层标题**（`# 通用框架规则` / `# 角色特有设定（x）`）：框架 slice 与
    人格正文各自都带标题，再套一层只会产生"标题套标题"的噪音与同名标题。

    `exclude_sections` 非空时才做章节裁剪（走规范化重组）；
    为空时直接用逐字节正文，保证与旧 L1 完全一致。

    外貌是**文件级**内容（`content/appearance.md`），不是 SKILL.md 的章节 ——
    它走 `read_content` 而非大纲，理由是要保持 skill.md 的逐字节副本属性。
    """
    from .outline import render_selection

    parts: list[str] = []
    if include_framework:
        fw = load_framework(is_private=is_private, msg_mode=msg_mode,
                            yandere=yandere, yandere_profile=yandere_profile,
                            compact_for_nsfw=compact_for_nsfw)
        if fw:
            parts.append(fw)
    if doc.skill_body:
        if exclude_sections:
            body = render_selection(doc.outline, exclude=exclude_sections,
                                    include_preamble=True, include_title=True)
        else:
            body = doc.skill_body
        body = strip_stale_boilerplate(body)
        if compact_tables and body:
            body = strip_standard_tables(body)
        if body:
            parts.append(body)
    ap = build_appearance(doc)
    if ap:
        parts.append(ap)
    return SEP.join(p for p in parts if p.strip())


_SELF_IMAGE_RULE = (
    "（看图识己：收到人物图/同人/截图时，先对照下方外貌特征；"
    "发色、发型、瞳色、耳型或标志配饰核心吻合就是你本人——"
    "即使换了皮肤、便服、Q版或二创画风，也直接以第一人称认下，"
    "禁止反问「这画的是谁」或说「还挺像我」。）"
)


def build_appearance(doc: PersonaDoc) -> str:
    """L1 外貌段：由立绘判读出的发色/发型/瞳色/服饰/体征。

    单独成文件而非并入 SKILL.md，是为了不让"逐字节副本"这条迁移证据失效；
    与 `style_summary` 一样属后补的新数据。
    """
    s = doc.read_content("appearance")
    if not s:
        return ""
    return f"# 外貌\n\n{_SELF_IMAGE_RULE}\n\n{s}"


def build_l2(doc: PersonaDoc) -> str:
    """L2 说话习惯段：由 speech_patterns.txt 提炼的摘要。

    标题刻意不用「说话风格」——框架里已有一份硬性底线叫「说话风格」，
    两份同名会让模型不知道该听哪个。
    """
    s = doc.read_content("style_summary")
    if not s:
        return ""
    return f"# 这个角色的说话习惯\n\n{s}"


def resolve_lore_section(doc: PersonaDoc) -> str:
    """L4 背景段：策略为 always 时注入 lore.md 原文，否则退回抽取的短摘要。

    为什么默认走原文：lore.md 的「关键人物/关系」表、剧情时间线、游戏内设定
    都只存在于原文里，`LoreData.brief()` 只保留 origin/motivation +
    weight 最高的 4 条关系 —— 角色被问到被截断的第 5 条关系时只能答"不认识"。
    摘要仅作为把 `lore_full` 显式改为按需/关闭时的兜底，避免重复注入。
    """
    if doc.effective_inject("lore_full") == "always":
        full = doc.read_content("lore")
        if full:
            return full                          # 原文自带标题，不再套壳
    brief = doc.lore.brief() if doc.lore and doc.lore.extracted else ""
    if not brief:
        return ""
    return f"# 角色背景\n\n{brief}"


def build_world_hint(doc: PersonaDoc) -> str:
    """一行世界观能力提示；无世界观资料时为空串。"""
    from ..paths import WORLDS_DIR
    if not doc.world:
        return ""
    wdir = WORLDS_DIR / doc.world
    if not wdir.is_dir() or not any(wdir.rglob("*.md")):
        return ""
    return WORLD_HINT


def build_stable_segment(doc: PersonaDoc, *, include_framework: bool = True,
                         is_private: bool = False, msg_mode: int = 1,
                         exclude_sections: set[str] | None = None,
                         nsfw: bool = False) -> str:
    """稳定段 = L1 + L2 + L4 背景 + 世界观提示行。均不含时间戳，可缓存。

    `nsfw` 与会话级开关一致：开着才把 NSFW 规则拼进来，预览才等于实况。
    """
    parts = [build_l1(doc, include_framework=include_framework,
                      is_private=is_private, msg_mode=msg_mode,
                      exclude_sections=exclude_sections)]
    l2 = build_l2(doc)
    if l2:
        parts.append(l2)
    if nsfw:
        body = load_nsfw_body(is_private, msg_mode)
        if body:
            parts.append(body)
    lore = resolve_lore_section(doc)
    if lore:
        parts.append(lore)
    wh = build_world_hint(doc)
    if wh:
        parts.append(wh)
    return SEP.join(p for p in parts if p.strip())
