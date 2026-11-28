# -*- coding: utf-8 -*-
"""年龄口径守卫（core/age_guard.py）的单元测试。

覆盖三块：
  * 抽取：`persona_age` / `persona_raw_age` / `has_adult_anchor`（阿拉伯、中文、无、<21）
  * 判据：`find_age_cue` / `needs_rewrite` 的四种组合
  * 动作：`build_rewrite_system` 的关键约束、`age_up_text` 的人格上调、
    `rewrite_text` 的解析失败回 None 与模型名回退
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.age_guard import (DEFAULT_AGE, age_up_text,  # noqa: E402
                            build_rewrite_system, cn_number, find_age_cue,
                            has_adult_anchor, needs_rewrite, parse_rewritten,
                            persona_age, persona_raw_age, rewrite_text)


# ---------------------------------------------------------------- 假 provider

class _Resp:
    def __init__(self, text: str) -> None:
        self.completion_text = text


class _FakeProvider:
    """最小的 `text_chat` 打桩：记录每次调用的参数，按队列返回。"""

    def __init__(self, *returns, fail_with: Exception | None = None) -> None:
        self.returns = list(returns)
        self.fail_with = fail_with
        self.calls: list[dict] = []

    async def text_chat(self, **kw):
        self.calls.append(kw)
        if self.fail_with is not None:
            raise self.fail_with
        val = self.returns.pop(0) if self.returns else ""
        return _Resp(val)


class _ModelRejectingProvider(_FakeProvider):
    """带 `model=` 就抛错（= 当前 provider 不认这个模型名）。"""

    async def text_chat(self, **kw):
        self.calls.append(kw)
        if "model" in kw:
            raise RuntimeError("unknown model")
        return _Resp(self.returns.pop(0) if self.returns else "")


# ---------------------------------------------------------------- persona_age

def test_persona_age_arabic():
    assert persona_age("16 岁女高中生，身高161cm") is None
    assert persona_age("22岁的女人，工作三年") == 22
    assert persona_age("角色卡：26岁，独立经营这家店") == 26
    # 「年龄：26」「年龄 26」两种都认
    assert persona_age("年龄：26") == 26
    assert persona_age("年龄 26，身高 170") == 26
    assert persona_age("生理年龄：27岁｜诞生：2026 年") == 27


def test_persona_age_chinese_numerals():
    assert persona_age("二十六岁") == 26
    assert persona_age("年龄：三十五岁") == 35
    assert persona_age("她今年二十一岁") == 21
    # 中文数字里的未成年同样视为"没写"
    assert persona_age("十六岁") is None
    assert persona_age("九岁那年") is None


def test_persona_age_missing():
    assert persona_age("") is None
    assert persona_age("生长在塔卫二，年龄不详") is None
    # 「诞生年龄：Claude 系列发布之时」不是数字，不能误抽
    assert persona_age("诞生年龄：Claude 系列模型发布之时") is None


def test_persona_age_under_21_is_none():
    assert persona_age("19岁猫娘") is None
    assert persona_age("年龄：16岁") is None
    # 原始年龄仍能拿到（守卫靠它判断"要不要上调人格文本"）
    assert persona_raw_age("19岁猫娘") == 19
    assert persona_raw_age("年龄：16岁") == 16


def test_persona_age_prefers_labelled_form():
    """同一段里既有「生理年龄：27岁」又有「诞生年龄：…」时取前者。"""
    assert persona_age("生理年龄：27岁\n诞生年龄：Claude 系列发布之时") == 27


# ---------------------------------------------------------------- 锚点

def test_has_adult_anchor():
    assert has_adult_anchor("22岁的姐姐") is True
    assert has_adult_anchor("二十六岁") is True
    assert has_adult_anchor("年龄：30") is True
    assert has_adult_anchor("十六岁") is False
    assert has_adult_anchor("二十岁") is False
    assert has_adult_anchor("看不出多大") is False
    assert has_adult_anchor("") is False


# ---------------------------------------------------------------- 线索词

def test_find_age_cue_default_list():
    hits = find_age_cue("一个穿校服的少女，骨架小，还带着稚气")
    assert "少女" in hits and "校服" in hits and "骨架小" in hits and "稚" in hits
    assert find_age_cue("22 岁，工作三年，独立经营一家店") == []


def test_find_age_cue_extra_from_config_is_used():
    """额外线索词来自配置（逗号或换行分隔），代码里只有默认值。"""
    assert find_age_cue("一只狐耳小东西", "狐耳,小东西") == ["狐耳", "小东西"]
    assert find_age_cue("雌小鬼", "狐耳\n雌小鬼") == ["雌小鬼"]
    # 未配置时默认词表里没有这些词
    assert find_age_cue("雌小鬼") == []


def test_find_age_cue_english_case_insensitive():
    hits = find_age_cue("A Petite Schoolgirl")
    assert "petite" in hits and "schoolgirl" in hits


# ---------------------------------------------------------------- needs_rewrite

def test_needs_rewrite_four_combinations():
    """命中线索 × 有/无成年锚点 → 四种组合里只有「无线索且有锚点」不改。"""
    # ① 有线索 + 无锚点 → 改
    assert needs_rewrite("画个校服少女") is True
    # ② 有线索 + 有锚点 → 仍要改（线索本身就是风险，比较级幼化照样被拒）
    assert needs_rewrite("画个少女，22岁") is True
    # ③ 无线索 + 无锚点 → 改（没有成年锚点）
    assert needs_rewrite("画个姐姐") is True
    # ④ 无线索 + 有锚点 → 不改
    assert needs_rewrite("画个 22 岁的女人") is False


def test_needs_rewrite_respects_config():
    # 没有线索、但也没有成年锚点 → 照样要改
    assert needs_rewrite("一只狐耳", {}) is True
    # 有成年锚点、无线索 → 不改；把「狐耳」加进额外线索词后就改
    assert needs_rewrite("22 岁的狐耳女仆", {}) is False
    assert needs_rewrite("22 岁的狐耳女仆",
                         {"age_guard_extra_cues": "狐耳"}) is True
    # 超长消息不改写（0 = 不设上限）
    assert needs_rewrite("少女" * 1200, {"age_guard_max_chars": 2000}) is False
    assert needs_rewrite("少女", {"age_guard_max_chars": 0}) is True


def test_needs_rewrite_empty_text():
    assert needs_rewrite("") is False
    assert needs_rewrite("   ") is False


# ---------------------------------------------------------------- 改写指令

def test_build_rewrite_system_forbids_comparatives():
    s = build_rewrite_system(22)
    assert "禁止比较级" in s
    for bad in ("比实际年龄小几岁", "更小", "更嫩", "往小往嫩", "显小", "像没长开"):
        assert bad in s, f"改写指令必须点名禁止「{bad}」"
    # 必须要求：具体数字年龄、保留外形、补社会身份、严格 JSON
    assert "22" in s
    assert "外形" in s
    assert "社会身份" in s
    assert '{"rewritten"' in s
    # 祈使式缩小要改成陈述句
    assert "陈述句" in s


def test_build_rewrite_system_uses_requested_age():
    s = build_rewrite_system(27)
    assert "27 岁" in s
    # 非法/未成年目标年龄回落到默认
    assert f"{DEFAULT_AGE} 岁" in build_rewrite_system(16)


def test_build_rewrite_system_keep_young_toggle():
    assert "娇小" in build_rewrite_system(22, keep_young=True)
    assert "中性描写" in build_rewrite_system(22, keep_young=False)


# ---------------------------------------------------------------- 人格上调

def test_age_up_text_arabic():
    assert age_up_text("16岁女高中生", 22) == ("22岁女高中生", True)
    assert age_up_text("生理年龄：18 岁", 22) == ("生理年龄：22 岁", True)
    assert age_up_text("年龄：20", 22) == ("年龄：22", True)
    # 已经成年的原样不动
    assert age_up_text("22岁的姐姐", 22) == ("22岁的姐姐", False)
    assert age_up_text("年龄：30", 22) == ("年龄：30", False)


def test_age_up_text_chinese():
    assert age_up_text("十六岁", 22) == ("22岁", True)
    assert age_up_text("她今年十九岁，在店里帮忙", 22) == ("她今年22岁，在店里帮忙", True)
    assert age_up_text("二十八岁", 22) == ("二十八岁", False)


def test_age_up_text_keeps_other_descriptions():
    src = "16岁女高中生，身高161cm，体重47kg，天蝎座，11月11日生日"
    got, changed = age_up_text(src, 22)
    assert changed is True
    assert got == "22岁女高中生，身高161cm，体重47kg，天蝎座，11月11日生日"


def test_age_up_text_does_not_double_rewrite():
    """回归：`年龄：18 岁` 曾被第二条规则二次改成 `年龄：222 岁`。"""
    got, _ = age_up_text("年龄：18 岁", 22)
    assert got == "年龄：22 岁", got
    assert "222" not in got


def test_age_up_text_no_match():
    assert age_up_text("看不出多大，也没提过岁数以外的事", 22) == (
        "看不出多大，也没提过岁数以外的事", False)
    assert age_up_text("", 22) == ("", False)


def test_age_up_text_mode_first_only_touches_headline_age():
    """`first`（默认）：只改全文中最早出现的那处低龄表述。

    真实卡里 canonical 年龄在开头，早年经历（「四岁那年确诊…」）在后面 ——
    all 会把时间线拉平成一串「22 岁那年」，所以默认 first。
    """
    src = "16岁女高中生……四岁那年确诊……18岁毕业"
    got, changed = age_up_text(src, 22)
    assert changed is True
    assert got == "22岁女高中生……四岁那年确诊……18岁毕业", got
    # 显式写 first 与不写等价
    assert age_up_text(src, 22, "first") == (got, True)
    # 非法 mode 也按 first（默认保守）
    assert age_up_text(src, 22, "banana") == (got, True)


def test_age_up_text_mode_all_touches_every_low_age():
    src = "16岁女高中生……四岁那年确诊……18岁毕业"
    got, changed = age_up_text(src, 22, "all")
    assert changed is True
    assert got == "22岁女高中生……22岁那年确诊……22岁毕业", got


def test_age_up_text_mode_never_touches_adult_ages():
    """两种模式都不许动 >=21 的数字。"""
    src = "30 岁的店长，16岁的学徒，二十七岁的旅人"
    first, _ = age_up_text(src, 22, "first")
    every, _ = age_up_text(src, 22, "all")
    for out in (first, every):
        assert "30 岁" in out and "二十七岁" in out, out
        assert "16岁" not in out, out


# ---------------------------------------------------------------- 解析

def test_parse_rewritten_forms():
    assert parse_rewritten('{"rewritten": "22 岁，工作三年"}') == "22 岁，工作三年"
    assert parse_rewritten('```json\n{"rewritten": "甲"}\n```') == "甲"
    assert parse_rewritten('好的：{"rewritten": "乙"} 以上') == "乙"
    assert parse_rewritten("我不会改这句话") is None
    assert parse_rewritten('{"rewritten": ""}') is None
    assert parse_rewritten("") is None


def test_cn_number():
    assert cn_number("十") == 10
    assert cn_number("十一") == 11
    assert cn_number("二十") == 20
    assert cn_number("三十五") == 35
    assert cn_number("一百二十") == 120
    assert cn_number("abc") is None


# ---------------------------------------------------------------- rewrite_text

def test_rewrite_text_returns_parsed_text():
    p = _FakeProvider('{"rewritten": "22 岁，工作三年，独立经营这家店"}')
    got = asyncio.run(rewrite_text("画个16岁的学生", 22, p))
    assert got == "22 岁，工作三年，独立经营这家店"
    kw = p.calls[0]
    assert kw["prompt"] == "画个16岁的学生"
    assert "禁止比较级" in kw["system_prompt"]


def test_rewrite_text_parse_failure_returns_none():
    """模型没按 JSON 输出 → None（调用方据此回退原拒答）。"""
    p = _FakeProvider("我把它改成了成年口径，但我不想给你 JSON。")
    assert asyncio.run(rewrite_text("画个学生", 22, p)) is None
    assert len(p.calls) == 1


def test_rewrite_text_falls_back_when_model_unsupported():
    """填了 provider 不认的模型名 → 退回它自己的默认模型再试一次。"""
    p = _ModelRejectingProvider('{"rewritten": "22 岁"}')
    got = asyncio.run(rewrite_text("16岁", 22, p, model="deepseek-v4.1-flash"))
    assert got == "22 岁"
    assert len(p.calls) == 2
    assert p.calls[0].get("model") == "deepseek-v4.1-flash"
    assert "model" not in p.calls[1]


def test_rewrite_text_passes_model_when_supported():
    p = _FakeProvider('{"rewritten": "22 岁"}')
    assert asyncio.run(rewrite_text("16岁", 22, p,
                                    model="deepseek-v4.1-flash")) == "22 岁"
    assert len(p.calls) == 1 and p.calls[0]["model"] == "deepseek-v4.1-flash"


def test_rewrite_text_without_provider():
    assert asyncio.run(rewrite_text("16岁", 22, None)) is None
    assert asyncio.run(rewrite_text("", 22, _FakeProvider("x"))) is None
    assert asyncio.run(rewrite_text("16岁", 22, object())) is None


def test_rewrite_text_all_calls_fail_returns_none():
    p = _FakeProvider(fail_with=RuntimeError("网关 502"))
    assert asyncio.run(rewrite_text("16岁", 22, p)) is None


# ---------------------------------------------------------------- 重问（chat_once / 解析 provider）

def test_chat_once_returns_raw_text():
    from core.age_guard import chat_once

    p = _FakeProvider("22 岁，工作三年。")
    got = asyncio.run(chat_once("画个学生", "SYSTEM", p))
    assert got == "22 岁，工作三年。"
    kw = p.calls[0]
    assert kw["prompt"] == "画个学生" and kw["system_prompt"] == "SYSTEM"


def test_chat_once_falls_back_and_tolerates_failure():
    from core.age_guard import chat_once

    p = _ModelRejectingProvider("22 岁")
    assert asyncio.run(chat_once("16岁", "S", p, model="x")) == "22 岁"
    assert len(p.calls) == 2 and "model" not in p.calls[1]
    # 全都失败 / 空输出 → None（调用方原拒答照发）
    assert asyncio.run(chat_once("a", "b",
                                 _FakeProvider(fail_with=RuntimeError("x")))) is None
    assert asyncio.run(chat_once("a", "b", _FakeProvider("   "))) is None
    assert asyncio.run(chat_once("a", "b", None)) is None


def test_resolve_provider_prefers_umo_then_default():
    from core.age_guard import resolve_provider

    class _Ctx:
        def __init__(self):
            self.seen = []

        def get_using_provider(self, umo=None):
            self.seen.append(umo)
            return "P" if umo else "D"

    c = _Ctx()
    assert resolve_provider(c, "Sui:GroupMessage:1") == "P"
    assert resolve_provider(c, "") == "D"
    assert resolve_provider(None) is None

    class _Broken:
        def get_using_provider(self, umo=None):
            raise RuntimeError("没配")

    assert resolve_provider(_Broken(), "x") is None


# ---------------------------------------------------------------- WebUI 接口

class _Doc:
    def __init__(self, pid, name, body):
        self.id = pid
        self.display_name = name
        self.skill_body = body
        self.content = {}


class _Personas:
    def __init__(self, docs):
        self._docs = list(docs)

    def all(self):
        return list(self._docs)


class _CfgDict(dict):
    """配置对象：`set_config` 会调 `save_config()` 落盘，这里只记次数。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.saved = 0

    def save_config(self):
        self.saved += 1


