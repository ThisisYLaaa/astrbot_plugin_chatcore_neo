# -*- coding: utf-8 -*-
"""风格库（core/style_bank.py）的单元测试。

覆盖：场景标签识别、样例挑选、渲染与截断顺序、读写往返、概览统计。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import style_bank as sb  # noqa: E402

BANK = {
    "card": "【风格卡】短句起手。",
    "lexicon": "【用词表】那里→具体部位。",
    "exemplars": [
        {"id": "a", "tags": ["亲吻"], "level": "L3", "text": "样例A" * 20, "enabled": True},
        {"id": "b", "tags": ["过程"], "level": "L4", "text": "样例B" * 20, "enabled": True},
        {"id": "c", "tags": ["亲吻"], "level": "L4", "text": "样例C" * 20, "enabled": False},
    ],
}


def test_detect_tags_hit():
    assert sb.detect_tags("低头吻她一下") == ["亲吻"]
    assert "羞耻" in sb.detect_tags("弹幕刷得发白，她脸红了")


def test_detect_tags_miss():
    assert sb.detect_tags("今天天气不错") == []
    assert sb.detect_tags("") == []


def test_select_prefers_tag_and_skips_disabled():
    picks = sb.select(BANK, ["亲吻"], limit=2)
    ids = [p["id"] for p in picks]
    assert ids[0] == "a"           # 命中的优先
    assert "c" not in ids          # 禁用的不出现
    assert "b" in ids              # 不够就补位


def test_select_limit_zero():
    assert sb.select(BANK, ["亲吻"], limit=0) == []


def test_select_empty_bank():
    assert sb.select({}, ["亲吻"], limit=2) == []


def test_render_contains_three_parts():
    picks = sb.select(BANK, ["亲吻"], limit=1)
    out = sb.render(BANK, picks, max_chars=1000)
    assert "【风格卡】" in out
    assert "【用词表】" in out
    assert sb.EXEMPLAR_HEADER in out
    assert "样例A" in out


def test_render_truncates_exemplars_first():
    picks = sb.select(BANK, ["亲吻"], limit=2)
    long_bank = dict(BANK, card="卡" * 400, lexicon="词" * 400)
    out = sb.render(long_bank, picks, max_chars=900)
    assert "卡" * 400 in out        # 卡永不截断
    assert len(out) <= 900
    assert "样例A" not in out or "样例B" not in out


def test_render_keeps_card_when_everything_else_dropped():
    picks = sb.select(BANK, ["亲吻"], limit=2)
    long_bank = dict(BANK, card="卡" * 800, lexicon="词" * 800)
    out = sb.render(long_bank, picks, max_chars=300)
    assert out == "卡" * 800 or ("卡" in out and "【用词表】" not in out)


def test_render_empty_bank():
    assert sb.render({}, [], 900) == ""


def test_save_and_load_roundtrip():
    # 本仓库的跑法是 `run_tests.py` 直接 `fn()`，没有 pytest 的 tmp_path 注入，
    # 所以这里自己开临时目录（原来写成 `tmp_path` 参数会 TypeError，整条跑不起来）。
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "style_bank.json")
        sb.save(p, BANK)
        got = sb.load(p)
        assert got["card"] == BANK["card"]
        assert len(got["exemplars"]) == 3
        assert json.loads(open(p, encoding="utf-8").read())["exemplars"][0]["id"] == "a"


def test_load_missing_returns_empty():
    with tempfile.TemporaryDirectory() as td:
        assert sb.load(os.path.join(td, "nope.json")) == {}


def test_load_broken_returns_empty():
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "bad.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{not json")
        assert sb.load(p) == {}


def test_summarize():
    s = sb.summarize(BANK)
    assert s["exemplars"] == 3
    assert s["enabled_exemplars"] == 2
    assert s["card_chars"] == len(BANK["card"])
