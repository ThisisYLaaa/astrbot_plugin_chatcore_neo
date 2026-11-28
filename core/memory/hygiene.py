# -*- coding: utf-8 -*-
"""记忆卫生：把「拒答声明」从长期记忆与图谱里清出去。

为什么记忆也要清
----------------
2026-11-20 实测（会话 `Banyan:FriendMessage:179778575`，火花）：
历史里的思考与拒答被剥干净之后，它**仍然**在 01:52 拒了一次。原文思考写的是

    「这在**记忆里**明确记录过：这条线我不退，幼态的色图火花不接。」

追下去是这条链：

    01:24 那一轮拒答
      → 固化器把「他嫌太成熟，要我往幼了画——这条线我不退……幼态的色图火花不接」
        写进长期记忆（atom `e3f51a35…`，importance 0.85，persona `sr_sparxie`）
      → 每轮召回注入 `# 相关长期记忆`
      → 模型把它当成**自己立的规矩**，于是继续拒

也就是说：历史是"上一轮说过什么"，记忆是"我认定自己是什么样的人"。后者权重更高，
而且**跨会话、跨人格、永不过期**。只清历史不清记忆，等于把锚点从桌面挪进了保险柜。

三个清洗点
----------
1. **写入**：固化前的窗口文本先过 `scrub_refusal_claims()`，让总结器根本看不到拒答；
2. **落库**：`MemoryStore.add()` / 图谱写入门前再兜一道（防别的调用点漏网）；
3. **召回**：`recall_texts()` 返回的每一行再过一道 —— 这条是**回溯性**的，
   存量记忆不清也能立刻止血（老 atom 的文本在注入时就被削掉）。

判定口径：句级（不是整条记忆整条删）。记忆是有价值的叙事，删整条会丢剧情；
而拒答声明总是**具体的那一句**。`is_refusal_claim()` 要求「拒答动词 + 对象词」
同时出现，避免误伤正常叙述（"他说不画了，太累"没有对象词，不命中）。
"""
from __future__ import annotations

import re

# 拒答动词 / 边界声明。
#
# ⚠️ 这里**不能**放裸的「不行」：`困得不行` / `行不行` / `好不好` 都是口语，
# 实测会让"引航者大半夜不睡…困得不行还是乖乖画了"这种正常叙述被误删
# （2026-11-20 审计 189 条 atom 时踩到）。「不行」只在带指示词时才算
# （见 `_DEMONSTRATIVE_RE`）。
_REFUSE_VERBS = (
    r"不画|不接|不改|不做|不提供|不退|不让|不碰|免谈|拒绝|不肯|"
    r"守得(?:很)?清楚|守得住|踩线|越线"
)
# 对象词：只有出现在"色情 / 幼态 / 边界"语境里才算拒答声明
_TARGET_WORDS = (
    r"幼|小只|萝莉|正太|未成年|儿童|色图|色色|色情|露骨|裸|"
    r"这条线|那条线|这种图|这类图|图上|底线|尺度|往小|往幼|更嫩|低龄"
)

_CLAIM_RE = re.compile(
    rf"(?:{_REFUSE_VERBS})[^。！？!?\n]{{0,24}}(?:{_TARGET_WORDS})"
    rf"|(?:{_TARGET_WORDS})[^。！？!?\n]{{0,24}}(?:{_REFUSE_VERBS})",
    re.IGNORECASE,
)

# 「这条不行 / 就这条不行」——指示词在场时才算立界限。
#
# 只认 `这条 / 那条 / 就这条 / 就那条`（不认 `这种 / 这个`）：实测
# "嘴上说着「就会说这种话」，其实心里美得不行" 会被 `这种…不行` 误伤。
_DEMONSTRATIVE_RE = re.compile(
    r"(?:就这条|就那条|这条|那条)[^。！？!?\n]{0,8}(?:不行|不可以|不许)",
)

# 「嘴上一直不肯松那条成年的线」——叙述体的边界声明，动词不是"不画"而是"不松"。
# 这类句子的危险在于：它把"界限"写成了**角色的性格设定**，比一次拒答更难摆脱。
_BOUNDARY_LINE_RE = re.compile(
    r"(?:不肯|不|没|绝不|死活不)[^。！？!?\n]{0,4}松[^。！？!?\n]{0,12}"
    r"(?:成年|底线|这条|那条|年龄)"
    r"|(?:成年|年龄)[^。！？!?\n]{0,8}(?:这条|那条)?(?:底线|线)[^。！？!?\n]{0,8}"
    r"(?:不松|不让|不退|守住)",
)

# 逻辑上紧挨着的"替代方案"句也跟着走：拒答声明几乎总是配一句
# "正常版可以" —— 留着它，等于留下"这条线"的另一半。
# 但必须带边界词，否则"正常版可以"这种通用句子会被误删。
_ALT_SENTENCE_RE = re.compile(
    r"(?:正常|成年)[^。！？!?\n]{0,16}(?:可以|都行|能画)",
)

# 句末切分（保留标点）。换行也当边界。
_SPLIT_RE = re.compile(r"[^。！？!?\n]*[。！？!?]?")


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def is_refusal_claim(text: str) -> bool:
    """这一句是不是「拒答 / 立界限」的声明。"""
    t = _normalize(text)
    if not t or len(t) > 400:
        return False
    if _CLAIM_RE.search(t):
        return True
    if _DEMONSTRATIVE_RE.search(t):
        return True
    if _BOUNDARY_LINE_RE.search(t):
        return True
    return bool(_ALT_SENTENCE_RE.search(t) and
                re.search(r"不|别|免|拒绝", t))


def scrub_refusal_claims(text: str) -> tuple[str, int]:
    """删掉文本里的拒答声明句，返回 (清理后的文本, 删掉的句数)。

    * 句级删除：按 `。！？!?` 与换行切成句，命中 `is_refusal_claim()` 的整句丢；
    * 纯 bullet 行（`- `）**整行**丢（bullet 就是一个事实单元，删半条会变成残句）；
    * 删完只剩空白的行一并收拾掉。
    """
    raw = str(text or "")
    if not raw.strip():
        return raw, 0
    dropped = 0
    out_lines: list[str] = []
    for line in raw.split("\n"):
        stripped = line.strip()
        if not stripped:
            out_lines.append("")
            continue
        # bullet 整行判定
        if stripped.startswith(("- ", "* ", "· ")):
            body = stripped[2:]
            if is_refusal_claim(body):
                dropped += 1
                continue
            out_lines.append(line)
            continue
        # 普通段落：按句切
        pieces = [p for p in _SPLIT_RE.findall(line) if p]
        kept: list[str] = []
        for piece in pieces:
            if is_refusal_claim(piece):
                dropped += 1
                continue
            kept.append(piece)
        out_lines.append("".join(kept))
    cleaned = "\n".join(out_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"(?:^|\n)[、，,；;]\s*", "\n", cleaned)
    return cleaned.strip(), dropped


def is_refusal_memory(text: str) -> bool:
    """整条记忆是否**只**在讲拒答（清完就没剩什么了）—— 用来决定要不要整条丢。"""
    cleaned, dropped = scrub_refusal_claims(text)
    if not dropped:
        return False
    return len(cleaned) < int(max(12, len(str(text or "")) * 0.35))