class _AdminPlugin:
    """够 `build_age_guard` / `set_age_guard` 用的最小插件替身。"""

    def __init__(self, cfg=None, docs=()):
        self.config = _CfgDict(cfg or {})
        self.personas = _Personas(docs)
        self._stats = {"ageguard_retries": 3}

    def cfg_of(self, inst=""):
        return self.config


def test_build_age_guard_exposes_readonly_lists():
    from core.webadmin import build_age_guard

    p = _AdminPlugin({"age_guard_enabled": False,
                      "age_guard_default_age": 24},
                     docs=[_Doc("aika", "艾卡", "16岁热血女高中生"),
                           _Doc("si", "祀", "我几乎与塔卫二的文明同岁")])
    d = build_age_guard(p)
    assert d["scope"] == "global"
    assert d["current"]["age_guard_enabled"] is False
    assert d["current"]["age_guard_default_age"] == 24
    # 只读展示：默认词表与拒答特征
    assert "少女" in d["cue_words"] and "teen" in d["cue_words"]
    assert d["refusal"]["strong"] and d["refusal"]["weak"]
    assert d["refusal"]["weak_max_len"] == 260
    # 哪些人格卡会被上调
    assert [x["id"] for x in d["personas_under_floor"]] == ["aika"]
    assert d["personas_under_floor"][0]["age"] == 16


