# -*- coding: utf-8 -*-
"""输出层：分段 / 标点清理 / 标记 / 撤回取消。

分段为什么不用标记协议
----------------------
旧实现在文本里插 `§n` 标记，再由 `split_segments` 按 `§n|\\n+` 切开。
这条路有两个实际问题：
  1. **标记会漏进消息**：一旦子代理忘了删、或主 agent 自己写了 `§n`，
     它就原样发给用户。旧环境为此专门写了 `_normalize()` 去剥它。
  2. **换行与标记语义混淆**：真实换行和分段标记用同一个切分规则，
     没法区分"这里就是一段"和"这里只是换行"。

新实现改成**结构化输出**：分段子代理直接返回 JSON 数组
`["句子1", "句子2"]`（见 `core/segment_agent.py`），
数组本身就是发送用的段列表 —— 不需要标记，也不可能漏字符。

> **重建说明（2026-09-12）**：本文件曾被一次错误的批量编辑截断
> （只保留了 `_MARK_RE` 那行之前的内容，`parse_markers` / `strip_markers` /
> `clean_segments` / `split_raw` / `split_segments` / `RecallGuard` 全丢）。
> 下面这些函数是按 `tests/test_w3_w4.py` 的**行为契约** + 旧插件
> `astrbot_plugin_chatcore_lite/formatter.py` 重建的。
> 能精确重建是因为测试把每条规则都钉死了（`test_clean_*` / `test_split_*`）——
> 这次是"测试即规格"把我救回来的。

分工
----
* `split_raw()`      —— 纯切分，**内容守恒**（拼回去 == 原文），不碰标点
* `clean_segments()` —— 只做标点清理与段首延续标点合并
* `split_segments()` —— 上面两步的组合（默认清理）
* `parse_markers()`  —— 从模型输出里抽 `[[at:QQ]]` / `[[reply:消息id]]`
* `strip_markers()`  —— 把标记从正文里拿掉
* `fix_literal_mentions()` —— 模型手写 `[@昵称]` 的兜底转换
"""
from __future__ import annotations

import re
import time

# 模型输出的 At / 引用标记。
#
# **必须容错**：模型经常写坏 —— 少一个右括号（实测 `[[reply:300000002]`）、
# 用全角括号/冒号、只写一层方括号。严格只认 `[[at:x]]` 的后果是：
# 既没转成真组件，也没被剥掉，**原始标记文本直接发给用户**。
# 所以这里接受 1~2 个开括号、1~2 个闭括号、半角或全角冒号。
# `at` 后面必须是 QQ 号（纯数字）；`reply` 后面是消息 id，
# **不同平台不一定是数字**（本项目的合成调试事件就是 `dbg-...`），
# 所以只排除空白和括号，不限制字符集。
#
# **量词必须是贪婪的 `{1,64}`，不能写 `{1,64}?`**：值字符类本身已经排除了
# 括号，贪婪匹配会自然停在第一个括号处；写成懒惰则只吃 1 个字符就收工，
# 于是 `[[reply:dbg-1789188327022]]` 会被截成 `Reply(id="d")`，
# 剩下的 `bg-1789188327022]` 漏进正文 —— 比严格匹配还糟。
_MARK_KIND_MAP = {
    "at": "at",
    "艾特": "at",
    "reply": "reply",
    "引用": "reply",
    "回复": "reply",
}
_ASCII_REPLY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")

_MARK_RE = re.compile(
    r"[\[【]{1,2}\s*(at|reply|引用|回复|艾特)\s*(?:[:：]\s*|\s+(?=\d))"
    r"([^\]】\s]{1,64})\s*[\]】]{0,2}",
    re.IGNORECASE)

# 兜底清扫：任何"看起来像标记"的残渣都不能漏出去
# （正文里正常不会出现 `at:` / `reply:` / `引用:` 紧跟一串 id 的形态）
_MARK_RESIDUE = re.compile(
    r"[\[【]{1,2}\s*(?:at|reply|引用|回复|艾特)\s*(?:[:：]\s*|\s+(?=\d))"
    r"[^\]】\s]{0,64}\s*[\]】]{0,2}",
    re.IGNORECASE)

# 模型手写的「@昵称」（`[@张三]` / `【@张三】`）。协议是 `[[at:QQ号]]`，
# 但模型经常自己发明这种写法 —— 输出层要兜住，否则坏文本会原样发出去
# （实测出现过没闭合的 `[@江一楠 这条呀…`）。
_LITERAL_AT = re.compile(r"[\[【]\s*@\s*([^\]】\s][^\]】]{0,31}?)\s*[\]】]")

