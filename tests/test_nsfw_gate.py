# -*- coding: utf-8 -*-
"""非 NSFW 会话的提示词卫生：不许出现"怎么写"，只许一句"别写"。

为什么单独钉这一组
------------------
用户口径（2026-11-27）：**允许 NSFW 的会话才带写法规范**；不允许的会话
只留一句「当前对话禁止色情内容」（对特权用户可松口，但不给写法——让模型
自己发挥）。否则每轮白烧几 KB，还会把普通群聊的模型往露骨方向带。

两个泄漏点，各一条测试：
1. 框架的 `build_skills_prompt()` 把 `data/skills/*` 的「名称+描述」塞进**每个**
   会话的 system prompt —— 连普通群聊都能看到「NSFW 场景的推进策略…」；
2. 动态段的限制语原来对特权用户整条消失，等于"没开 NSFW 却什么都不说"。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.inject import (NSFW_SKILLS, build_inject_text,  # noqa: E402
                         strip_nsfw_skills)
from core.state import MemberState  # noqa: E402


SKILLS_PROMPT = """## Skills

You have specialized skills.

### Available skills

- **func_auto_sex**: NSFW 场景的推进策略 - 一轮把同一个动作写深写完。
  File: `I:/x/data/skills/func_auto_sex/SKILL.md`
- **func_nsfw_plot**: 发情向剧情引导 —— 让角色进入发情状态。
  File: `I:/x/data/skills/func_nsfw_plot/SKILL.md`
- **func_private_msg_format**: 私聊消息格式规范。
  File: `I:/x/data/skills/func_private_msg_format/SKILL.md`

### Skill rules

1. **Discovery** — …
"""


def test_strip_removes_nsfw_skills_only():
    got = strip_nsfw_skills(SKILLS_PROMPT)
    for name in NSFW_SKILLS:
        assert name not in got, f"{name} 还在清单里"
    # 非 NSFW 的技能与规则段必须完好
    assert "func_private_msg_format" in got
    assert "Skill rules" in got
    # File: 行跟着条目一起走
    assert "func_auto_sex/SKILL.md" not in got
    assert "func_private_msg_format/SKILL.md" in got


def test_strip_is_noop_when_nothing_to_remove():
    text = "## Skills\n\n- **other**: 普通技能\n  File: `x`\n"
    assert strip_nsfw_skills(text) == text
    assert strip_nsfw_skills("") == ""


def test_strip_is_idempotent():
    once = strip_nsfw_skills(SKILLS_PROMPT)
    assert strip_nsfw_skills(once) == once


def test_strip_rewrites_example_path():
    """规则段里拿第一个技能当示例路径——条目删了，示例也不能留名字。"""
    text = ("## Skills\n\n### Available skills\n\n"
            "- **func_auto_sex**: NSFW 推进。\n  File: `x/func_auto_sex/SKILL.md`\n"
            "- **other_skill**: 普通技能。\n  File: `x/other_skill/SKILL.md`\n\n"
            "### Skill rules\n\n3. e.g. `type \"x/func_auto_sex/SKILL.md\"`\n")
    got = strip_nsfw_skills(text)
    assert "func_auto_sex" not in got
    assert "other_skill/SKILL.md" in got          # 示例换成幸存的那个


def test_strip_drops_whole_section_when_only_nsfw_skills():
    """只剩 NSFW 技能时整段删掉：只留"你有技能"加七条规则是纯浪费。"""
    text = ("前置说明\n\n## Skills\n\n### Available skills\n\n"
            "- **func_auto_sex**: NSFW 推进。\n  File: `x`\n\n"
            "### Skill rules\n\n1. …\n")
    got = strip_nsfw_skills(text)
    assert "## Skills" not in got and "func_auto_sex" not in got
    assert got.strip() == "前置说明"


def test_dynamic_block_never_carries_how_to():
    """动态段只放状态与上下文，**任何"怎么写"的句子都不许进**。

    2026-11-27 的决定：写法规范只在 stable 段末尾那一块（部位名词表也在那），
    动态段不再每轮压提示 —— 用户会自己人工提醒模型注意规则。这条测试是防止
    以后又把"部位写名词/括号几块"之类塞回动态段：那样既重复烧预算，
    也会和 stable 段的口径打架。
    """
    st = MemberState()
    common = dict(display_name="她", tier="2", cfg={"thinking_mode": "关闭"},
                  msg_mode=1)
    for nsfw in (True, False):
        dyn = build_inject_text(st, "42", "在吗", nsfw_enabled=nsfw, **common)
        for bad in ("部位", "括号", "名词表", "穴口", "乳尖", "L3", "漏音"):
            assert bad not in dyn, f"动态段里出现了写法指引（nsfw={nsfw}）：{bad}"


def test_restriction_line_says_dont_without_teaching():
    """非 NSFW 会话：一句"别写"；对特权用户说明可松口，但不教怎么写。"""
    st = MemberState()
    common = dict(display_name="她", tier="2", cfg={"thinking_mode": "关闭"},
                  nsfw_enabled=False, msg_mode=2)

    plain = build_inject_text(st, "42", "在吗", **common)
    assert "禁止色情内容" in plain
    # 不许出现"怎么写"的任何痕迹
    for bad in ("露骨内容规范", "括号", "L3", "部位", "♡"):
        assert bad not in plain, f"非 NSFW 会话里出现了写法指引：{bad}"

    priv = build_inject_text(st, "42", "在吗", unrestricted={"42"}, **common)
    assert "没有开启露骨内容" in priv
    assert "自己把握" in priv and "不用给写法" in priv
    for bad in ("露骨内容规范", "括号", "L3", "部位"):
        assert bad not in priv, f"特权用户也不该看到写法指引：{bad}"