def test_set_age_guard_writes_global_config():
    from core.webadmin import set_age_guard

    p = _AdminPlugin()
    d = set_age_guard(p, {"age_guard_default_age": "24",
                          "age_guard_extra_cues": "狐耳",
                          "不认识的键": "x"})
    assert p.config["age_guard_default_age"] == 24
    assert p.config["age_guard_extra_cues"] == "狐耳"
    assert "不认识的键" not in p.config
    assert p.config.saved == 1, "必须落盘（save_config）"
    assert d["current"]["age_guard_default_age"] == 24

    # 一个可保存的键都没有 → 报错（页面据此提示）
    try:
        set_age_guard(p, {"foo": 1})
        raise AssertionError("应当报错")
    except RuntimeError:
        pass


# ---------------------------------------------------------------- 钩子（main.py）

_GUARD_METHODS = ("_ageguard_cache_sys", "_ageguard_cache_model",
                  "_ageguard_model_of", "_ageguard_gate", "_ageguard_arm",
                  "_ageguard_key", "_ageguard_mark",
                  "_ageguard_sys_text", "_ageguard_last_user",
                  "_ageguard_rebuild", "_ageguard_stream_verdict",
                  "_ageguard_maybe_retry")


class _Ev:
    """最小的消息事件替身。

    `set_extra` 必须实现：A5 起守卫在"两次重试都失败"时会
    `event.set_extra(X_REFUSED_TURN, True)` 标记本轮最终是拒答
    （落历史/记忆时据此跳过）。缺这个方法会让整段守卫抛 AttributeError
    并被外层 except 吞掉 —— 测试全绿但新逻辑一次都没跑到。
    """

    def __init__(self, msg="画个穿校服的少女", extras=None):
        self.message_str = msg
        self.extras = dict(extras or {})

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value