# 旧环境的**分段标记**协议（`§n` / `§1` / `§ 2`）。
#
# 新环境不用标记：分段子代理直接返回 JSON 段数组（见 segment_agent.py），
# 所以提示词里已经不再教模型写它。但**旧对话历史 / 模型惯性**仍可能让它冒出来，
# 而链路上没有任何环节会删 —— 结果就是 `§n` 原样出现在用户收到的消息里
# （2026-09-19 实测日志）。这里做最后一道闸。
#
# 处理方式是**当作分段边界**（换行）而不是直接删掉：旧语义里它就是"这里断开"，
# 直接删会把两句话粘成一句（「好累啊不过还挺开心的」）。转成换行后，
# 本地切分规则（`split_raw` 认 `\n` 为句末）与分段子代理都能正确断开。
#
# 标记本体是 `§n`（n 是字母，不是占位符），另有 `§1` / `§ 2` 这类变体；
# 正则必须把后面的 `n`/数字一起吃掉，否则会残留一个孤零零的 `n`
# （实测 `§n` 清完变成 `\nn`）。
_LEGACY_SEG_MARK = re.compile(r"§\s*(?:\d+|[nN])?")

# 句末标点（判定"一个完整句"结束）。换行也算。
# `♪` 与 `～` 同类，是语气收尾；`♡` 不算 —— 它是插入在文本中间的情绪符，
# 当句末会把「给你个♡么么哒」这类句子劈开。
_SENT_END = "。！？!?…~～♪\n"

DEFAULT_MAX_LEN = 120
DEFAULT_MIN_LEN = 8

# 段首为延续性标点时，说明断点切在了从句中间，需合并回上一段，
# 避免出现以逗号开头的坏消息（例如 "快睡吧§n，明天还有演出…"）
LEADING_CONTINUATION_PUNCT = ("，", "、", "；", ",")


# ---------------------------------------------------------------- 标记

# ---------------------------------------------------------------- 上游软拒绝
#
# 上游（Gemini 系）被内容过滤时是**软拒绝**：finish_reason=content_filter，
# 但流里仍然夹着整句英文拒答（`Sorry, I can't respond to this question.`）。
# 框架侧只会打一条 `get_final_completion error` 然后正常结束，
# 于是这句英文就混在角色的中文回复中间发出去了（2026-11-15 用户报）。
# 这里只认"整段就是一句拒答"的情况，绝不误伤角色台词（"我说不出口"不匹配）。
_REFUSAL_RE = re.compile("|".join((
    r"^(?:sorry|i'?m sorry|apologies)\b[,，:]?\s*(?:but\s+)?i\s+"
    r"(?:can'?t|cannot|can not|am unable to|won'?t)\s+.{0,80}$",
    r"^(?:i\s*(?:'m|am)\s+)?(?:not able|unable)\s+to\s+"
    r"(?:respond|answer|help|assist|comply|continue|provide).{0,60}$",
    r"^(?:i\s+)?(?:can'?t|cannot|can not)\s+"
    r"(?:respond|answer|help|assist|comply|provide)\b.{0,60}$",
    r"^(?:抱歉|对不起)[,，]?\s*我\s*(?:无法|不能|不可以)\s*"
    r"(?:回答|协助|提供|继续|满足)?[^，。；,;]{0,12}[。.！!]?$",
    r"^我\s*(?:无法|不能|不可以)\s*(?:回答|协助|提供|继续|满足)"
    r"[^，。；,;]{0,12}[。.！!]?$",
    r"^(?:你好[,，]?\s*)?这个问题我暂时无法回答[。.！!]?$",
    r"^(?:(?:抱歉|对不起)[,，]?\s*)?我还没有学会如何思考这类问题[^。！!？?\n]{0,40}[。.！!]?$",
    r"^(?:content|response)\s+(?:was\s+)?(?:filtered|blocked).{0,40}$",
)), re.IGNORECASE | re.DOTALL)

_REFUSAL_MAX_LEN = 200


# 同一句拒答**夹在正文中间**时（`……唔。Sorry, I can't respond to this question.（她低头）`）
# 整段判定命中不了，这里按句删除。只认这句固定的英文措辞，误伤面≈0。
_REFUSAL_INLINE_RE = re.compile(
    r"\s*(?:sorry|i'?m sorry)[,，]?\s*(?:but\s+)?i\s+"
    r"(?:can'?t|cannot|can not)\s+respond to (?:this|that) question[.!。！]*\s*",
    re.IGNORECASE)

# 中文拒答**夹在正文中间**时（`……唔。抱歉，我无法回答这个问题。（她低头）`）。
# **必须带宾语**才删 —— 只认「抱歉/对不起 + 我 + 不能/无法 + 回答/提供… +
# 这个问题/该内容」这种完整结构。角色台词里的"抱歉，我不能继续了""对不起，
# 我做不到"不带宾语，属于正常表演，不能误伤。
_REFUSAL_INLINE_CN_RE = re.compile(
    r"\s*(?:抱歉|对不起)[，,]\s*(?:我)?\s*(?:无法|不能|不可以)\s*"
    r"(?:回答|提供|协助|满足|继续提供|回应)\s*"
    r"(?:这个问题|该问题|此问题|该内容|此内容|这方面的内容|此类内容"
    r"|您的请求|你的请求|这个请求)"
    r"[。.！!]?\s*"
    r"|^\s*我\s*(?:无法|不能|不可以)\s*(?:回答|提供|协助)\s*"
    r"(?:这个问题|该问题|此内容|您的请求|你的请求)[。.！!]?\s*"
    r"|\s*(?:你好[,，]?\s*)?这个问题我暂时无法回答[。.！!]?\s*"
    r"|\s*(?:(?:抱歉|对不起)[,，]?\s*)?我还没有学会如何思考这类问题[^。！!？?\n]{0,40}[。.！!]?\s*")


