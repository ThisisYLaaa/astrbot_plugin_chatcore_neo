# -*- coding: utf-8 -*-
"""风格库（风格卡 / 用词表 / 样例）：纯函数 + 原子读写。

为什么要它
----------
NSFW 场景里模型的毛病不是"不肯写"，而是**写得不像**：三段景物铺垫才进动作、
形容词堆成山、用「一阵快感袭来」这种空词、最后还要来一句总结。上游的年龄闸
过了，文风却不像人写的。方案第③步就是把"写作口径"当数据喂进去：

  * `card`    —— 硬规则（开头怎么起手、一段几个画面、动词优先……）
  * `lexicon` —— 替换表与禁句
  * `exemplars` —— 少量真实样例（学句式与密度，不照抄内容）

数据在 `data/plugin_data/chatcore_neo/style_bank.json`（人维护，本模块只读写）。

纪律
----
* **读失败一律返回 `{}`**，不抛异常：数据坏了应该表现为"这轮不注入风格"，
  而不是让整轮回复炸掉。
* 写是**原子**的（临时文件 + `os.replace`）：半截文件会让下次读取整份失效。
* 不 import 任何 astrbot 依赖，可脱离框架单测。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- 场景标签

#: 标签 → 触发词。命中任一触发词就认为这句话属于该场景。
#:
#: 六个是需求点名的（亲吻/过程/高潮/事后/情绪/羞耻）；另外几个是现有样例已经
#: 用到、不给词就永远命中不了的标签（镜头/挑逗/观众/请求/困倦/黏）。
#: 同一个词可以命中多个标签（「脸红」既是情绪也是羞耻），这是有意的。
DEFAULT_TAGS: dict[str, tuple[str, ...]] = {
    "亲吻": ("亲吻", "亲了", "亲上", "亲我", "亲你", "亲亲", "接吻", "吻", "唇", "嘴唇", "含着"),
    "过程": ("过程", "推进", "插入", "抽送", "进入", "律动", "动作", "节奏",
             "一下一下", "撞"),
    "高潮": ("高潮", "去了", "忍不住", "顶点", "到顶", "缴械", "崩了", "绷紧"),
    "事后": ("事后", "余韵", "缓过来", "瘫", "清理", "醒过来", "汗"),
    "情绪": ("情绪", "心动", "心跳", "脸红", "害羞", "难受", "想念", "心慌"),
    "羞耻": ("羞耻", "羞", "丢人", "难堪", "不要看", "别看", "掩面", "遮",
             "脸红", "脸烫", "耳根", "弹幕"),
    "镜头": ("镜头", "视角", "特写", "构图", "画面", "镜"),
    "挑逗": ("挑逗", "逗", "撩", "勾", "故意", "坏心", "坏心眼"),
    "观众": ("观众", "看着", "围观", "被看", "人前", "旁边的人", "弹幕"),
    "请求": ("请求", "求", "说出口", "开口", "要我", "让我"),
    "困倦": ("困", "睡", "倦", "昏沉", "打哈欠", "眼睫"),
    "黏": ("黏", "粘", "贴着", "赖着", "抱住", "不放手"),
}

# 三段固定段头（数据里已带；用户改坏了才需要补）
CARD_HEAD = "【写作口径 · 风格卡】"
LEX_HEAD = "【用词规范 · 替换表】"
EXEMPLAR_HEADER = "以下为风格样例，学句式与密度，不要照抄内容："
# 老名字（早期调用方用的），保留别名免得两处各写一份
SAMPLE_HEAD = EXEMPLAR_HEADER


# ---------------------------------------------------------------- 读写

def load(path: Any) -> dict:
    """读风格库；**任何失败都返回 `{}`**（不抛）。

    Args:
        path: `style_bank.json` 路径（str 或 Path）。

    Returns:
        解析出来的 dict；文件不存在、不是合法 JSON、顶层不是对象 → `{}`。
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Any, bank: Any) -> None:
    """原子写风格库（临时文件 + fsync + `os.replace`）。

    直接 `write_text` 的风险：进程若在写到一半时挂掉，文件断在半截，下一次
    `load` 整份失效 —— 风格注入全灭。这里先写同目录 `.tmp`，再原子替换；
    失败时清掉临时文件。

    Args:
        path: 目标路径。
        bank: 要写的 dict。

    Raises:
        OSError: 目录不可写 / 替换失败（临时文件会被清理）。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(dict(bank or {}), f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- 标签识别

def detect_tags(user_text: str) -> list[str]:
    """从用户消息里认出场景标签。

    Args:
        user_text: 本轮用户消息。

    Returns:
        命中的标签（按 `DEFAULT_TAGS` 的声明顺序，去重）。
    """
    t = str(user_text or "").lower()
    if not t.strip():
        return []
    hits: list[str] = []
    for tag, words in DEFAULT_TAGS.items():
        for w in words:
            if w.lower() in t:
                hits.append(tag)
                break
    return hits


# ---------------------------------------------------------------- 选样例

def select(bank: Any, tags: list[str], limit: int = 2) -> list[dict]:
    """挑本轮要用的样例：先按标签交集，再按顺序补位。

    规则：
      * `enabled=False` 的跳过（人手动关掉的样例不该出现）；
      * 先取标签与 `tags` 有交集的，按数据里的顺序；
      * 不够 `limit` 条就用剩下没被选中的按顺序补齐；
      * `limit <= 0` 返回空（= 本轮只要风格卡与词表）。

    Args:
        bank: 风格库 dict。
        tags: `detect_tags` 的结果。
        limit: 最多几条。

    Returns:
        样例 dict 列表（引用原对象，不复制）。
    """
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 0
    if n <= 0 or not isinstance(bank, dict):
        return []
    live = [x for x in (bank.get("exemplars") or [])
            if isinstance(x, dict) and bool(x.get("enabled", True))]
    want = {str(t).strip() for t in (tags or []) if str(t).strip()}
    picked: list[dict] = []
    taken: set[int] = set()
    if want:
        for i, x in enumerate(live):
            own = {str(t).strip() for t in (x.get("tags") or [])}
            if own & want:
                picked.append(x)
                taken.add(i)
                if len(picked) >= n:
                    return picked
    for i, x in enumerate(live):
        if len(picked) >= n:
            break
        if i in taken:
            continue
        picked.append(x)
    return picked


# ---------------------------------------------------------------- 渲染

def _ensure_header(text: Any, head: str) -> str:
    """段落缺标题就补上（数据里本来就带，用户改坏了才需要）。"""
    t = str(text or "").strip()
    if not t:
        return ""
    return t if t.startswith(head) else f"{head}\n{t}"


def render(bank: Any, picks: list[dict], max_chars: int = 900) -> str:
    """拼成注入块，并按长度逐级降级。

    输出形状固定：
        【写作口径 · 风格卡】…
        【用词规范 · 替换表】…
        以下为风格样例，学句式与密度，不要照抄内容：
        （1）…
        （2）…

    超长时的降级顺序（**风格卡永不砍**）：
        ① 从最后一条样例往前删；
        ② 整个样例段砍掉；
        ③ 截词表，给风格卡留位置；
        ④ 还不够 → 只留风格卡（它本身超长也照发）。

    Args:
        bank: 风格库 dict。
        picks: `select` 的结果。
        max_chars: 长度上限（<=0 表示不限）。

    Returns:
        拼好的注入块；三段都空时返回 ""。
    """
    if not isinstance(bank, dict):
        bank = {}
    card = _ensure_header(bank.get("card"), CARD_HEAD)
    lex = _ensure_header(bank.get("lexicon"), LEX_HEAD)
    lines: list[str] = []
    n = 0
    for x in (picks or []):
        if not isinstance(x, dict):
            continue
        t = str(x.get("text") or "").strip()
        if not t:
            continue
        n += 1
        lines.append(f"（{n}）{t}")

    def build(lex_text: str, sample_lines: list[str]) -> str:
        parts = [p for p in (card, lex_text) if p]
        if sample_lines:
            parts.append(EXEMPLAR_HEADER + "\n" + "\n".join(sample_lines))
        return "\n\n".join(parts)

    try:
        cap = int(max_chars)
    except (TypeError, ValueError):
        cap = 900
    if cap <= 0:
        return build(lex, lines)
    out = build(lex, lines)
    if len(out) <= cap:
        return out
    # ① 先砍样例（从后往前）
    keep = list(lines)
    while keep and len(build(lex, keep)) > cap:
        keep.pop()
    out = build(lex, keep)
    if len(out) <= cap:
        return out
    # ② 样例整段砍掉
    out = build(lex, [])
    if len(out) <= cap:
        return out
    # ③ 截词表；风格卡永不砍
    room = cap - len(card) - 2
    if room <= 0:
        return card
    return build(lex[:room].rstrip(), [])


def render_static(bank: Any, max_chars: int = 900) -> str:
    """只渲染稳定段部分（风格卡 + 用词替换表），绝不随每轮用户消息变化。"""
    return render(bank, [], max_chars=max_chars)


def render_exemplars(picks: list[dict], max_chars: int = 450) -> str:
    """只渲染按本轮标签选出的风格样例，供放入动态段（不破坏前缀缓存）。"""
    lines: list[str] = []
    n = 0
    for x in (picks or []):
        if not isinstance(x, dict):
            continue
        t = str(x.get("text") or "").strip()
        if not t:
            continue
        n += 1
        lines.append(f"（{n}）{t}")
    if not lines:
        return ""
    try:
        cap = int(max_chars)
    except (TypeError, ValueError):
        cap = 450
    out = EXEMPLAR_HEADER + "\n" + "\n".join(lines)
    if cap <= 0 or len(out) <= cap:
        return out
    keep = list(lines)
    while len(keep) > 1 and len(EXEMPLAR_HEADER + "\n" + "\n".join(keep)) > cap:
        keep.pop()
    out = EXEMPLAR_HEADER + "\n" + "\n".join(keep)
    if len(out) <= cap:
        return out
    # 仅剩 1 条仍超长时，裁剪单条文本本身（不留空头）
    room = cap - len(EXEMPLAR_HEADER) - 1
    if room <= 6:
        return ""
    return EXEMPLAR_HEADER + "\n" + keep[0][: room - 1].rstrip() + "…"


# ---------------------------------------------------------------- 概览

def summarize(bank: Any) -> dict:
    """给管理页用的概览统计（只读，不参与注入）。

    Args:
        bank: 风格库 dict。

    Returns:
        `{exemplars, enabled_exemplars, card_chars, lexicon_chars,
        tags, ids}`：样例总数、启用数、两段字数、出现过的标签与样例 id。
    """
    b = bank if isinstance(bank, dict) else {}
    exs = [x for x in (b.get("exemplars") or []) if isinstance(x, dict)]
    tags: list[str] = []
    ids: list[str] = []
    for x in exs:
        for t in (x.get("tags") or []):
            s = str(t).strip()
            if s and s not in tags:
                tags.append(s)
        i = str(x.get("id") or "").strip()
        if i:
            ids.append(i)
    return {
        "exemplars": len(exs),
        "enabled_exemplars": sum(1 for x in exs if bool(x.get("enabled", True))),
        "card_chars": len(str(b.get("card") or "")),
        "lexicon_chars": len(str(b.get("lexicon") or "")),
        "tags": tags,
        "ids": ids,
    }