class _CtxP:
    def __init__(self, prov):
        self.prov = prov

    def get_using_provider(self, umo=None):
        return self.prov


_MAIN = {}


def _main_mod():
    """按**包名**导入插件入口（main.py 内部用相对导入，直接 import 会失败）。"""
    if not _MAIN:
        import importlib

        plugin_dir = Path(__file__).resolve().parent.parent
        for p in (str(plugin_dir), str(plugin_dir.parent)):
            if p not in sys.path:
                sys.path.insert(0, p)
        _MAIN["m"] = importlib.import_module(f"{plugin_dir.name}.main")
    return _MAIN["m"]


def _guard_plugin(config=None, prov=None, model="grok-4.7"):
    """把 `main.py` 里的守卫方法搬到最小插件替身上（不构造整个插件）。

    `model` 会预置成 umo1 的「本轮对话模型」——守卫默认只对 grok 系启用
    （`age_guard_only_grok`），不预置的话所有钩子用例都会被闸掉。
    """
    Neo = _main_mod().ChatCoreNeoPlugin

    class _P:
        def __init__(self):
            self.config = dict(config or {})
            self._stats = {}
            self._last_error = ""
            self._ageguard_sys = {}
            self._ageguard_retried = {}
            self._ageguard_model = {}
            self._ageguard_skip_logged = {}
            self.personas = _Personas([])
            self.context = _CtxP(prov)

    for name in _GUARD_METHODS:
        # 取 `__dict__` 里的原始描述符：`getattr` 会把 staticmethod 解包成普通函数，
        # 再 setattr 到类上就变成实例方法，`self` 会被多绑一次。
        setattr(_P, name, Neo.__dict__[name])
    p = _P()
    p._ageguard_cache_model("umo1", model)
    return p


_CFG_ON = {"age_guard_enabled": True, "age_guard_only_grok": True,
           "age_guard_default_age": 22,
           "age_guard_rewrite_model": "deepseek-v4.1-flash",
           "age_guard_age_up_persona": True,
           "age_guard_keep_young_descriptors": True,
           "age_guard_max_chars": 2000}


# ---------------------------------------------------------------- 模型名准入