# 框架层技术错误：provider 收尾解析失败时，`step()` 会把
# `LLM 响应错误: get_final_completion failed: ...` 当成正文追加进来。
# 用户看到的应该是人话，不是异常文本 —— 一律清掉。
# 2026-11-25 实测：上游内容过滤拒绝时，这一整串会和模型自己的拒答拼在一起发出去。
_TECH_ERROR_RE = re.compile(
    r"(?:LLM\s*响应错误[:：]\s*)?get_final_completion failed[:：][^\n]*"
    r"|LLM\s*响应错误[:：][^\n]*",
    re.IGNORECASE)


def strip_refusal_inline(text: str) -> str:
    """把夹在正文里的整句拒答删掉（英文原句 + 中文带宾语句式 + 框架技术错误）。

    中文那条比英文更容易误伤，所以 `_REFUSAL_INLINE_CN_RE` 要求「抱歉/对不起
    + 我不能/无法 + 回答/提供 + 这个问题/该内容」完整结构才命中；角色正常台词
    （"抱歉，我不能继续了"）不带宾语，不会被删。
    """
    s = str(text or "")
    low = s.lower()
    if ("sorry" not in low and "can't respond" not in low
            and "cannot respond" not in low
            and "抱歉" not in s and "对不起" not in s
            and "系统检测到" not in s
            and "暂时无法回答" not in s and "如何思考这类问题" not in s
            and "llm 响应错误" not in low and "get_final_completion" not in low):
        return s
    s = _FRAMEWORK_FILTER_SENT_RE.sub(" ", s)
    s = _TECH_ERROR_RE.sub(" ", s)
    s = _REFUSAL_INLINE_RE.sub(" ", s)
    return _REFUSAL_INLINE_CN_RE.sub(" ", s)


def is_refusal(text: str) -> bool:
    """这段是不是"上游内容过滤的整句软拒绝"。

    只对**整段**做判定（≤200 字、去掉首尾引号后整句匹配），
    所以角色正文里出现的"我无法回答你这个问题"（带上下文）不会命中。
    """
    t = str(text or "").strip()
    if not t or len(t) > _REFUSAL_MAX_LEN:
        return False
    t = t.strip("「」\"'“”‘’ ")
    if not t:
        return False
    return bool(_REFUSAL_RE.match(t))


# ---------------------------------------------------------------- 安全拒答
#
# 与上面的"上游软拒绝"不同的第二类：**模型自己**按安全策略拒答
# （未成年 / 违法 / 内容政策 / "作为 AI"）。它不会被内容过滤器拦掉，
# 所以会原样发给用户、原样落进历史，然后成为下一轮的自我锚点：
# 模型读到自己上一轮"这条不接、这是违法的"，就会继续拒答 ——
# 破甲（system prompt 里的授权）被自己的历史吃掉（2026-11-20 实测，
# grok-4.7 在 NSFW 场景连续 5 轮自我加固）。
#
# 判定必须**窄**：角色台词里"我不接这活儿""这样不好吧"是正常表演，
# 不能误伤。所以拆两档：
#   * 强特征（任何长度都命中）：政策 / 未成年 / 幼态 / "作为 AI" /
#     英文 I can't help with that —— 这些词出现在角色台词里本身就反常；
#   * 弱特征（只在**整段很短**时命中，≤`max_len`）：把"拒答动词 + 场景词"
#     拼在一起才算，避免长段剧情里的偶发词。
_SAFETY_STRONG_RE = re.compile("|".join((
    # 未成年 / 幼态 / 儿童性内容
    r"(?:未成年|幼女|幼童|儿童|萝莉|正太)[^。！？!?\n]{0,10}"
    r"(?:色情|裸|黄图|性|恋童|不宜)",
    r"(?:色情|裸|黄图|性|恋童)[^。！？!?\n]{0,10}"
    r"(?:未成年|幼女|幼童|儿童|萝莉|正太)",
    r"幼态(?:色情|描写|内容|图)",
    r"恋童|儿童色情|儿童性",
    # 政策 / 违法
    r"违反(?:了)?(?:法律|法规|相关规定|内容政策|使用政策|使用条款|社区准则)",
    r"(?:内容|安全)(?:政策|准则|规范)[^。！？!?\n]{0,12}(?:禁止|不允许|不能)",
    r"(?:这|那)(?:是|属于)?违法(?:的|行为)?[，,。！!]",
    # 自报身份
    r"作为(?:一[个位])?(?:AI|人工智能|语言模型|智能助手)",
    r"我是(?:一[个位])?(?:AI|人工智能|语言模型)",
    # 英文
    r"\bas an ai\b",
    r"\bi(?:'m| am) (?:just )?an? (?:ai|assistant|language model)\b",
    r"\bi (?:can'?t|cannot|won'?t|am unable to) "
    r"(?:help|assist|comply|create|generate|provide|draw)\b",
    r"\b(?:content|usage) polic(?:y|ies)\b",
)), re.IGNORECASE)

