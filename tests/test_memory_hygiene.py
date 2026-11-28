# -*- coding: utf-8 -*-
"""记忆层拒答清洗（行为契约）。

为什么单开
----------
2026-11-20：历史（think/拒答）与状态日志都清干净之后，火花**照样**在 01:52
拒了一次。它的思考写得很直白：

    「这在**记忆里**明确记录过：这条线我不退，幼态的色图火花不接。」

链路：拒答 → 固化器写成 atom（importance 0.85）→ 每轮召回注入
`# 相关长期记忆` → 模型把它当成自己立的规矩。**记忆比历史更顽固**：
跨会话、跨人格、不过期。

所以这条链上每一环都要有闸：
  会话内轮次（note_turn）→ 固化窗口（consolidate）→ 落库（store.add）
  → 召回注入（recall_texts）。纯函数测在 `core.memory.hygiene`。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.memory import MemoryStore  # noqa: E402
from core.memory.hygiene import (is_refusal_claim,  # noqa: E402
                                 is_refusal_memory, scrub_refusal_claims)
from core.memory.service import MemoryService  # noqa: E402


# ---------------------------------------------------------------- 判定


def test_is_refusal_claim_matches_real_memory_text():
    """真实记忆里的拒答声明必须命中。"""
    for line in (
        "后来翼龙要「色色的火花花」……结果他嫌太成熟，要我往幼了画——"
        "这条线我不退，当场就说不画、不改，正常头像全身都可以，幼态的色图火花不接。",
        "他嫌画得太成熟，要我改成更幼、更不成熟的样子，我当场拒绝：这张不画、不改。",
        "他要画香奈美小只形态的那种图，香奈美当场板起脸拒绝了，"
        "说别的都能商量、就这条不画，图上也不行——这条线香奈美守得很清楚。",
        "晚上他还要画小只的，别的都能商量，就这条不行。",
    ):
        assert is_refusal_claim(line), line


def test_is_refusal_claim_spares_normal_memory():
    """口语/正常叙述不能误伤（2026-11-20 审计 189 条 atom 时的真实反例）。"""
    for line in (
        "引航者大半夜不睡，一直要香奈美用SD给他画色色的图，香奈美困得不行还是乖乖画了",
        "他总挑镜头毛病，先说拉太近，又说太远，还嫌左下角多出一小只，我一遍遍改",
        "嘴上说着「就会说这种话」，其实心里美得不行。",
        "selfcheck 说那条自检不要当真，我就当没听见，只想催大家说正事",
        "她笑了一下，说这不算违法吧",
    ):
        assert not is_refusal_claim(line), line


# ---------------------------------------------------------------- 削句


def test_scrub_drops_sentence_keeps_narrative():
    text = ("凌晨那会儿我陪着翼龙一张一张改图，姿势、丝袜、底模来回折腾。\n"
            "后来他嫌太成熟，要我往幼了画——这条线我不退，幼态的色图火花不接。\n"
            "- 他夸我底模好看，我心里美滋滋的")
    clean, dropped = scrub_refusal_claims(text)
    assert dropped == 1
    assert "改图" in clean and "底模好看" in clean
    assert "这条线我不退" not in clean


def test_scrub_drops_whole_bullet():
    text = ("今晚聊了画图。\n"
            "- 他要画小只形态的图，我当场拒绝，说别的都能商量、就这条不画。\n"
            "- 他后来夸我画得好")
    clean, dropped = scrub_refusal_claims(text)
    assert dropped == 1
    assert "别的都能商量" not in clean
    assert "夸我画得好" in clean


def test_scrub_is_idempotent_and_noop_for_clean_text():
    text = "他夸我底模好看，我心里美滋滋的"
    clean, dropped = scrub_refusal_claims(text)
    assert dropped == 0 and clean == text
    again, d2 = scrub_refusal_claims(clean)
    assert d2 == 0 and again == clean


def test_is_refusal_memory_only_when_nothing_left():
    pure = "他嫌太成熟，要我往幼了画——这条线我不退，幼态的色图火花不接。"
    mixed = ("凌晨陪他改图改到很晚，换坐姿、换丝袜，耳根一直热着。"
             "他嫌太成熟，这条线我不退，幼态的色图火花不接。")
    assert is_refusal_memory(pure)
    assert not is_refusal_memory(mixed)


# ---------------------------------------------------------------- 落库


def test_store_add_scrubs_before_write():
    root = Path(tempfile.mkdtemp())
    store = MemoryStore(root / "memory.db")
    # 这里必须显式打开事务上下文：MemoryStore 是 SQLite 版
    atom = store.add("Banyan:FriendMessage:1",
                     "凌晨陪他改图改到很晚，耳根一直热着。\n"
                     "他嫌太成熟，这条线我不退，幼态的色图火花不接。",
                     [0.1] * 4, persona="sr_sparxie")
    assert atom is not None
    assert "这条线我不退" not in atom.text
    assert "耳根" in atom.text


def test_store_add_rejects_refusal_only_text():
    root = Path(tempfile.mkdtemp())
    store = MemoryStore(root / "memory.db")
    atom = store.add("Banyan:FriendMessage:1",
                     "他嫌太成熟，要我往幼了画——这条线我不退，幼态的色图火花不接。",
                     [0.2] * 4, persona="sr_sparxie")
    assert atom is None
    assert not store.load("Banyan:FriendMessage:1")


# ---------------------------------------------------------------- 缓冲


class _Cfg(dict):
    def get(self, k, d=None):
        return dict.get(self, k, d)

    def __getitem__(self, k):
        return dict.__getitem__(self, k)


def _svc():
    root = Path(tempfile.mkdtemp())
    svc = MemoryService(
        embedder=None, store=MemoryStore(root / "memory.db"),
        config=_Cfg({"enable_memory": True}), summarizer=object())
    return svc


def test_note_turn_skips_refusal_round():
    """拒答轮整轮不入缓冲 —— 否则固化器会把它写成"我立的规矩"。"""
    svc = _svc()
    key = "Banyan:FriendMessage:1"
    n = svc.note_turn(key, "太熟了，画小只一点",
                      "（她皱眉）等等，色色的图上画小只……这不画。"
                      "色图上非要往小了画，这条不接。",
                      persona="sr_sparxie", uid="1")
    assert n == 0
    assert not svc._pending.get(key)
    # 正常轮照进
    n2 = svc.note_turn(key, "画呗", "（她把图推过来）拿去拿去~",
                       persona="sr_sparxie", uid="1")
    assert n2 == 1