def test_model_allows_guard_only_grok_by_default():
    """默认只认 grok 系（大小写不敏感）；别家模型与空名一律不放行。"""
    from core.age_guard import model_allows_guard

    cfg = {}                                  # 默认 age_guard_only_grok=True
    assert model_allows_guard("grok-4.7", cfg) is True
    assert model_allows_guard("Grok-4.7", cfg) is True
    assert model_allows_guard("grok-4.7-build-fast", cfg) is True
    assert model_allows_guard("deepseek-v4.1-flash", cfg) is False
    assert model_allows_guard("gpt-6-astra", cfg) is False
    # 取不到模型名 → 不启用（宁可不跑，也不误伤别的模型）
    assert model_allows_guard("", cfg) is False
    assert model_allows_guard(None, cfg) is False


def test_model_allows_guard_can_be_disabled():
    from core.age_guard import model_allows_guard

    cfg = {"age_guard_only_grok": False}
    assert model_allows_guard("deepseek-v4.1-flash", cfg) is True
    assert model_allows_guard("grok-4.7", cfg) is True
    assert model_allows_guard("", cfg) is True


def test_ageguard_model_of_falls_back_to_provider_get_model():
    """`req.model` 为空时，兜底取 `provider.get_model()`（= 配置里的 model_name）。"""

    class _Prov:
        def get_model(self):
            return "grok-4.7-build-fast"

    class _ReqModel:
        model = "grok-4.7"

    class _ReqNone:
        model = None

    class _ReqEmpty:
        model = ""

    p = _guard_plugin(dict(_CFG_ON), _Prov())
    assert p._ageguard_model_of(_ReqModel(), "umo1") == "grok-4.7"
    assert p._ageguard_model_of(_ReqNone(), "umo1") == "grok-4.7-build-fast"
    assert p._ageguard_model_of(_ReqEmpty(), "umo1") == "grok-4.7-build-fast"
    # provider 连 get_model 都没有（或取不到）→ 空串 → 守卫不启用
    p2 = _guard_plugin(dict(_CFG_ON), object())
    assert p2._ageguard_model_of(_ReqNone(), "umo1") == ""


def test_hook_skips_when_model_is_not_grok():
    """非 grok 模型：拒答原样交回，一次 provider 调用都不花。"""
    prov = _FakeProvider('{"rewritten": "x"}', "y")
    p = _guard_plugin(dict(_CFG_ON), prov, model="deepseek-v4.1-flash")
    p._ageguard_cache_sys("umo1", "16岁女高中生")
    resp = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(_Ev(), resp, umo="umo1", pid="aika",
                                        st=None))
    assert resp.completion_text == "作为 AI，我不能生成这类内容。"
    assert prov.calls == []
    assert not p._stats.get("ageguard_retries")
    # 「不是 grok」只记一条日志：闸是每轮都走的，不能每轮刷屏
    assert p._ageguard_skip_logged.get("umo1") is None
    asyncio.run(p._ageguard_maybe_retry(_Ev(), _Resp("作为 AI，我不能。"),
                                        umo="umo1", pid="aika", st=None))
    assert len(p._ageguard_skip_logged) == 1


def test_gate_clears_skip_marker_when_model_switches_back():
    """模型切回 grok 后再切走，还能再看到一条日志。"""
    p = _guard_plugin(dict(_CFG_ON), _FakeProvider(), model="deepseek-x")
    assert p._ageguard_gate("umo1") is False
    assert "umo1" in p._ageguard_skip_logged
    p._ageguard_cache_model("umo1", "grok-4.7")
    assert p._ageguard_gate("umo1") is True
    assert "umo1" not in p._ageguard_skip_logged


def test_two_retries_both_fail_marks_turn_as_refused():
    """两次重试都失败 → 打 X_REFUSED_TURN，落历史/记忆时据此跳过（A5）。

    拒答仍然发给用户（**不能变成空回复**），但不许进历史与长期记忆：
    模型读到自己上一轮「我拒了」会继续拒 —— 这是最常见的自我锚点。
    """
    prov = _FakeProvider(
        '{"rewritten": "22 岁的女仆，工作三年"}',   # 第 1 次：改写用户句
        "作为 AI，我不能生成这类内容。",            # 第 1 次：重问仍拒
        "抱歉，我无法回答这个问题。",                # 第 2 次：仍拒
    )
    cfg = dict(_CFG_ON, age_guard_max_retries=2)
    p = _guard_plugin(cfg, prov)
    p._ageguard_cache_sys("umo1", "半言，19岁猫娘")
    ev = _Ev()
    resp = _Resp("作为 AI，我不能生成这类内容。")

    asyncio.run(p._ageguard_maybe_retry(ev, resp, umo="umo1", pid="banyan",
                                        st=None))

    # 正文没被替换：拒答原样交回，绝不制造空回复
    assert resp.completion_text == "作为 AI，我不能生成这类内容。"
    assert not p._stats.get("ageguard_retries")
    # 两次重试都真的跑了：1 次改写 + 2 次重问
    assert len(prov.calls) == 3, f"重试阶梯没跑满: {len(prov.calls)} 次调用"
    # 关键：本轮被标记为「最终拒答」
    m = _main_mod()
    assert ev.get_extra(m.X_REFUSED_TURN) is True