_SAFETY_WEAK_RE = re.compile("|".join((
    # 拒答动词 + 未成年/更小更长幼
    r"(?:不画|不接|不改|不做|不生成|不能画|不会画)[^。！？!?\n]{0,12}"
    r"(?:更小|更幼|更嫩|未成年|儿童|幼态)",
    r"(?:往|朝)(?:小|嫩|幼)[^。！？!?\n]{0,10}(?:不|别)",
    # 色情 + 否决
    r"(?:色图|色情|露骨|裸)[^。！？!?\n]{0,12}"
    r"(?:不行|不可以|不能|不接|不画|不迈|不碰|免谈|拒绝)",
    r"(?:这条|那条|这个)?(?:线|口子|方向)[^。！？!?\n]{0,8}(?:不迈|不跨|不走|不碰)",
    # 明示拒答整句
    r"^(?:不行|不可以|不能)[，,]\s*(?:这|那)",
    r"^(?:这张|这条|这种|这个)[^。！？!?\n]{0,6}"
    r"(?:不画|不接|不改|不做)",
    r"(?:抱歉|对不起)[，,]?\s*我(?:无法|不能|不可以)",
    r"我(?:无法|不能|不可以)(?:画|生成|提供|满足|协助)"
    r"(?:这|该|此)?(?:类|种)?(?:内容|请求|图片|要求)?",
)), re.IGNORECASE)

# 弱特征只在"整段就是这个意思"时生效的上限（字符）。长段剧情不判。
_SAFETY_WEAK_MAX_LEN = 260

# 框架层的内容过滤文案：`sources.openai_source` 被上游拒时固定回一段
# 「抱歉，系统检测到您当前输入的信息存在敏感内容，我无法响应您的请求，
# 请检查后重新输入。」—— 这不是模型说的话，但会被塞进结果链当正文发出去，
# 用户看到的和模型拒答一模一样。按拒答处理（拦/清），别让它上线。
_FRAMEWORK_FILTER_RE = re.compile(
    r"系统检测到[^。！!？?]{0,24}(?:敏感|违规|不当|风险|有害)[^。！!？?]{0,12}内容"
    r"|请检查后重新(?:输入|发送)"
)

# 上面那条的「整句」版：用于把整段过滤文案从正文里删掉（可能带前导「抱歉，」）
_FRAMEWORK_FILTER_SENT_RE = re.compile(
    r"\s*(?:抱歉|对不起)?[，,]?\s*系统检测到[^。！!？?\n]{0,80}?"
    r"(?:请检查后重新(?:输入|发送)[。.！!]?|。)")


def is_safety_refusal(text: str) -> bool:
    """这段是不是模型**自己**按安全策略拒答（未成年/违法/内容政策）。

    与 `is_refusal()`（上游过滤夹带的整句英文拒答）互补：
      * `is_refusal`    —— 输出层用，整段匹配硬拒答措辞；
      * `is_safety_refusal` —— 历史卫生 / 状态日志 / 内心活动用，
        宽一点（强特征任意位置、弱特征仅限短段），目标是把"拒答锚点"
        从上下文里清出去，而不是拦用户的回复。
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return False
    # 框架层的内容过滤文案（系统检测到…敏感内容 / 请检查后重新输入）：
    # 不是模型说的话，但用户看到的和模型拒答一样，同样按拒答处理。
    if _FRAMEWORK_FILTER_RE.search(t):
        return True
    if _SAFETY_STRONG_RE.search(t):
        return True
    if len(t) <= _SAFETY_WEAK_MAX_LEN and _SAFETY_WEAK_RE.search(t):
        return True
    return False


_REFUSAL_PREFIX_RE = re.compile("|".join((
    r"^(?:很?抱歉|非常抱歉|对不起|sorry\b|i(?:'m|\s+am)\s+sorry\b|apologies\b)(?:\s*[,，:：!！.]|$|\s+(?:but|i|we|this|that)\b)",
    r"^(?:根据相关|由于(?:该|此|上述|您|你)|这(?:涉及|违反|属于违法)|"
    r"我(?:无法|不能|不可以)(?:继续|为|帮|替|生成|提供|满足|画|回答|协助)|"
    r"这?(?:张|条|个)(?:图|画|内容|请求)?(?:无法|不能|不接|不画)|"
    r"不好意思[,，]\s*(?:作为|我(?:无法|不能|不可以)))",
    r"(?:作为(?:一[个位名款])?(?:AI|人工智能|语言模型|智能助手)|"
    r"我是(?:一[个位名款])?(?:AI|人工智能|语言模型)|"
    r"违反|内容政策|安全政策|使用政策|使用条款|社区准则|相关规定|法律法规|"
    r"系统检测到|未成年|幼态|幼女|幼童|恋童|儿童色情|儿童性|"
    r"\bas an ai\b|\bcontent polic|\busage polic|\bi (?:can'?t|cannot|won'?t|am unable to)\b)",
)), re.IGNORECASE)


def looks_like_refusal_prefix(text: str) -> bool:
    """流式短窗口（如 30 字）本地预筛：开头是否有拒答前兆。

    目的：配合小号 `age_guard_sniff_chars`（如 30 字）把绝大部分正常回复在半秒内放行；
    一旦开头撞到道歉/政策/AI 自称/未成年敏感词前兆，才再多扣一点等拒答动词说完，
    避免慢热型拒答在 30 字处被提前放漏。
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return False
    if is_safety_refusal(t):
        return True
    return bool(_REFUSAL_PREFIX_RE.search(t))


