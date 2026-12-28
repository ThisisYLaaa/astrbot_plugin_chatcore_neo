# -*- coding: utf-8 -*-
"""流式输出层：边收边切，实时发出。

与非流式的分工
--------------
* **非流式**：整段回复到手 → `core/output.py` 的正则 / 分段子代理 →
  由一个 `on_decorating_result` 钩子整批交回框架。
* **流式**：文本是一点点长出来的，必须**边收边切边发**。切出来的每一段
  仍然走同一套 `core/output.py` 正则（`§n`、`[[at:]]`、句尾标点清理），
  所以两种模式发出去的消息形态是一致的 —— 差别只在"什么时候发"。

本模块只做**切分**（纯文本进出，不 import 框架），发送在 `main.py` 的
`_stream_deliver()` 里完成。这样切分规则可以脱离 AstrBot 单测。

为什么要"安全前缀"（`safe_prefix_len`）
--------------------------------------
流式增量会把任何东西从中间劈开：`[[at:123` / `（香奈美撑着`。
在这些位置切开的话，标记会被截成两半（半截发出去、半截留在下一段），
剧情向的括号块也会被劈碎。`safe_prefix_len()` 把"最后一个还没闭合的
开括号之后"的部分留到下一轮，等它长完整再切。

括号不闭合怎么办
----------------
模型写坏是常态（实测出现过没闭合的 `[@江一楠 这条呀…`）。
所以留手有两个上限，超了就判定为坏文本、不再卡住发送：
方括号按标记长度上限（`_MARK_MAX`，与 `_MARK_RE` 的 `{1,64}` 对齐），
其余按 `hold_limit`（默认 `max(200, max_len*4)`）。

剧情向（`MODE_NARRATIVE`）
--------------------------
切点与 `core/output.py:split_narrative()` 同一套机械规则：括号描写单独
成段、括号之间的说话单独成段、说话不细拆。唯一的差别是**说话过长**
（超过 `max_len`）时在句末标点处断开 —— 流式不能无限攒着不说话，
否则"实时"就没意义了；这条只影响超长说话，普通长度仍是一整段。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .output import LEADING_CONTINUATION_PUNCT, legacy_marks_to_newlines
from .output import speaker_header_re
from .session_params import MODE_NARRATIVE
from .narrative_blocks import BlockStreamParser, parse_narrative_blocks

import re

# 句末标点（与 `output._SENT_END` 一致）：换行也算句末。
# `♪` 是角色常用的语气收尾（和 `～` 同类），漏掉它会让
# 「…写你欺负粉色♪ 都两点半了…」这种句子一段都切不出来（2026-11-23 实测）。
# `♡` **不算句末** —— 规范里它是「插入在文本中」的情绪标点
# （如「给你个♡么么哒」），当切点会把句子劈开。
SENT_END = "。！？!?…~～♪\n"

# 可能"还在成形中"的括号对（`[[at:]]` 标记与剧情向括号描写都用得上）
_PAIRS = {"[": "]", "【": "】", "（": "）", "(": ")"}
_CLOSE = {v: k for k, v in _PAIRS.items()}
_MARK_OPEN = "[【"
_PAREN_OPEN = "（("

# 方括号标记最长 64 字符（与 `output._MARK_RE` 的 `{1,64}` 对齐）。
# 超过这个长度仍未闭合，就当模型写了个孤零零的 `[`，不再卡住发送。
_MARK_MAX = 64

# `§n` 这种旧分段标记**可能被增量劈开**（`§` 与 `n` 分两次到）。
# 若立刻把孤零零的 `§` 换成换行，后到的 `n` 就变成一个多出来的字母
# （实测过：`§n` → `\n` + `n`）。所以结尾处"还没写完的标记"先扣在
# `carry` 里等下一个增量。
_CARRY_RE = re.compile(r"§\s*\d*$")


# ---------------------------------------------------------------- 安全前缀

def _match_close(text: str, i: int) -> "int | None":
    """返回与 `text[i]` 配对的闭括号**之后**的下标；找不到返回 None。

    只配对同一种括号（`（` 配 `）`、`(` 配 `)`），中英文混写时按字面处理。
    """
    opener = text[i]
    closer = _PAIRS.get(opener)
    if closer is None:
        return None
    depth = 0
    for k in range(i, len(text)):
        ch = text[k]
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return k + 1
    return None


def safe_prefix_len(text: str, *, hold_limit: int = 0) -> int:
    """返回"可以安全切分"的长度：尾部还没长完的部分留到下一轮。

    * 未闭合的 `[` / `【`：可能是还没写完的 `[[at:QQ]]` 标记 → 留着；
      超过 `_MARK_MAX` 个字符仍未闭合则判定为坏文本（不卡住发送）。
    * 未闭合的 `（` / `(`：剧情向的括号块还没结束 → 留着；
      `hold_limit > 0` 时超过该长度也判定为坏文本（模型漏了闭括号）。
    """
    stack: list = []
    for i, ch in enumerate(text):
        if ch in _PAIRS:
            stack.append((ch, i))
        elif ch in _CLOSE:
            if stack and stack[-1][0] == _CLOSE[ch]:
                stack.pop()
    if not stack:
        return len(text)
    hold = len(text)
    for opener, idx in stack:
        left = len(text) - idx
        if opener in _MARK_OPEN:
            if left > _MARK_MAX:
                continue
        elif hold_limit > 0 and left > hold_limit:
            continue
        hold = min(hold, idx)
    return min(hold, len(text))


def _sent_ends(text: str, start: int) -> list:
    """所有"完整句"的切点（句末标点之后）。

    `start` 就是"碎片合并下限"：早于它的句末标点不切，留给后面的内容
    一起发（否则会出现「嗯。」这种一两个字一条的碎嘴）。

    **连续标点只在最后一个之后给切点**（2026-11-30 修）：`……` / `！！！！` /
    `♪♪` 是语气整体；旧实现每个字符都给切点，于是流式下一旦缓冲区越过
    `min_len`，就会在标点串中间切开，用户收到一条只有 `…` 的消息，
    下一段以 `！！！` 开头。
    """
    out: list = []
    n = len(text)
    i = max(1, int(start or 1))
    while i < n:
        ch = text[i - 1]
        if ch in SENT_END:
            nxt = text[i] if i < n else ""
            if not (nxt and nxt in SENT_END and ch != "\n" and nxt != "\n"):
                out.append(i)
        i += 1
    return out


def next_block(text: str, start: int = 0) -> "tuple[int, int] | None":
    """找 `start` 之后第一个**已闭合**的括号块：返回 (开括号下标, 闭括号后一位)。

    没有闭合的括号（模型写坏）直接跳过 —— 它当普通文字处理，不能因为一个
    漏掉的 `）` 把后面所有内容都卡住。
    """
    i = max(0, int(start or 0))
    while True:
        j = -1
        for k in range(i, len(text)):
            if text[k] in _PAREN_OPEN:
                j = k
                break
        if j < 0:
            return None
        end = _match_close(text, j)
        if end is not None:
            return j, end
        i = j + 1


# ---------------------------------------------------------------- 切段器

@dataclass
class StreamSplitter:
    """流式切段器：喂增量文本，吐出"现在就能发"的段。

    * `enabled=False`（= 关掉消息分段）：什么都不切，全部攒到 `flush()`，
      由调用方一次发完（流式仍然照跑，只是不分条）。
    * `names`：多人格同台的显示名集合。**名牌（`【角色名】`）本身就是一个
      切点** —— 它跟着自己那段内容走，所以既不会挂在上一条的末尾
      （实测坏形态：`…说得那么响 【知更鸟·晴歌】`），也不会自成一个空段
      （见 `_cut` / `_bare_header`，与 `output.normalize_speaker_segments`
      同一套口径）。
    """

    max_len: int = 120
    min_len: int = 8
    mode: int = 1
    names: tuple = ()
    enabled: bool = True
    buf: str = ""
    carry: str = ""
    stats: dict = field(default_factory=lambda: {"feeds": 0, "cuts": 0,
                                                 "chars": 0, "held": 0})
    _narr: Any = field(default=None, init=False, repr=False)

    def _get_narr(self):
        if self._narr is None:
            self._narr = BlockStreamParser(
                names=self.names,
                max_len=self.max_len,
                min_len=self.min_len,
                hold_limit=self._hold_limit(),
            )
        return self._narr

    def reset_speaker(self) -> None:
        """工具边界/新回合时清空说话人状态。"""
        if self._narr is not None:
            self._narr.reset_speaker()

    def clear_pending(self) -> None:
        """清空所有未吐出的缓冲文本（如拦截工具前出戏报幕）。"""
        self.buf = ""
        self.carry = ""
        if self._narr is not None:
            self._narr.clear_pending()

    def _is_multi_cast(self) -> bool:
        return len({str(n).strip() for n in (self.names or ()) if str(n or "").strip()}) > 1

    def feed_blocks(self, text: str) -> list:
        """剧情向块级流式入口：返回 NarrativeBlock 列表。"""
        t = text or ""
        if not t:
            return []
        self.stats["feeds"] += 1
        self.stats["chars"] += len(t)
        if not self.enabled:
            self.buf += t
            return []
        blocks = self._get_narr().feed(t)
        self.stats["cuts"] += len(blocks)
        return blocks

    def flush_blocks(self) -> list:
        """剧情向块级流式收尾：返回剩余 NarrativeBlock 列表。"""
        if not self.enabled:
            rest = self.buf.strip()
            self.buf = ""
            if not rest:
                return []
            blks = parse_narrative_blocks(rest, names=self.names, max_len=0, min_len=self.min_len)
            self.stats["cuts"] += len(blks)
            return blks
        blocks = self._get_narr().flush()
        self.stats["cuts"] += len(blocks)
        return blocks

    # ------------------------------------------------------------ 对外接口
    def feed(self, text: str) -> list:
        """喂一段增量，返回此刻已经成形的段（0 个或多个）。"""
        if self.mode == MODE_NARRATIVE:
            multi = self._is_multi_cast()
            if not self.enabled:
                self.buf += text or ""
                if text:
                    self.stats["feeds"] += 1
                    self.stats["chars"] += len(text)
                return []
            return [b.render(multi=multi) for b in self.feed_blocks(text) if b.render(multi=multi).strip()]
        t = text or ""
        if not t:
            return []
        self.stats["feeds"] += 1
        self.stats["chars"] += len(t)
        t = self.carry + t
        self.carry = ""
        m = _CARRY_RE.search(t)
        if m:
            # 结尾是个"还没写完的 `§n`"：扣着，等下一个增量
            self.carry = t[m.start():]
            t = t[:m.start()]
        self.buf += legacy_marks_to_newlines(t)
        return self.drain()

    def drain(self) -> list:
        """只吐已经成形的段，不强行收尾。"""
        if not self.enabled:
            return []
        out: list = []
        while True:
            seg = self._take()
            if not seg:
                break
            out.append(seg)
            self.stats["cuts"] += 1
        return out

    def flush(self) -> list:
        """收尾：把剩下的全部吐出（不再等切点）。

        收尾若只剩名牌（模型漏写了内容 / 流刚好断在名字后面），**保留**这条
        —— 绝不吞字（与 `output.normalize_speaker_segments` 同口径）。
        """
        if self.mode == MODE_NARRATIVE:
            multi = self._is_multi_cast()
            if not self.enabled:
                rest = self.buf.strip()
                self.buf = ""
                return [rest] if rest else []
            return [b.render(multi=multi) for b in self.flush_blocks() if b.render(multi=multi).strip()]
        if self.carry:
            # 流结束时还扣着的半个 `§n`：就地转成边界，绝不漏给用户
            self.buf += legacy_marks_to_newlines(self.carry)
            self.carry = ""
        if not self.enabled:
            rest = self.buf.strip()
            self.buf = ""
            return [rest] if rest else []
        out = self.drain()
        rest = self.buf.strip()
        self.buf = ""
        if rest:
            out.append(rest)
            self.stats["cuts"] += 1
        return out

    def leftover(self) -> str:
        """还攒在缓冲区里的原文（调试/日志用）。"""
        if self.mode == MODE_NARRATIVE and self._narr is not None:
            return self._narr.speech_buf + self._narr.buf + self._narr.carry
        return self.buf + self.carry

    # ------------------------------------------------------------ 内部
    def _hold_limit(self) -> int:
        """括号一直不闭合时最多卡多久（字符）。"""
        return max(200, int(self.max_len or 0) * 4)

    def _take(self) -> str:
        """从缓冲区取一段可发的内容；取不到返回空串。"""
        while True:
            if not self.buf:
                return ""
            safe = self.buf[:safe_prefix_len(self.buf,
                                             hold_limit=self._hold_limit())]
            if not safe:
                self.stats["held"] += 1
                return ""
            cut = self._cut(safe)
            if cut <= 0:
                return ""
            seg, self.buf = self.buf[:cut], self.buf[cut:]
            if seg.strip():
                return seg
            # 切出来的只有空白（例如段首的换行）：丢掉继续切，不能卡住
            self.stats["blank"] = self.stats.get("blank", 0) + 1

    def _cut(self, safe: str) -> int:
        """第一个**合法**的切点；0 = 此刻还不该切。

        合法性两条：
        ① 切出来的段**不能"只有名牌"**（名牌 `【角色名】` 必须跟着它后面那段
           内容走，否则用户会收到一条只写着名字的消息）；实测坏形态：
               `尴尬的…说得那么响 【知更鸟·晴歌】` / `（她把谱本抱得紧了些…）`
        ② 切出来的段**不能只剩标点/空白**（2026-11-30 加）：模型连打
           `……` / `！！！！` / `♪♪` 时，增量流会把缓冲区停在标点串中间，
           旧实现就切出一条「…」那样的消息。这类切点直接跳过，等后面有
           实际内容再切。
        """
        for idx in sorted(self._positions(safe)):
            seg = self.buf[:idx]
            if self._bare_header(seg):
                continue
            if not any(ch.isalnum() for ch in seg):
                continue
            # 别把标点串切两半：切点后面紧跟同类句末标点就往后吃掉
            return self._eat_punct_run(idx)
        return 0

    def _eat_punct_run(self, idx: int) -> int:
        """切点后若还是一串句末标点（`……` / `！！！`），整串留在上一段。

        `\n` 不吃：换行是明确的段落边界，吃进来会让下一段首字被吞。
        """
        buf = self.buf
        while idx < len(buf) and buf[idx] in SENT_END and buf[idx] != "\n":
            idx += 1
        return idx

    def _positions(self, safe: str) -> list:
        """所有候选切点（升序、去重）。

        候选来源：
          * **名牌出现的位置**：名牌自己起一段（贴住后面那句台词）；
          * 剧情向：括号块前（说话自成一段）/ 括号块后（描写自成一段）；
          * 纯信息：句末标点；
          * 剧情向的说话过长（> `max_len`）时也让步到句末标点；
          * 实在没有边界且已超长：硬切。
        """
        pos: set = set()
        rx = speaker_header_re(self.names)
        if rx is not None:
            for m in rx.finditer(safe):
                if m.start() > 0:
                    pos.add(m.start())
        over = len(safe) > int(self.max_len or 0)
        if self.mode == MODE_NARRATIVE:
            # 括号块：**块前与块后都收进来** —— 块前那个若只切出名牌
            # （`【香奈美】（动作）`），`_cut` 会退到"块后"，名牌就跟内容走了。
            nxt = 0
            while True:
                blk = next_block(safe, nxt)
                if blk is None:
                    break
                start, end = blk
                if start > 0:
                    pos.add(start)
                pos.add(end)
                nxt = end
            if over:
                pos.update(_sent_ends(safe, self.min_len))
        else:
            pos.update(_sent_ends(safe, self.min_len))
        if over:
            pos.add(self._hard_cut(safe))
        return sorted(p for p in pos if 0 < p <= len(safe))

    def _bare_header(self, text: str) -> bool:
        """这段是不是"只有名牌"（去掉名牌就什么都不剩）。"""
        rx = speaker_header_re(self.names)
        if rx is None:
            return False
        body = (text or "").strip()
        if not body:
            return False
        return rx.sub("", body).strip() == ""

    def _hard_cut(self, safe: str) -> int:
        """超长硬切：把紧跟的延续性标点（，、；）留在上一段。

        否则下一段会以「，」开头 —— `clean_segments` 会把它 lstrip 掉，
        那半句的语气就丢了。
        """
        cut = int(self.max_len or 0)
        while cut < len(safe) and safe[cut] in LEADING_CONTINUATION_PUNCT:
            cut += 1
        return cut


def split_stream_text(text: str, *, max_len: int = 120, min_len: int = 8,
                      mode: int = 1, names=(), enabled: bool = True) -> list:
    """一次性把整段文本按流式规则切开（给测试/试跑用，等价于
    `feed(text)` + `flush()`）。"""
    sp = StreamSplitter(max_len=max_len, min_len=min_len, mode=mode,
                        names=tuple(names or ()), enabled=enabled)
    return sp.feed(text) + sp.flush()


VISIBLE_WAIT_TOOLS = frozenset({
    "gpt_draw",
    "gpt_edit",
    "sd_txt2img",
    "sd_img2img",
    "sd_draw",
    "civ_generate_image",
    "txt2img",
    "img2img",
})

_INNER_THOUGHT_PREAMBLE_RE = re.compile(r"^[（(]\s*(?:心想|内心|想\s*[：:])")
_NARRATIVE_BRACKET_RE = re.compile(r"[（(](?!\s*(?:心想|内心|想\s*[：:]))[^）)]{6,}[）)]")
_OOC_PREAMBLE_RE = re.compile(
    r"(?:底模|hires|txt2img|img2img|lora|checkpoint|anima|illustrious|realskin|"
    r"artflow|nyalia|nyanya|reality|触发词|文件名|云端|收藏夹|收藏里|构图|"
    r"第三人称|视角偏|画面里不要|只画.{0,16}不画|重画|再画一张|补一张|"
    r"按.{1,18}(?:样子|角度|姿势|含着|含深|跪着|站着|侧面|正面|第一人称|低头|看见的画|画)|"
    r"(?:上一张|这张|那张|第一张).{0,16}(?:画|停在|偏|糊|不对|没贴上|还在|不该在)|"
    r"(?:换|切到|切不过去|切回).{0,14}(?:再画|重画|画|底模)|"
    r"先对(?:一下|上)|先去翻|先翻|先查|先看一眼|我先对一下)",
    re.IGNORECASE,
)


def is_ooc_tool_preamble(text: str) -> bool:
    """判定一段短前导文本是否属于出戏的工具报幕/内心独白/重画说明。"""
    t = (text or "").strip()
    if not t:
        return False
    if _INNER_THOUGHT_PREAMBLE_RE.search(t):
        return True
    if t.startswith("[[reply:") or _NARRATIVE_BRACKET_RE.search(t):
        return False
    return bool(_OOC_PREAMBLE_RE.search(t))


def should_suppress_tool_preamble(
    text: str,
    tool_names: Iterable[str] | None = None,
    *,
    max_chars: int = 80,
) -> bool:
    """结合工具类型与出戏特征判断是否拦截工具前短旁白。

    * 幕后准备类工具（切底模、调 hires、查 LoRA/记忆/世界观等）所有不超过
      `max_chars` 的短前导一律拦截；
    * 可见等待类画图工具（`VISIBLE_WAIT_TOOLS`）仅拦截命中出戏报幕特征的文本，
      入戏角色回复与入戏短垫话予以放行；
    * 超过 `max_chars` 的长正文不拦截。
    """
    t = (text or "").strip()
    if not t or len(t) > max_chars:
        return False
    names = [str(n or "").strip().lower() for n in (tool_names or ()) if str(n or "").strip()]
    if names and not any(n in VISIBLE_WAIT_TOOLS for n in names):
        return True
    return is_ooc_tool_preamble(t)


def sent_text_should_replace(framework_text: str, sent_text: str) -> bool:
    """流式实际发出的全文是否应替换框架交回的 completion_text。

    provider 在流末尾被判 content_filter 时，框架只把最终那家（fallback）
    的正文交回来，用户先看到的那段不在里面。此时以实发全文为准，避免状态
    日志/历史缺段。

    Args:
        framework_text: 框架最终交回的 completion_text。
        sent_text: 流式层实际发出的清洗后正文。

    Returns:
        实发全文更长时返回 True。
    """
    if not sent_text:
        return False
    return len(sent_text) > len(framework_text or "")