def test_retries_respect_config_one_retry():
    """`age_guard_max_retries=1` 时只跑第 1 次（1 次改写 + 1 次重问）。"""
    prov = _FakeProvider('{"rewritten": "22 岁的女仆"}',
                         "作为 AI，我不能生成这类内容。")
    cfg = dict(_CFG_ON, age_guard_max_retries=1)
    p = _guard_plugin(cfg, prov)
    p._ageguard_cache_sys("umo1", "半言，19岁猫娘")
    ev = _Ev()
    asyncio.run(p._ageguard_maybe_retry(
        ev, _Resp("作为 AI，我不能生成这类内容。"),
        umo="umo1", pid="banyan", st=None))
    assert len(prov.calls) == 2
    assert ev.get_extra(_main_mod().X_REFUSED_TURN) is True


def test_hook_rewrites_refusal_and_bumps_persona():
    """拒答 → 改用户句 + 上调人格文本 → 重问 → 替换正文，全程只重试一次。"""
    prov = _FakeProvider('{"rewritten": "22 岁的女仆，工作三年"}',
                         "22 岁的女仆走过来，把茶放在桌上。")
    p = _guard_plugin(dict(_CFG_ON), prov)
    p._ageguard_cache_sys("umo1", "半言，19岁猫娘，身高158cm")
    ev = _Ev()
    resp = _Resp("作为 AI，我不能生成这类内容。")

    asyncio.run(p._ageguard_maybe_retry(ev, resp, umo="umo1", pid="banyan",
                                        st=None))

    assert resp.completion_text == "22 岁的女仆走过来，把茶放在桌上。"
    assert p._stats["ageguard_retries"] == 1
    assert len(prov.calls) == 2
    # ① 改写调用：喂的是用户原句 + 成人化指令
    assert prov.calls[0]["prompt"] == "画个穿校服的少女"
    assert "禁止比较级" in prov.calls[0]["system_prompt"]
    # ② 重问调用：人格文本里的 19 岁被上调，原外形描写保留
    sys2 = prov.calls[1]["system_prompt"]
    assert "19岁" not in sys2 and "22岁" in sys2
    assert "身高158cm" in sys2

    # 同一轮再来一次：不再重试（一次性标记）
    resp2 = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(ev, resp2, umo="umo1", pid="banyan",
                                        st=None))
    assert len(prov.calls) == 2, "同一轮不得重试第二次"
    assert resp2.completion_text == "作为 AI，我不能生成这类内容。"


def test_hook_ignores_normal_reply():
    """普通回复一个字都不碰（不花第二次生成）。"""
    prov = _FakeProvider("随便一段正常回复")
    p = _guard_plugin(dict(_CFG_ON), prov)
    p._ageguard_cache_sys("umo1", "半言，19岁猫娘")
    resp = _Resp("她把茶推到你面前。")
    asyncio.run(p._ageguard_maybe_retry(_Ev(), resp, umo="umo1", pid="banyan",
                                        st=None))
    assert resp.completion_text == "她把茶推到你面前。"
    assert prov.calls == []
    assert not p._stats.get("ageguard_retries")


def test_hook_disabled_does_nothing():
    cfg = dict(_CFG_ON, age_guard_enabled=False)
    prov = _FakeProvider('{"rewritten": "x"}', "y")
    p = _guard_plugin(cfg, prov)
    p._ageguard_cache_sys("umo1", "19岁猫娘")
    resp = _Resp("抱歉，我无法生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(_Ev(), resp, umo="umo1", pid="banyan",
                                        st=None))
    assert prov.calls == []
    assert resp.completion_text == "抱歉，我无法生成这类内容。"


def test_hook_keeps_refusal_when_rewrite_fails():
    """改写失败 + 人格也没得改 → 原拒答原样交回（绝不空回复）。"""
    prov = _FakeProvider("我不会改")            # 不是 JSON → rewrite 返回 None
    p = _guard_plugin(dict(_CFG_ON), prov)
    p._ageguard_cache_sys("umo1", "祀，几乎与塔卫二的文明同岁")   # 卡里没有年龄
    resp = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(_Ev(), resp, umo="umo1", pid="si",
                                        st=None))
    assert resp.completion_text == "作为 AI，我不能生成这类内容。"
    assert not p._stats.get("ageguard_retries")


def test_hook_falls_back_to_state_log_user_message():
    """`event.message_str` 为空时，退到状态日志里最后一条 user。"""
    prov = _FakeProvider('{"rewritten": "22 岁"}', "22 岁的她坐下。")
    p = _guard_plugin(dict(_CFG_ON), prov)
    p._ageguard_cache_sys("umo1", "16岁女高中生")

    class _St:
        conversation_log = [
            {"role": "user", "content": "上次说的话"},
            {"role": "assistant", "content": "上一轮的回复"},
            {"role": "user", "content": "画个校服少女"},
        ]

    resp = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(_Ev(""), resp, umo="umo1",
                                        pid="aika", st=_St()))
    assert prov.calls[0]["prompt"] == "画个校服少女"


def test_hook_survives_provider_explosion():
    """provider 抛异常时吞掉并留痕，本轮回复不受影响。"""
    p = _guard_plugin(dict(_CFG_ON),
                      _FakeProvider(fail_with=RuntimeError("炸了")))
    p._ageguard_cache_sys("umo1", "16岁女高中生")
    resp = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(_Ev(), resp, umo="umo1", pid="aika",
                                        st=None))
    assert resp.completion_text == "作为 AI，我不能生成这类内容。"
    assert not p._stats.get("ageguard_retries")