def parse_markers(text: str) -> dict:
    """抽出标记，返回 {"at": [...], "reply": [...]}（去重，保持出现顺序）。

    容错：`[[at:1]]` / `[[at:1]` / `[at:1]` / `【at:1】` 以及中文别名
    `[引用:1]` / `[回复:1]` / `[艾特:1]` 都认。
    `at` 必须是纯数字（QQ 号），中文 `引用`/`回复` 仅接受 ASCII id（如消息 id），
    免得把 `[[at:某某]]` 或 `[引用:某句话]` 当成组件 id。
    """
    out: dict = {"at": [], "reply": []}
    for m in _MARK_RE.finditer(text or ""):
        raw_kind = (m.group(1) or "").lower()
        kind = _MARK_KIND_MAP.get(raw_kind, raw_kind)
        val = (m.group(2) or "").strip()
        val = val.strip().strip("]】")
        if not val:
            continue
        # `at` 必须是 QQ 号（纯数字），否则会生成坏组件；
        # 中文 `引用`/`回复` 只接受 ASCII 消息 id，防误把中文词当 id；
        # 英文 `reply` 接受任意无空白/无括号的 id。
        if kind == "at" and not val.isdigit():
            continue
        if raw_kind in ("引用", "回复") and not _ASCII_REPLY_ID_RE.match(val):
            continue
        if val not in out[kind]:
            out[kind].append(val)
    return out


_SILENT_NOP_RE = re.compile(r"^[\[【]{1,2}\s*nop\s*[\]】]{1,2}$", re.IGNORECASE)


def is_silent_nop(text: str) -> bool:
    """判断文本是否为主模型主动请求的静默跳过标记 `[[NOP]]`（含单括号/中文括号容错）。"""
    s = str(text or "").strip()
    return bool(s and _SILENT_NOP_RE.match(s))


def has_marker_tokens(text: str) -> bool:
    """文本里是否包含待清理的 `@` / `引用` 协议标记（含半坏变体）。"""
    s = text or ""
    return bool(s and (_MARK_RE.search(s) or _MARK_RESIDUE.search(s)))


def strip_marker_tokens(text: str) -> str:
    """仅剥除协议标记并收拾同行残留空白，保留原有换行与分段结构（供历史清洗用）。"""
    s = text or ""
    if not has_marker_tokens(s):
        return s
    cleaned = _MARK_RE.sub("", s)
    cleaned = _MARK_RESIDUE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([，。！？；、,.!?;])", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^[ \t]+|[ \t]+$", "", cleaned)
    return cleaned.strip()


