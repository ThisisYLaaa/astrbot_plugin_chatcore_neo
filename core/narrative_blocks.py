# -*- coding: utf-8 -*-
"""剧情向统一块解析与说话人状态机。

职责：
1. 将模型输出按「动作块（括号描写）」与「语言块（台词）」流式切开；
   - 括号外 `\n` 与 `\n\n` 统一作为边界（兼容 Grok 单换行与 DeepSeek 空行）；
   - 单换行紧跟明显未完标点（`，、：,:`）时自动与下一行续句合并；
   - 括号内嵌套与换行保持完整，绝不拆开；
   - 超长无换行台词按句末标点或硬切上限兜底，多人时续段仍自动补上 `（人格名）`。
2. 说话人轻标状态机：
   - 已知在场 `【人格名】`（顶层任意位置）与行首 `[人格名]` 切换持续说话人 `current_speaker`；
   - 未知行首 `【xxx】`（1~12 字无标点空白）清空说话人并保留原文（绝不瞎猜或借用前一人音色）；
   - 句中 `【明日停水】` / `[0]` / `[小刻]` 当作普通台词，绝不误切；
   - 兼容旧式单块直写 `（人格名）台词`（仅对紧随这一块台词生效，不污染后续动作/台词）；
   - 动作块不改变 `current_speaker`，对外渲染不挂名牌。
3. 协议标记归属：
   - 紧贴在名牌之前的 `[[reply:...]]` / `[[at:...]]`（含中文别名）绑定到后随说话人的第一条气泡，
     绝不粘在前一个说话人尾部。
4. 流式与批量完全同源：逐分片、逐字、整段输入产出完全一致的块序列。
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from .output import LEADING_CONTINUATION_PUNCT, _MARK_RE, legacy_marks_to_newlines

_PAREN_OPEN = "（("
_PAIRS = {"（": "）", "(": ")", "【": "】", "[": "]"}
_MARK_MAX = 64
_SENT_END = "。！？!?…~～♪"
_CONTINUE_PUNCT = "，、：,:"

# 未知角色名牌正则：仅限行首、短词（1~12 字符）、不含标点与空白
_UNKNOWN_HDR_RE = re.compile(r"【([^【】\r\n，。！？、；：,.!?;:\s]{1,12})】")
_CARRY_RE = re.compile(r"§\s*\d*$")


@dataclass
class NarrativeBlock:
    kind: str                  # "action" | "speech"
    text: str                  # 净内容（action 含括号；speech 不含补上的名牌与 prefix_markers）
    speaker: str = ""          # 明确归属角色显示名；单人或未归属/动作时为空
    prefix_markers: str = ""   # 绑定到本气泡前方的协议标记（如 "[[at:123]]"）
    explicit_tag: bool = False # 该块是否由模型在原文中直接带了 `（人格名）` 单块署名

    def render(self, *, multi: bool) -> str:
        """渲染成发往 QQ 的气泡文本。"""
        body = self.text
        if self.kind == "speech" and multi and self.speaker:
            body = f"（{self.speaker}）{body}"
        if self.prefix_markers:
            return f"{self.prefix_markers}{body}"
        return body

    @property
    def tts_text(self) -> str:
        return self.text if self.kind == "speech" else ""


def _build_known_alt(names) -> str:
    cand = sorted(
        {str(n).strip() for n in (names or ()) if str(n or "").strip()},
        key=len,
        reverse=True,
    )
    return "|".join(re.escape(n) for n in cand)


def _match_close_same(text: str, i: int) -> int | None:
    """只配对同类括号（`（` 配 `）`，`(` 配 `)`），允许嵌套。"""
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


def _eat_punct_run(text: str, idx: int) -> int:
    while idx < len(text) and text[idx] in _SENT_END:
        idx += 1
    return idx


def _sent_ends(text: str, start: int) -> list[int]:
    out: list[int] = []
    n = len(text)
    i = max(1, int(start or 1))
    while i < n:
        ch = text[i - 1]
        if ch in _SENT_END:
            nxt = text[i] if i < n else ""
            if not (nxt and nxt in _SENT_END):
                out.append(i)
        i += 1
    return out


class BlockStreamParser:
    """流式剧情向块解析器：feed(chunk) 立即吐出已闭合的 NarrativeBlock。"""

    def __init__(
        self,
        names=(),
        *,
        max_len: int = 120,
        min_len: int = 8,
        hold_limit: int = 0,
    ) -> None:
        self.names = tuple(dict.fromkeys(str(n).strip() for n in (names or ()) if str(n or "").strip()))
        self.name_set = set(self.names)
        self.alt = _build_known_alt(self.names)
        self.known_full_re = (
            re.compile(rf"【[ \t]*({self.alt})[ \t]*】") if self.alt else None
        )
        self.known_half_re = (
            re.compile(rf"\[[ \t]*({self.alt})[ \t]*\]") if self.alt else None
        )
        self.known_paren_re = (
            re.compile(rf"[（(][ \t]*({self.alt})[ \t]*[）)]") if self.alt else None
        )
        self.max_len = max(0, int(max_len or 0))
        self.min_len = max(1, int(min_len or 8))
        self.hold_limit = int(hold_limit or max(240, self.max_len * 4))

        self.buf = ""
        self.carry = ""
        self.at_line_start = True
        self.current_speaker = ""
        self.oneshot_speaker = ""
        self.oneshot_active = False
        self.pending_markers = ""
        self.speech_buf = ""
        self.awaiting_cont = False  # speech_buf 末尾以续句标点+单换行挂起
        self.speech_explicit = False
        self.speech_speaker = ""

    def reset_speaker(self) -> None:
        """工具中断或新回合开始时清零说话人上下文。"""
        self.current_speaker = ""
        self.oneshot_speaker = ""
        self.oneshot_active = False

    def clear_pending(self) -> None:
        """清空当前未发送的缓冲内容（如丢弃工具前出戏报幕）。"""
        self.buf = ""
        self.carry = ""
        self.speech_buf = ""
        self.pending_markers = ""
        self.awaiting_cont = False
        self.speech_explicit = False
        self.speech_speaker = ""
        self.at_line_start = True

    def feed(self, chunk: str) -> list[NarrativeBlock]:
        t = chunk or ""
        if not t:
            return []
        t = self.carry + t
        self.carry = ""
        m = _CARRY_RE.search(t)
        if m:
            self.carry = t[m.start():]
            t = t[:m.start()]
        if not t:
            return []
        self.buf += legacy_marks_to_newlines(t).replace("\r\n", "\n").replace("\r", "\n")
        return self._drain(final=False)

    def flush(self) -> list[NarrativeBlock]:
        if self.carry:
            self.buf += legacy_marks_to_newlines(self.carry).replace("\r\n", "\n").replace("\r", "\n")
            self.carry = ""
        out = self._drain(final=True)
        if self.speech_buf.strip():
            out.extend(self._emit_speech(self.speech_buf.strip()))
            self.speech_buf = ""
            self.awaiting_cont = False
        # 收尾若只剩未消费标记（极罕见），不丢弃
        if self.pending_markers:
            out.append(NarrativeBlock(
                kind="speech",
                text="",
                speaker="",
                prefix_markers=self.pending_markers,
            ))
            self.pending_markers = ""
        self.reset_speaker()
        self.at_line_start = True
        return out

    # ------------------------------------------------------------ 内部工具
    def _effective_speaker(self) -> str:
        if self.oneshot_active:
            return self.oneshot_speaker
        return self.current_speaker

    def _take_markers(self) -> str:
        mk = self.pending_markers
        self.pending_markers = ""
        return mk

    def _emit_speech(self, text: str, *, force_speaker: str | None = None,
                     explicit: bool | None = None) -> list[NarrativeBlock]:
        body = text.strip()
        if not body:
            return []
        spk = self.speech_speaker if force_speaker is None else force_speaker
        exp = self.speech_explicit if explicit is None else explicit
        # 若没有明确记录 speech_speaker（例如直接调用），取当前说话人
        if force_speaker is None and not self.speech_buf:
            spk = self._effective_speaker()
        out: list[NarrativeBlock] = []
        # 超长兜底切分：仅在 > max_len 且没有更早自然边界时触发
        rem = body
        first = True
        while self.max_len and len(rem) > self.max_len:
            cut = self._pick_long_cut(rem)
            if cut <= 0 or cut >= len(rem):
                break
            head = rem[:cut].strip()
            rem = rem[cut:].strip()
            if head:
                out.append(NarrativeBlock(
                    kind="speech",
                    text=head,
                    speaker=spk if self.name_set else "",
                    prefix_markers=self._take_markers() if first else "",
                    explicit_tag=exp if first else False,
                ))
                first = False
        if rem:
            out.append(NarrativeBlock(
                kind="speech",
                text=rem,
                speaker=spk if self.name_set else "",
                prefix_markers=self._take_markers() if first else "",
                explicit_tag=exp if first else False,
            ))
        # 单块直写署名消费完毕后立刻回收
        self.oneshot_active = False
        self.oneshot_speaker = ""
        self.speech_explicit = False
        self.speech_speaker = ""
        return out

    def _flush_pending_speech(self, out: list[NarrativeBlock]) -> None:
        if self.speech_buf.strip():
            out.extend(self._emit_speech(self.speech_buf))
        self.speech_buf = ""
        self.awaiting_cont = False

    def _append_speech_char_or_slice(self, seg: str, out: list[NarrativeBlock]) -> None:
        if not seg:
            return
        if not self.speech_buf:
            s = seg.lstrip(" \t")
            if not s:
                return
            self.speech_speaker = self._effective_speaker()
            self.speech_explicit = self.oneshot_active
            self.speech_buf = s
        else:
            if self.awaiting_cont:
                self.speech_buf += "\n" + seg.lstrip(" \t")
                self.awaiting_cont = False
            else:
                self.speech_buf += seg
        # 在线长文本超限时提前在句末吐出，防止无限缓冲
        if self.max_len and len(self.speech_buf.strip()) > self.max_len:
            raw = self.speech_buf
            cut = self._pick_long_cut(raw)
            if 0 < cut < len(raw):
                head = raw[:cut].strip()
                tail = raw[cut:].lstrip(" \t")
                saved_spk = self.speech_speaker
                saved_exp = self.speech_explicit
                self.speech_buf = ""
                if head:
                    out.append(NarrativeBlock(
                        kind="speech",
                        text=head,
                        speaker=saved_spk if self.name_set else "",
                        prefix_markers=self._take_markers(),
                        explicit_tag=saved_exp,
                    ))
                self.speech_buf = tail
                self.speech_speaker = saved_spk
                self.speech_explicit = False

    def _pick_long_cut(self, text: str) -> int:
        for idx in _sent_ends(text, self.min_len):
            if idx > self.max_len:
                break
            if any(ch.isalnum() for ch in text[:idx]):
                return _eat_punct_run(text, idx)
        cut = self.max_len
        while cut < len(text) and text[cut] in LEADING_CONTINUATION_PUNCT:
            cut += 1
        return cut

    def _starts_header_ahead(self, s: str, *, line_start: bool) -> bool:
        """检查 `s` 开头（略过水平空白）是不是已知或未知（行首）名牌。"""
        st = s.lstrip(" \t")
        if not st:
            return False
        if self.known_full_re and self.known_full_re.match(st):
            return True
        if line_start and self.known_half_re and self.known_half_re.match(st):
            return True
        if line_start and self.name_set and _UNKNOWN_HDR_RE.match(st):
            return True
        return False

    def _maybe_incomplete_token(self, s: str, final: bool) -> bool:
        """流式未完结前缀判定：等更多字符到达后再决定是不是名牌/协议标记。"""
        if final or not s:
            return False
        ch = s[0]
        if ch in ("[", "【"):
            if len(s) >= _MARK_MAX:
                return False
            closer = _PAIRS[ch]
            return closer not in s and "\n" not in s
        return False

    def _next_is_speech_for_oneshot(self, rest: str, final: bool) -> int:
        """判断旧式 `（人格名）` 后方是否紧跟台词：
        返回 1=紧跟台词，0=不是台词（独立动作/空行/另一括号/文末），-1=流式等待更多字符。
        """
        i = 0
        while i < len(rest) and rest[i] in " \t":
            i += 1
        if i >= len(rest):
            return 0 if final else -1
        ch = rest[i]
        if ch in _PAREN_OPEN or ch == "\n":
            return 0
        if ch in ("【", "["):
            tail = rest[i:]
            if self._maybe_incomplete_token(tail, final):
                return -1
            if _MARK_RE.match(tail):
                return 0
            if self.known_full_re and self.known_full_re.match(tail):
                return 0
            if self.at_line_start and self.known_half_re and self.known_half_re.match(tail):
                return 0
        return 1

    # ------------------------------------------------------------ 主扫描循环
    def _drain(self, *, final: bool) -> list[NarrativeBlock]:
        out: list[NarrativeBlock] = []
        while self.buf:
            # 1) 正在等待逗号/顿号后单换行的下一行以决定是否续句合并
            if self.awaiting_cont:
                # 先看 buf 开头是否为空白/换行/标记/括号/名牌
                ws_i = 0
                while ws_i < len(self.buf) and self.buf[ws_i] in " \t":
                    ws_i += 1
                if ws_i >= len(self.buf):
                    if not final:
                        break
                    self.buf = ""
                    self._flush_pending_speech(out)
                    break
                nxt = self.buf[ws_i:]
                if nxt[0] == "\n":
                    # 其实是空行（\n\n），强制断开
                    self.buf = nxt[1:]
                    self.at_line_start = True
                    self._flush_pending_speech(out)
                    continue
                if self._maybe_incomplete_token(nxt, final):
                    break
                if (nxt[0] in _PAREN_OPEN
                        or _MARK_RE.match(nxt)
                        or self._starts_header_ahead(nxt, line_start=True)):
                    # 下一行是动作/标记/名牌 → 立刻断开上一句，继续正常解析
                    self.buf = nxt
                    self._flush_pending_speech(out)
                    continue
                # 否则下一行是普通台词 → 合并进同一语言块
                self.buf = nxt
                self.at_line_start = False

            ch = self.buf[0]

            # 2) 行首水平空白跳过
            if ch in " \t" and not self.speech_buf:
                self.buf = self.buf[1:]
                continue

            # 3) 换行处理
            if ch == "\n":
                if not self.speech_buf:
                    self.buf = self.buf[1:]
                    self.at_line_start = True
                    continue
                # speech_buf 非空，看是不是以续句标点结尾
                stripped = self.speech_buf.rstrip(" \t")
                if stripped and stripped[-1] in _CONTINUE_PUNCT and not final:
                    if len(self.buf) == 1:
                        # 只有单个 \n，等下一字符确认是否空行或新块
                        break
                    if self.buf[1] != "\n":
                        # 单换行 + 续句标点：挂起等下一行开头
                        self.buf = self.buf[1:]
                        self.at_line_start = True
                        self.awaiting_cont = True
                        continue
                # 普通换行或空行：立刻弹出语言块气泡！
                self.buf = self.buf[1:]
                self.at_line_start = True
                self._flush_pending_speech(out)
                continue

            # 4) 协议标记 `[[reply:...]]` / `[[at:...]]`
            if ch in ("[", "【"):
                if self._maybe_incomplete_token(self.buf, final):
                    break
                mm = _MARK_RE.match(self.buf)
                if mm:
                    token = mm.group(0)
                    after = self.buf[mm.end():]
                    # 紧贴在名牌前方的标记：归给后面的新说话人！
                    after_ws = after.lstrip(" \t")
                    if not after_ws and not final:
                        # 后面还没来字符，先等等确认是不是紧接【姓名】
                        break
                    hdr_follows = self._starts_header_ahead(after, line_start=True)
                    if hdr_follows:
                        self._flush_pending_speech(out)
                        self.pending_markers += token
                        self.buf = after
                        self.at_line_start = True
                        continue
                    if not self.speech_buf:
                        self.pending_markers += token
                        self.buf = after
                        # 行首协议标记后面依然视为逻辑行首（兼容 `[[reply:123]]【小刻】`）
                        continue
                    # 句中普通标记，跟当前台词留在同一块
                    self._append_speech_char_or_slice(token, out)
                    self.buf = after
                    self.at_line_start = False
                    continue

            # 5) 已知作用域换人名牌：`【人格名】`（顶层任意位置）或 行首 `[人格名]`
            if self.known_full_re and ch == "【":
                mh = self.known_full_re.match(self.buf)
                if mh:
                    self._flush_pending_speech(out)
                    self.current_speaker = mh.group(1).strip()
                    self.oneshot_active = False
                    self.oneshot_speaker = ""
                    self.buf = self.buf[mh.end():]
                    self.at_line_start = False
                    continue
            if self.known_half_re and ch == "[" and self.at_line_start:
                mh = self.known_half_re.match(self.buf)
                if mh:
                    self._flush_pending_speech(out)
                    self.current_speaker = mh.group(1).strip()
                    self.oneshot_active = False
                    self.oneshot_speaker = ""
                    self.buf = self.buf[mh.end():]
                    self.at_line_start = False
                    continue

            # 6) 未知行首 `【xxx】`：仅限行首短词，清空说话人并保留原文
            if self.name_set and ch == "【" and self.at_line_start:
                mu = _UNKNOWN_HDR_RE.match(self.buf)
                if mu:
                    self._flush_pending_speech(out)
                    self.current_speaker = ""
                    self.oneshot_active = False
                    self.oneshot_speaker = ""
                    raw_tag = mu.group(0)
                    self.speech_buf = raw_tag
                    self.speech_speaker = ""
                    self.speech_explicit = False
                    self.buf = self.buf[mu.end():]
                    self.at_line_start = False
                    continue

            # 7) 动作括号块（含兼容旧式 `（人格名）台词`）
            if ch in _PAREN_OPEN:
                end = _match_close_same(self.buf, 0)
                if end is None:
                    if not final and len(self.buf) <= self.hold_limit:
                        break
                    # 超过 hold_limit 或流结束仍未闭合：当作普通台词字符放行，绝不卡死
                    self._flush_pending_speech(out) if False else None
                    self._append_speech_char_or_slice(ch, out)
                    self.buf = self.buf[1:]
                    self.at_line_start = False
                    continue
                block_txt = self.buf[:end]
                rest = self.buf[end:]
                # 兼容旧式单块直写 `（人格名）台词`
                if self.known_paren_re and self.known_paren_re.fullmatch(block_txt):
                    nm = self.known_paren_re.fullmatch(block_txt).group(1).strip()
                    verdict = self._next_is_speech_for_oneshot(rest, final)
                    if verdict == -1:
                        break
                    if verdict == 1:
                        self._flush_pending_speech(out)
                        self.oneshot_speaker = nm
                        self.oneshot_active = True
                        self.buf = rest
                        self.at_line_start = False
                        continue
                # 普通动作块：先吐出前面攒着的台词，再单独弹出动作气泡
                self._flush_pending_speech(out)
                out.append(NarrativeBlock(
                    kind="action",
                    text=block_txt,
                    speaker="",
                    prefix_markers=self._take_markers(),
                ))
                self.buf = rest
                self.at_line_start = False
                continue

            # 8) 普通文本：吃到下一个可能触发边界的字符
            next_stop = len(self.buf)
            for idx in range(1, len(self.buf)):
                c = self.buf[idx]
                if c in "\n（([" or c == "【":
                    next_stop = idx
                    break
            seg = self.buf[:next_stop]
            self._append_speech_char_or_slice(seg, out)
            self.buf = self.buf[next_stop:]
            self.at_line_start = False

        return out


def parse_narrative_blocks(
    text: str,
    names=(),
    *,
    max_len: int = 0,
    min_len: int = 8,
) -> list[NarrativeBlock]:
    """整段解析入口（与 BlockStreamParser 流式结果完全一致）。"""
    p = BlockStreamParser(names=names, max_len=max_len, min_len=min_len)
    return p.feed(text or "") + p.flush()


def render_narrative_messages(
    text: str,
    names=(),
    *,
    max_len: int = 0,
    min_len: int = 8,
) -> list[str]:
    """按 QQ 气泡渲染：单人原样；多人动作块无名牌、语言块自动前缀 `（人格名）`。"""
    multi = len({str(n).strip() for n in (names or ()) if str(n or "").strip()}) > 1
    blocks = parse_narrative_blocks(text, names if multi else (), max_len=max_len, min_len=min_len)
    return [b.render(multi=multi) for b in blocks if b.render(multi=multi).strip()]