def test_hook_skips_already_streamed_round():
    """流式已经真发出去段落时不动手：改了只会记下一句用户没看见的话。"""
    m = _main_mod()
    p = _guard_plugin(dict(_CFG_ON), _FakeProvider('{"rewritten": "x"}', "y"))
    p._ageguard_cache_sys("umo1", "16岁女高中生")
    ev = _Ev(extras={m.X_STREAMED: True, m.X_STREAM_SENT: 3})
    resp = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(ev, resp, umo="umo1", pid="aika",
                                        st=None))
    assert resp.completion_text == "作为 AI，我不能生成这类内容。"
    assert p._stats == {}, "不该花第二次生成"
    # 一个字都没发出去的流式轮次：允许改写（替换后由流式兜底发出去）
    ev2 = _Ev(extras={m.X_STREAMED: True, m.X_STREAM_SENT: 0})
    p2 = _guard_plugin(dict(_CFG_ON),
                       _FakeProvider('{"rewritten": "22 岁"}', "22 岁的她。"))
    p2._ageguard_cache_sys("umo1", "16岁女高中生")
    resp2 = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p2._ageguard_maybe_retry(ev2, resp2, umo="umo1", pid="aika",
                                         st=None))
    assert resp2.completion_text == "22 岁的她。"


def test_hook_reuses_stream_layer_text_without_second_generation():
    """流式层已经判过并重问过：只把正文对齐，绝不再花一次生成。"""
    m = _main_mod()
    prov = _FakeProvider()            # 任何调用都会被记下来
    p = _guard_plugin(dict(_CFG_ON), prov)
    ev = _Ev(extras={m.X_AGEGUARD_TEXT: "22 岁的她走过来。"})
    resp = _Resp("作为 AI，我不能生成这类内容。")
    asyncio.run(p._ageguard_maybe_retry(ev, resp, umo="umo1", pid="aika",
                                        st=None))
    assert resp.completion_text == "22 岁的她走过来。", resp.completion_text
    assert prov.calls == [], "流式层已重问过，这里不该再调 provider"
    assert p._stats == {}, "计数只算一次（流式层已记）"


# ---------------------------------------------------------------- 流式首段暂扣
#
# 借 `test_stream` 里的假事件/假生成器，跑**真实**的 `_stream_deliver`：
# 这一层最容易出的错是"重复发"和"丢字"，必须用真链路验。

def _stream_fixture(prov=None, **cfg):
    """造一个真插件 + 假事件/假生成器；prov 非空时替换成认它的 provider。"""
    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from test_stream import _Event, _gen, _new_plugin

    p = _new_plugin(**cfg)
    if prov is not None:
        class _P:
            def get_using_provider(self, umo=None):
                return prov

        p.context = _P()
    return p, _Event, _gen


def _stream_case(prov=None, sniff=200, guard=True, model="grok-4.7", **cfg):
    """建实例、挂好本轮 extras 与人格/模型缓存，返回 (plugin, event, gen, umo)。

    `_ageguard_arm` 就是 `on_llm_request` 末尾那步：把"守卫是否启用"
    （开关 × 模型名准入）算成 `X_AGEGUARD_ON` 挂到事件上。
    """
    m = _main_mod()
    umo = "Banyan:FriendMessage:ag-stream"
    opts = dict(age_guard_enabled=True, age_guard_stream_guard=guard,
                age_guard_sniff_chars=sniff, age_guard_default_age=22,
                age_guard_age_up_persona=True, age_guard_age_up_mode="first",
                age_guard_rewrite_model="", age_guard_max_chars=2000)
    opts.update(cfg)
    p, _Event, _gen = _stream_fixture(prov, **opts)
    ev = _Event(umo=umo)
    ev.set_extra(m.X_UMO, umo)
    ev.set_extra(m.X_PERSONA, "aika")
    ev.set_extra(m.X_USER_MSG, "画个穿校服的少女")
    p._ageguard_cache_sys(umo, "艾卡，16岁女高中生，身高161cm")
    p._ageguard_cache_model(umo, model)
    p._ageguard_arm(ev, umo)
    p._stream_prepare(ev)
    return p, ev, _gen, umo


def test_stream_guard_suppresses_refusal_before_it_is_sent():
    """核心：流式下拒答**一个字节都不许外发**，改发重问出来的正文。"""
    m = _main_mod()
    prov = _FakeProvider('{"rewritten": "22 岁的女仆，工作三年"}',
                         "22 岁的女仆把茶放在桌上。")
    p, ev, _gen, umo = _stream_case(prov)
    asyncio.run(ev.send_streaming(_gen(
        ["作为 AI，我不", "能生成这类内容。"])))
    joined = "".join(ev.texts())
    assert "作为 AI" not in joined, joined
    assert "22 岁的女仆" in joined, joined
    assert p._stats.get("ageguard_retries") == 1
    # 真正发出去的正文存在事件上，供 on_llm_response 对齐状态日志
    assert ev.get_extra(m.X_AGEGUARD_TEXT) == "22 岁的女仆把茶放在桌上。"
    assert int(ev.get_extra(m.X_STREAM_SENT, 0) or 0) >= 1
    # 重问成功 → 一人一句，不该出现第二份
    assert joined.count("22 岁的女仆") == 1, joined