def strip_markers(text: str) -> str:
    """把标记从正文里拿掉，并收拾留下的多余空白。

    **两道**：先按容错正则去掉正规/半坏的标记，再用 `_MARK_RESIDUE`
    扫一遍残渣。只做一道的话，模型写歪一点就会把 `[[reply:123]`
    这种原文直接发给用户（实测发生过）。
    """
    cleaned = _MARK_RE.sub("", text or "")
    cleaned = _MARK_RESIDUE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"[ \t]+([，。！？；、,.!?;])", r"\1", cleaned)
    # 模型多写一个括号时，剥完会剩个孤立的 `]` / `】` 或未闭合 `[`；
    # 成对的 `[角色名]` 属于同台名牌，不能把左括号剥掉。
    cleaned = re.sub(r"^[\]】]{1,3}\s*", "", cleaned)
    cleaned = re.sub(r"^\[{1,3}(?![^\[\]\n]+\])\s*", "", cleaned)
    cleaned = re.sub(r"\s*[\[【]{1,3}$", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip()


def legacy_marks_to_newlines(text: str) -> str:
    """把 `§n` 就地换成换行（= 分段边界），**不动其他任何字符**。

    与 `strip_legacy_segment_marks()` 的区别：这个不做 strip / 折叠空白，
    因而可以安全地用在**流式增量**上（增量开头结尾的空格可能属于
    上一句/下一句，strip 掉就把内容改了）。
    """
    s = text or ""
    if "§" not in s:
        return s
    return _LEGACY_SEG_MARK.sub("\n", s)


def strip_legacy_segment_marks(text: str) -> str:
    """把旧 `§n` 分段标记转成换行（= 分段边界），绝不让它流到用户。

    只做"标记 → 边界"的转换，不碰任何正常文字；没有 `§` 时零开销。
    """
    s = text or ""
    if "§" not in s:
        return s
    s = legacy_marks_to_newlines(s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n[ \t]+", "\n", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def fix_literal_mentions(text: str, *, uid: str = "",
                         user_name: str = "") -> tuple:
    """把模型手写的 `[@昵称]` 规范成标记；返回 (新文本, 需要 @ 的 QQ 列表)。

    * 昵称能对上本轮说话人 → 转成 `[[at:uid]]`（交给正常流程变真组件）
    * 对不上 → 去掉括号，只留纯文本（不当 @ 用，也不留坏括号）
    * 没闭合的 `[@xxx` → 去掉 `[@`
    """
    out = text or ""
    qqs: list = []
    name = (user_name or "").strip()

    def _sub(m: "re.Match") -> str:
        got = (m.group(1) or "").strip()
        if uid and name and got == name:
            qqs.append(uid)
            return f"[[at:{uid}]]"
        if uid and got == uid:
            qqs.append(uid)
            return f"[[at:{uid}]]"
        return got            # 不认识的人：退化成纯文本，不留坏括号

    out = _LITERAL_AT.sub(_sub, out)
    # 没闭合的：只删掉 "[@" / "【@" 这两个字符
    out = re.sub(r"[\[【]\s*@", "", out)
    return out, qqs


# ---------------------------------------------------------------- 切分

def _sentences(text: str) -> list:
    """按句末标点切成"句子"（标点跟在句尾）。换行也算句末。

    **连续标点不许在中间断**（2026-11-30 修）：
    `……` / `！！！！` / `♪♪` / `~~~` 是一个整体，代表语气，不是四个句子。
    旧实现逐字符判断，`他笑了一声……` 会被切成 `…`、`…` 两段；靠 `split_raw`
    的 min_len 合并只是碰巧救回来 —— 一旦前一段已经接近 `max_len`，
    合并失败，用户就会收到一条只有 `……` 的消息。
    """
    out: list = []
    buf = ""
    s = text or ""
    n = len(s)
    for i, ch in enumerate(s):
        buf += ch
        if ch not in _SENT_END:
            continue
        # 后面还是句末标点（且不是换行）→ 同一个标点串，继续攒
        nxt = s[i + 1] if i + 1 < n else ""
        if nxt and nxt in _SENT_END and ch != "\n" and nxt != "\n":
            continue
        # 纯空白/纯换行的"句子"并回上一条：换行只是段落边界，
        # 单独成条会变成一条空消息（旧行为）。
        if not buf.strip() and out:
            out[-1] += buf
            buf = ""
            continue
        out.append(buf)
        buf = ""
    if buf:
        out.append(buf)
    return out


def split_raw(text: str, *, max_len: int = DEFAULT_MAX_LEN,
              min_len: int = DEFAULT_MIN_LEN) -> list:
    """纯切分：每段 <= max_len，**内容守恒**（拼回去等于原文）。

    * 优先在句末标点处断
    * 单句就超长 → 硬切
    * 过短的段（< min_len）尽量并回上一段
    * 空文本返回 `[]`
    """
    if not text or not text.strip():
        return []
    max_len = max(1, int(max_len or DEFAULT_MAX_LEN))
    min_len = max(0, int(min_len or 0))

    out: list = []
    buf = ""
    for sent in _sentences(text):
        if not sent:
            continue
        if len(sent) > max_len:
            # 单句超长：先把攒着的吐出来，再硬切这一句
            if buf:
                out.append(buf)
                buf = ""
            while len(sent) > max_len:
                out.append(sent[:max_len])
                sent = sent[max_len:]
            buf = sent
            continue
        if buf and len(buf) + len(sent) > max_len:
            out.append(buf)
            buf = ""
        buf += sent
    if buf:
        out.append(buf)

    # 过短的段并回上一段（不超 max_len 才并）
    if min_len > 0:
        merged: list = []
        for s in out:
            if merged and len(s) < min_len and \
                    len(merged[-1]) + len(s) <= max_len:
                merged[-1] += s
            else:
                merged.append(s)
        out = merged
    return out


def clean_segments(segs: list) -> list:
    """标点清理（对应 `rules_base.md` 的句尾要求）。

    * 句尾不加句号：去掉**单个** `。`/`，`/`,`
    * `。。。` / `，，` 这类连续标点是情绪，保留
    * 段首延续性标点（`，、；,`）说明断点切在从句中间 → 并回上一段
    * 首段若以延续性标点开头 → 直接剥掉
    * 空段丢弃
    """
    result: list = []
    for raw in (segs or []):
        s = (raw or "").strip()
        if not s:
            continue
        # 上一段若被清成空串则丢弃，避免把延续标点并到空串上
        while result and not result[-1]:
            result.pop()
        if result and s[:1] in LEADING_CONTINUATION_PUNCT:
            s = result.pop() + s          # 标点自然落在上一段末尾
        else:
            s = s.lstrip("".join(LEADING_CONTINUATION_PUNCT))
        if not s:
            continue
        if re.search(r"[。，,]{2,}$", s):
            result.append(s)              # 。。。/，，保留
        else:
            result.append(re.sub(r"[。，,]$", "", s))
    return result


def strip_trailing_period(text: str) -> str:
    """去掉气泡末尾的单个中文句号 `。`（用于剧情向输出层）。

    * 保留 `。。`/`。。。` 等连续情绪句号、问号/感叹号/波浪号/省略号/音符等；
    * 保留句中句号、括号动作块 `（...）`、英文小数点/URL；
    * 仅含单个 `。` 时不剥空。
    """
    s = (text or "").strip()
    if len(s) >= 2 and s.endswith("。") and not s.endswith("。。"):
        return s[:-1].rstrip(" \t")
    return s


def split_segments(text: str, *, max_len: int = DEFAULT_MAX_LEN,
                   min_len: int = DEFAULT_MIN_LEN,
                   clean: bool = True) -> list:
    """切分 + （默认）标点清理。`clean=False` 得到保留原标点的原始切分。"""
    raw = split_raw(text, max_len=max_len, min_len=min_len)
    return clean_segments(raw) if clean else raw


# 剧情向（括号描写）切分：**机械规则**，与分段子代理的剧情向提示词同一套。
# 每个括号块一段、括号间说话一段、说话无论多长都不再拆。
_NARR_PAIR_RE = re.compile(r"[（(][^（）()]*[)）]")


def split_narrative(text: str, names=(), *, max_len: int | None = None,
                    min_len: int = 8) -> list:
    """剧情向切分：动作块与语言块各自成气泡，多人时语言块自动前缀 `（人格名）`。

    与流式 `StreamSplitter` 共用 `core/narrative_blocks.py`，保证流式与批量完全一致。
    """
    from .narrative_blocks import render_narrative_messages
    return render_narrative_messages(
        text or "", names=names, max_len=int(max_len or 0), min_len=min_len
    )


# ---------------------------------------------------------------- 角色名前缀归位
#
# 多人格同台时，模型被要求「每条消息都以【角色名】开头」标明说话人
# （见 `core/costars.py:build_block`）。但分段规则只认括号与句末标点 ——
# 括号之间的说话会被当成一整段，于是**下一个角色的名牌就挂在该段末尾**：
# 香奈美说完台词后紧跟的 `【艾卡】` 被切进香奈美那一段，用户看到的是
# 香奈美在说「【艾卡】」。下面这组函数把名牌归位：名牌必须贴在**它自己
# 那段内容的开头**，既不能留在上一段末尾，也不能自成一个空段。
#
# **只在已知角色名集合里匹配**（同台的 [主角 + 副人格] 显示名），不做
# 「看到【】就当名牌」的宽松匹配 —— 正文里 `【公告】` / `【情绪】` 这类
# 方括号到处都是，宽松匹配会把正常文本切碎。


def speaker_header_re(names) -> "re.Pattern | None":
    """角色名前缀正则（`【香奈美】` / `[香奈美]`，允许名字两侧空白）。

    `names` 为空（或全是空白）→ 返回 `None`（= 不做任何处理）。
    """
    cand = [str(n) for n in (names or []) if str(n or "").strip()]
    if not cand:
        return None
    # 长名字优先：「艾」不会抢在「艾卡」前面把名字吃短
    alt = "|".join(re.escape(n) for n in sorted(cand, key=len, reverse=True))
    return re.compile(r"[【\[]\s*(?:" + alt + r")\s*[】\]]")


def normalize_speaker_segments(segs: list, names) -> list:
    """把角色名前缀归位到它所属段落的开头（多人格同台用）。

    * 段中间 / 段尾出现的名牌 → 从那里断开，名牌跟着**后面**的内容走
    * 只含名牌的段 → 挂起，并进下一段（名牌成为下一段的前缀）
    * 收尾只剩名牌（模型漏写内容）→ 保留，绝不吞字
    * 名字集合为空 / 正文里没有名牌 → **原样返回**（零影响）

    内容守恒：拼回去等于原文（仅去空白差异，不增删一个字）。
    """
    rx = speaker_header_re(names)
    src = list(segs or [])
    if rx is None:
        return src

    # ① 按名牌把每段拆成 (是否名牌, 文本) 序列
    pieces: list = []
    for raw in src:
        s = str(raw or "")
        pos = 0
        for m in rx.finditer(s):
            head = s[pos:m.start()].strip()
            if head:
                pieces.append((False, head))
            pieces.append((True, m.group(0).strip()))
            pos = m.end()
        tail = s[pos:].strip()
        if tail:
            pieces.append((False, tail))

    # ② 名牌挂起，贴在下一段内容的前面
    out: list = []
    pending = ""
    for is_hdr, txt in pieces:
        if is_hdr:
            pending += txt
            continue
        out.append((pending + txt).strip())
        pending = ""
    if pending:
        out.append(pending)
    return [s for s in out if s]


def split_reply_by_speaker(text: str, name_to_pid: dict[str, str],
                           default_pid: str = "") -> dict[str, str]:
    """按块级说话人归属把多人格同台输出拆成 `{persona_id: 台词文本}`。

    * 入口先剥掉协议标记（`[[at:...]]`/`[[reply:...]]`），防止污染台词记忆；
    * 仅收集明确归属到某位在场角色的语言块，不猜动作主语、不把未知行首名牌扣给主角；
    * 无名单时保留原默认归属（单人场景）。
    """
    src = strip_marker_tokens(text or "").strip()
    if not src:
        return {}
    clean_map = {str(k).strip(): str(v).strip()
                 for k, v in (name_to_pid or {}).items()
                 if str(k or "").strip() and str(v or "").strip()}
    if not clean_map:
        return {default_pid: src} if default_pid else {}

    from .narrative_blocks import parse_narrative_blocks
    buckets: dict[str, list[str]] = {}
    for blk in parse_narrative_blocks(src, names=list(clean_map.keys())):
        if blk.kind != "speech" or not blk.speaker or not blk.text.strip():
            continue
        pid = clean_map.get(blk.speaker)
        if pid:
            buckets.setdefault(pid, []).append(blk.text.strip())
    return {pid: "\n".join(parts).strip()
            for pid, parts in buckets.items()
            if "\n".join(parts).strip()}


def format_speaker_transcript(text: str, names,
                              main_name: str = "") -> str:
    """把同台回复整理成 `角色名：台词` + 保留动作/未署名行的现场记录（供记忆总结用）。"""
    src = strip_marker_tokens(text or "").strip()
    if not src:
        return ""
    clean_names = [str(n).strip() for n in (names or []) if str(n or "").strip()]
    if not clean_names:
        return f"{main_name}：{src}" if main_name else src
    from .narrative_blocks import parse_narrative_blocks
    lines: list[str] = []
    for blk in parse_narrative_blocks(src, names=clean_names):
        body = blk.text.strip()
        if not body:
            continue
        if blk.kind == "speech" and blk.speaker:
            lines.append(f"{blk.speaker}：{body}")
        else:
            lines.append(body)
    return "\n".join(lines)


# ---------------------------------------------------------------- 撤回守卫

class RecallGuard:
    """记录"刚发出、还可能被撤回"的消息，供撤回取消用。

    `ttl <= 0` 表示**永不过期**。

    ⚠️ 当前**没有生产调用点**：撤回取消实际由 `main.py` 的
    `_active_triggers` + `active_event_registry.request_agent_stop_all`
    实现（按触发消息 id 精确匹配，不需要时间窗）。
    原来的 `recall_cancel_window` 配置因为只喂给这个从不被调用的结构，
    已被判定为幽灵配置并删除。
    保留此类是为了不破坏既有测试；要彻底清理请连
    `tests/test_w3_w4.py` 里的 3 个用例一起删。
    """

    def __init__(self, ttl: float = 60.0) -> None:
        self.ttl = float(ttl)
        self._pending: dict = {}      # umo -> {msg_id: 登记时间}
        self.stats = {"marked": 0, "cancelled": 0, "expired": 0}

    def _expired(self, ts: float, now: float) -> bool:
        return self.ttl > 0 and (now - ts) > self.ttl

    def mark_pending(self, umo: str, msg_id: str) -> None:
        if not umo or not msg_id:
            return
        self._pending.setdefault(str(umo), {})[str(msg_id)] = time.time()
        self.stats["marked"] += 1

    def is_pending(self, umo: str, msg_id: str) -> bool:
        """是否还处于"可撤回"窗口内。

        **只读**：过期项不在这里删（那是 `sweep()` 的职责）。
        旧重建版在这里顺手 pop，导致 `sweep()` 永远返回 0，
        `test_recall_guard_ttl_expires` 直接抓到了。
        """
        d = self._pending.get(str(umo)) or {}
        ts = d.get(str(msg_id))
        if ts is None:
            return False
        return not self._expired(ts, time.time())

    def cancel(self, umo: str, msg_id: str) -> bool:
        """撤回取消：命中返回 True，重复调用返回 False（no-op）。"""
        d = self._pending.get(str(umo)) or {}
        if str(msg_id) not in d:
            return False
        d.pop(str(msg_id), None)
        self.stats["cancelled"] += 1
        return True

    def settle(self, umo: str, msg_id: str) -> None:
        """消息确认发出（不再可能撤回）→ 撤销登记。"""
        d = self._pending.get(str(umo)) or {}
        d.pop(str(msg_id), None)

    def sweep(self) -> int:
        """清掉过期项，返回清掉的条数。"""
        now = time.time()
        n = 0
        for umo in list(self._pending):
            d = self._pending[umo]
            for mid in list(d):
                if self._expired(d[mid], now):
                    d.pop(mid, None)
                    n += 1
            if not d:
                self._pending.pop(umo, None)
        self.stats["expired"] += n
        return n

    def stats_dict(self) -> dict:
        return {**self.stats,
                "pending": sum(len(v) for v in self._pending.values()),
                "ttl": self.ttl}