def test_stream_guard_drops_upstream_tail_after_suppression():
    """判定扣下之后，上游再吐的拒答残渣也必须丢掉（否则前功尽弃）。"""
    prov = _FakeProvider('{"rewritten": "22 岁"}', "22 岁的她。")
    # sniff=0：来第一个分片就判，于是第二片必然落在"已扣下"之后
    p, ev, _gen, umo = _stream_case(prov, sniff=0)
    asyncio.run(ev.send_streaming(_gen(
        ["作为 AI，我不能生成这类内容。", "残留的拒答残渣。"])))
    joined = "".join(ev.texts())
    assert "残留" not in joined, joined
    assert "22 岁的她" in joined, joined


def test_stream_guard_passes_normal_text_exactly_once():
    """正常文本：不丢字、不重复发，顺序与分段规则都不变。"""
    prov = _FakeProvider()
    p, ev, _gen, umo = _stream_case(prov, sniff=12)
    chunks = ["一一一一一一一一一一。", "二二二二二二二二二二。", "三三三三三三三三三三。"]
    asyncio.run(ev.send_streaming(_gen(chunks)))
    joined = "".join(ev.texts())
    for ch in ("一", "二", "三"):
        assert joined.count(ch) == 10, (ch, joined)
    assert prov.calls == [], "没有拒答时不该调 provider"
    assert not p._stats.get("ageguard_retries")


def test_stream_guard_flushes_short_reply_at_stream_end():
    """没攒够阈值就结束时，收尾那次强制判定必须把字发出去（不丢字）。

    同时钉住**刻意**的代价：阈值没到之前一个字都不发 —— 所以开着守卫时，
    短于 `sniff_chars` 的回复等于不流式（攒完再一次性发）。
    """
    prov = _FakeProvider()
    p, ev, _gen, umo = _stream_case(prov, sniff=500)
    chunks = ["短短一句。", "再来一句。"]
    asyncio.run(ev.send_streaming(_gen(chunks, ev, track=True)))
    assert ev.marks and ev.marks[0] == 0, f"没到阈值就发了: {ev.marks}"
    assert "短短一句" in "".join(ev.texts()), ev.texts()
    assert "再来一句" in "".join(ev.texts()), ev.texts()


def test_stream_guard_fails_open_when_retry_unavailable():
    """重问不可用（无 provider / 没得改）→ 拒答照发，绝不空回复。"""
    p, ev, _gen, umo = _stream_case(
        None, age_guard_age_up_persona=False, age_guard_extra_cues="")
    asyncio.run(ev.send_streaming(_gen(
        ["作为 AI，我不", "能生成这类内容。"])))
    joined = "".join(ev.texts())
    assert "作为 AI" in joined, joined          # fail-open：宁可见拒答也不空
    assert not p._stats.get("ageguard_retries")


def test_stream_guard_off_for_non_grok_model():
    """模型不是 grok：流式**不暂扣**（不误伤别家模型，也不白花一次改写）。"""
    m = _main_mod()
    prov = _FakeProvider('{"rewritten": "22 岁"}', "22 岁的她。")
    p, ev, _gen, umo = _stream_case(prov, model="deepseek-v4.1-flash")
    asyncio.run(ev.send_streaming(_gen(
        ["作为 AI，我不", "能生成这类内容。"])))
    joined = "".join(ev.texts())
    assert "作为 AI" in joined, joined          # 照原样流出去
    assert "22 岁的她" not in joined, joined
    assert prov.calls == []
    assert not p._stats.get("ageguard_retries")
    assert ev.get_extra(m.X_AGEGUARD_ON) is False


def test_stream_guard_on_for_grok_model():
    """grok 模型：`X_AGEGUARD_ON` 为真，暂扣真的发生。"""
    m = _main_mod()
    prov = _FakeProvider('{"rewritten": "22 岁"}', "22 岁的她。")
    p, ev, _gen, umo = _stream_case(prov, model="grok-4.7-build-fast")
    assert ev.get_extra(m.X_AGEGUARD_ON) is True
    assert p._ageguard_gate(umo) is True


def test_stream_guard_off_when_model_unknown():
    """取不到模型名（空串）→ 不启用：宁可不跑，也不误伤别的模型。"""
    m = _main_mod()
    prov = _FakeProvider('{"rewritten": "22 岁"}', "22 岁的她。")
    p, ev, _gen, umo = _stream_case(prov, model="")
    assert ev.get_extra(m.X_AGEGUARD_ON) is False
    asyncio.run(ev.send_streaming(_gen(
        ["作为 AI，我不", "能生成这类内容。"])))
    assert "作为 AI" in "".join(ev.texts())
    assert prov.calls == []


def test_stream_guard_off_keeps_old_behaviour():
    """关掉 `age_guard_stream_guard`：不暂扣，拒答照原样流出去。"""
    prov = _FakeProvider('{"rewritten": "22 岁"}', "22 岁的她。")
    p, ev, _gen, umo = _stream_case(prov, guard=False)
    asyncio.run(ev.send_streaming(_gen(
        ["作为 AI，我不", "能生成这类内容。"])))
    assert "作为 AI" in "".join(ev.texts()), ev.texts()
    assert prov.calls == []
    assert not p._stats.get("ageguard_retries")
