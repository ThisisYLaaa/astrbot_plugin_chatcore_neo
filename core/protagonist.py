# -*- coding: utf-8 -*-
"""Tier 1 主角（对话对象）外观与形态档案 + 记忆组共享状态管理。

职责
----
1. 定义各世界观的 Tier 1 主角设定（默认态 + 可切换变体/服饰/面具/备注）；
   * arke（终末地 · 管理员）：男/女可选，面具默认不戴着（on/off 可切），支持帝江号静滞核心「协议奇点」切换外观；
   * zzz（绝区零 · 法厄同）：哲/铃可选，三套官方服饰（默认罗斯凯利法，可切澄辉坪/录像店）；
   * sr（星穹铁道 · 开拓者）：穹/星可选；
   * gi（原神 · 旅行者）：空/荧可选；
   * strinova（卡拉彼丘 · 引航者）：仅设男引航者（不可切性别）；
   * diy（无世界观）：仅支持手工备注。
2. 状态按「记忆组 scope × 世界观 world」持久化到 `state/_t1_profiles.json`，
   同记忆组内所有会话（含跨实例/群聊/私聊）共享同一份状态。
3. 切换时写入多轮防惯性过渡计数（`state/_t1_transitions.json`），供动态段通知与
   发送侧历史分界锚点消费，彻底避免切换后被前文历史拉回旧形态。
4. 动态渲染时只注入当前唯一生效的那一版外观，不带冲突的“默认男主”措辞，
   且严格隔离 Tier 2（仅 `tier in ("1", "intimate")` 才返回正文）。

本模块不依赖任何 astrbot 运行时，可独立单测。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

DEFAULT_T1_TRANSITION_TURNS = 4


@dataclass(frozen=True)
class VariantSpec:
    key: str
    name: str
    label: str
    aliases: tuple[str, ...]
    appearance: str
    sibling_note: str = ""


@dataclass(frozen=True)
class OutfitSpec:
    key: str
    title: str
    aliases: tuple[str, ...]
    male_desc: str
    female_desc: str = ""


@dataclass(frozen=True)
class MaskSpec:
    default: bool
    on_label: str
    off_label: str
    on_desc: str
    off_desc: str


@dataclass(frozen=True)
class WorldProtagonistSpec:
    code: str
    world_name: str
    role_name: str
    aliases: tuple[str, ...]
    default_variant: str
    gender_switchable: bool
    variants: dict[str, VariantSpec] = field(default_factory=dict)
    default_outfit: str = ""
    outfits: dict[str, OutfitSpec] = field(default_factory=dict)
    outfit_order: tuple[str, ...] = ()
    mask: MaskSpec | None = None
    world_note: str = ""


WORLD_SPECS: dict[str, WorldProtagonistSpec] = {
    "ak": WorldProtagonistSpec(
        code="ak",
        world_name="明日方舟",
        role_name="博士",
        aliases=("ak", "arknights", "terra", "明日方舟", "明日方舟本传", "泰拉"),
        default_variant="doctor",
        gender_switchable=False,
        variants={
            "doctor": VariantSpec(
                key="doctor",
                name="博士",
                label="博士（罗德岛战术指挥官 · 默认）",
                aliases=("博士", "doctor", "doc", "默认"),
                appearance=(
                    "身形、性别与具体眉眼刻意留白，常着罗德岛标志性的深蓝黑色高领连帽战术风衣与轻便手套；"
                    "自切尔诺伯格苏醒后主持罗德岛战术指挥，气质深沉莫测却让干员极为信赖。"
                ),
            ),
        },
        mask=MaskSpec(
            default=False,
            on_label="佩戴兜帽面罩",
            off_label="未戴面罩（露出面容）",
            on_desc=(
                "当前【拉起兜帽并戴着防尘护目面罩】，遮住大部分面容，仅留深沉莫测的轮廓"
                "（外勤作战、外出巡视或刻意隐匿身份时保持该装束）。"
            ),
            off_desc=(
                "当前【未戴面罩、帽兜放下】，在罗德岛办公室或私下相处时露出了面容，"
                "具体眉眼发色与性别按日常互动自然呈现，勿凭空编造固定容貌。"
            ),
        ),
        world_note="罗德岛自切尔诺伯格石棺唤醒的战术指挥官（真实容貌与性别官方留白，可用备注补充自定义形象）。",
    ),
    "arke": WorldProtagonistSpec(
        code="arke",
        world_name="明日方舟：终末地",
        role_name="管理员",
        aliases=("arke", "endfield", "终末地", "明日方舟终末地"),
        default_variant="male",
        gender_switchable=True,
        variants={
            "male": VariantSpec(
                key="male",
                name="男管理员",
                label="男管理员",
                aliases=("男", "male", "m", "男主", "男管理员"),
                appearance=(
                    "男性青年轮廓，利落黑短发，身形修长挺拔，气质沉稳冷峻；"
                    "常着终末地工业深黑/炭灰多层次高领战术长外套（带可拉起的战术兜帽）。"
                ),
            ),
            "female": VariantSpec(
                key="female",
                name="女管理员",
                label="女管理员",
                aliases=("女", "female", "f", "女主", "女管理员"),
                appearance=(
                    "女性身形轮廓，飒爽黑发，身姿矫健干练，清冷中带着锐气；"
                    "常着终末地工业深黑/炭灰多层次高领战术长外套（带可拉起的战术兜帽）。"
                ),
            ),
        },
        mask=MaskSpec(
            default=False,
            on_label="佩戴面具",
            off_label="未戴面具（露出面容）",
            on_desc=(
                "当前【佩戴着】终末地标志性暗色科技感半面具（遮住眼部与上半张脸、露出下半张脸；"
                "剧情设定中用于在苏醒初期抑制并稳定自身力量/源石技艺，在安全区或亲密互动时可随时摘下）。"
            ),
            off_desc=(
                "当前【未戴面具】，露出完整面容与真实神情方便日常互动"
                "（那副科技感半面具随身携带/放在手边，外出进入高危区域或需要时可随时戴上）。"
            ),
        ),
        world_note="支持在帝江号「静滞核心」内的「协议奇点」免费切换男/女管理员外观（有 24 小时冷却时间）。",
    ),
    "zzz": WorldProtagonistSpec(
        code="zzz",
        world_name="绝区零",
        role_name="法厄同",
        aliases=("zzz", "绝区零"),
        default_variant="male",
        gender_switchable=True,
        variants={
            "male": VariantSpec(
                key="male",
                name="哲",
                label="哲（男 · 哥哥）",
                aliases=("哲", "wise", "男", "male", "m", "男主", "哥哥"),
                appearance=(
                    "「哲」，男性，灰蓝/银灰微冷调短发，深冷色调眼眸（接入 HDD 系统时瞳孔带数据光效），"
                    "身形清瘦修长，气质沉稳理性；表面为六分街录像带店「Random Play」店主。"
                ),
                sibling_note="妹妹「铃」同在录像店搭档。",
            ),
            "female": VariantSpec(
                key="female",
                name="铃",
                label="铃（女 · 妹妹）",
                aliases=("铃", "belle", "女", "female", "f", "女主", "妹妹"),
                appearance=(
                    "「铃」，女性，明快钴蓝/靛蓝齐耳短发，头戴标志性撞色几何发卡，青蓝灵动眼眸"
                    "（接入 HDD 系统时瞳孔带数据光效），气质活泼鬼马；表面为六分街录像带店「Random Play」店主。"
                ),
                sibling_note="哥哥「哲」同在录像店搭档。",
            ),
        },
        default_outfit="roscaelifer",
        outfit_order=("roscaelifer", "chenghuiping", "random_play"),
        outfits={
            "roscaelifer": OutfitSpec(
                key="roscaelifer",
                title="罗斯凯利法服饰",
                aliases=("罗斯凯利法", "roscaelifer", "roskelifer", "3.0",
                         "天空之城", "苍穹执誓", "极星澄明", "最新"),
                male_desc="当前穿着罗斯凯利法奥蕾莉亚学院主题服饰「苍穹执誓」（宽松衬衣叠穿菱格针织马甲、做旧牛仔裤配裤脚夹扣，利落学院风）。",
                female_desc="当前穿着罗斯凯利法奥蕾莉亚学院主题服饰「极星澄明」（黑黄配色针织背心与短裙长筒袜，配学生帽与复古便携式 CD 机，元气学院风）。",
            ),
            "chenghuiping": OutfitSpec(
                key="chenghuiping",
                title="澄辉坪服饰（云岿山弟子服）",
                aliases=("澄辉坪", "chenghuiping", "云岿山", "2.0",
                         "鹤唳青霄", "曦色玲珑", "弟子服", "道服"),
                male_desc="当前穿着澄辉坪云岿山门下弟子服「鹤唳青霄」（灰调/青灰色国风长衫，配仙鹤徽章与卫非地特色串珠，清逸沉稳）。",
                female_desc="当前穿着澄辉坪云岿山门下弟子服「曦色玲珑」（枫黄色改良旗袍裙装，配盘扣与耳坠，明丽灵动）。",
            ),
            "random_play": OutfitSpec(
                key="random_play",
                title="录像店日常服",
                aliases=("录像店", "random_play", "randomplay", "六分街",
                         "1.0", "常服", "日常"),
                male_desc="当前穿着六分街录像店日常服（深灰/藏青机能外套叠穿橙色内搭与宽松工装裤）。",
                female_desc="当前穿着六分街录像店日常服（橙黑潮流短款外套叠穿条纹内搭、短裙与街头耳机配饰）。",
            ),
        },
        world_note=(
            "以绳匠「法厄同」身份依托 HDD、人工智能助手 Fairy 与专用邦布「伊埃斯（Eous）」协同导航；"
            "随着 2.0 剧情推进与以太适应性提升，亦能亲身进入空洞行动。"
        ),
    ),
    "sr": WorldProtagonistSpec(
        code="sr",
        world_name="崩坏：星穹铁道",
        role_name="开拓者",
        aliases=("sr", "hsr", "星铁", "崩铁", "星穹铁道", "崩坏星穹铁道"),
        default_variant="male",
        gender_switchable=True,
        variants={
            "male": VariantSpec(
                key="male",
                name="穹",
                label="穹（男开拓者）",
                aliases=("穹", "caelus", "男", "male", "m", "男主"),
                appearance=(
                    "「穹」，男性，蓬松微乱的灰白中短发与金色双眸，身形高挑修长，带点慵懒冷幽默；"
                    "白色内搭衬衫外罩带金黄点缀的黑色长袖外套（别着星穹列车车票）与深色长裤。"
                ),
            ),
            "female": VariantSpec(
                key="female",
                name="星",
                label="星（女开拓者）",
                aliases=("星", "stelle", "女", "female", "f", "女主"),
                appearance=(
                    "「星」，女性，微卷齐肩的灰白短发与金色双眸，高挑飒爽又带反差整活感；"
                    "白色内搭衬衫外罩带金黄点缀的黑色外套（别着星穹列车车票）、深色开衩短裙，左腿佩浅蓝腿环，脚穿深色短靴。"
                ),
            ),
        },
        world_note="作为星穹列车无名客同行，体内封印着星核（外观与常人无异，体表看不出也摸不到硬物）。",
    ),
    "gi": WorldProtagonistSpec(
        code="gi",
        world_name="原神",
        role_name="旅行者",
        aliases=("gi", "genshin", "原神"),
        default_variant="male",
        gender_switchable=True,
        variants={
            "male": VariantSpec(
                key="male",
                name="空",
                label="空（男 · 哥哥）",
                aliases=("空", "aether", "男", "male", "m", "男主", "哥哥"),
                appearance=(
                    "「空」，男性，金色中长发在脑后束成一根长麻花辫，金色双眸，左耳戴菱形星坠；"
                    "深褐/黑金露脐短衣配护腕、束脚长裤与长披风，衣纹随元素共鸣变色，身旁常伴派蒙。"
                ),
                sibling_note="在提瓦特寻找失散的妹妹「荧」。",
            ),
            "female": VariantSpec(
                key="female",
                name="荧",
                label="荧（女 · 妹妹）",
                aliases=("荧", "lumine", "女", "female", "f", "女主", "妹妹"),
                appearance=(
                    "「荧」，女性，及肩金色短发配双侧长鬓发，头戴白色异界小花发饰（因提瓦特之花），金色双眸；"
                    "白蓝淡金露背短裙配白袖套与长袜短靴，衣纹随元素共鸣变色，身旁常伴派蒙。"
                ),
                sibling_note="在提瓦特寻找失散的哥哥「空」。",
            ),
        },
    ),
    "strinova": WorldProtagonistSpec(
        code="strinova",
        world_name="卡拉彼丘",
        role_name="引航者",
        aliases=("strinova", "klbq", "卡拉彼丘", "卡丘"),
        default_variant="male",
        gender_switchable=False,
        variants={
            "male": VariantSpec(
                key="male",
                name="男引航者",
                label="男引航者（固定）",
                aliases=("男", "male", "m", "引航者"),
                appearance=(
                    "年轻男性人类轮廓（非超弦体，常在战术指挥与日常照应中统筹协作）；"
                    "官方未设固定立绘，衣着简洁干练，具体眉眼发色按日常互动自然呈现，勿凭空编造固定容貌。"
                ),
            ),
        },
    ),
    "diy": WorldProtagonistSpec(
        code="diy",
        world_name="自定义 / 无预设世界",
        role_name="重要对象",
        aliases=("diy", "custom", "自定义", "默认"),
        default_variant="",
        gender_switchable=False,
        variants={},
    ),
}

ORDERED_WORLD_CODES: tuple[str, ...] = ("ak", "arke", "zzz", "sr", "gi", "strinova", "diy")

_ALIAS_TO_WORLD: dict[str, str] = {}
for _code, _spec in WORLD_SPECS.items():
    _ALIAS_TO_WORLD[_code.lower()] = _code
    for _al in _spec.aliases:
        _ALIAS_TO_WORLD[_al.strip().lower()] = _code


def resolve_world_code(raw: str | None) -> str:
    """把世界观代码或别名（如 `终末地` / `arke` / `绝区零`）归一为标准世界观 code。"""
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    return _ALIAS_TO_WORLD.get(s, "")


def world_spec(world: str | None) -> WorldProtagonistSpec | None:
    code = resolve_world_code(world)
    if not code:
        return None
    return WORLD_SPECS.get(code)


def doc_world_code(doc: Any) -> str:
    """读取 PersonaDoc 的标准化世界观代号（空 world 归为 `diy`）。"""
    if doc is None:
        return ""
    raw = str(getattr(doc, "world", "") or "").strip()
    if not raw:
        return "diy"
    return resolve_world_code(raw)


def t1_scope_of(umo: str, groups: Any = None) -> str:
    """同记忆组内共享同一状态键；未入组则按当前会话 UMO。"""
    u = str(umo or "").strip()
    if not u:
        return ""
    if groups is not None:
        try:
            g = str(groups.group_of(u) or "").strip()
            if g:
                return g
        except Exception:
            pass
    return u


def t1_profile_key(scope: str, world: str) -> str:
    s = str(scope or "").strip()
    w = resolve_world_code(world) or str(world or "").strip().lower()
    if not s or not w:
        return ""
    return f"{s}|{w}"


def default_t1_state(world: str) -> dict[str, Any]:
    spec = world_spec(world)
    if spec is None:
        return {
            "world": str(world or "").strip(),
            "variant": "",
            "outfit": "",
            "masked": None,
            "note": "",
            "is_default": True,
            "updated": 0.0,
        }
    return {
        "world": spec.code,
        "variant": spec.default_variant,
        "outfit": spec.default_outfit,
        "masked": (bool(spec.mask.default) if spec.mask is not None else None),
        "note": "",
        "is_default": True,
        "updated": 0.0,
    }


def _normalize_raw_state(spec: WorldProtagonistSpec, raw: dict | None) -> dict[str, Any]:
    base = default_t1_state(spec.code)
    if not isinstance(raw, dict):
        return base

    v = str(raw.get("variant") or "").strip().lower()
    if v in spec.variants and (spec.gender_switchable or v == spec.default_variant):
        base["variant"] = v

    if spec.outfits:
        o = str(raw.get("outfit") or "").strip().lower()
        if o in spec.outfits:
            base["outfit"] = o

    if spec.mask is not None and "masked" in raw and raw["masked"] is not None:
        base["masked"] = bool(raw["masked"])

    note = str(raw.get("note") or "").strip()
    if note:
        base["note"] = note[:240]

    base["updated"] = float(raw.get("updated") or 0.0)
    is_def = (
        base["variant"] == spec.default_variant
        and base["outfit"] == spec.default_outfit
        and (spec.mask is None or base["masked"] == bool(spec.mask.default))
        and not base["note"]
    )
    base["is_default"] = bool(is_def)
    return base


def _enrich_state(spec: WorldProtagonistSpec, st: dict[str, Any]) -> dict[str, Any]:
    out = dict(st)
    vspec = spec.variants.get(out.get("variant") or "")
    out["world_name"] = spec.world_name
    out["role_name"] = spec.role_name
    out["gender_switchable"] = spec.gender_switchable
    out["variant_name"] = vspec.name if vspec else ""
    out["variant_label"] = vspec.label if vspec else "未设"
    ospec = spec.outfits.get(out.get("outfit") or "")
    out["outfit_title"] = ospec.title if ospec else ""
    if spec.mask is not None:
        m_on = bool(out.get("masked"))
        out["mask_label"] = spec.mask.on_label if m_on else spec.mask.off_label
    else:
        out["mask_label"] = ""
    return out


def resolve_effective_t1_profile(store: Any, scope: str, world: str) -> dict[str, Any]:
    """解析某 `(记忆组 scope, world)` 当前生效的完整 T1 形象配置（缺失时走世界观默认值）。"""
    spec = world_spec(world)
    if spec is None:
        return default_t1_state(world)
    key = t1_profile_key(scope, spec.code)
    raw = None
    if store is not None and key:
        try:
            raw = store.get(key)
        except Exception:
            raw = None
    norm = _normalize_raw_state(spec, raw if isinstance(raw, dict) else None)
    return _enrich_state(spec, norm)


def _match_variant(spec: WorldProtagonistSpec, raw: str) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    for k, vs in spec.variants.items():
        if s == k.lower() or s == vs.name.lower() or s == vs.label.lower():
            return k
        for al in vs.aliases:
            if s == al.lower():
                return k
    return ""


def _match_outfit(spec: WorldProtagonistSpec, raw: str) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    for k, ospec in spec.outfits.items():
        if s == k.lower() or s == ospec.title.lower():
            return k
        for al in ospec.aliases:
            if s == al.lower():
                return k
    return ""


def _parse_bool_toggle(raw: str) -> bool | None:
    s = str(raw or "").strip().lower()
    if s in ("on", "true", "1", "开", "开启", "戴", "戴上", "佩戴", "yes"):
        return True
    if s in ("off", "false", "0", "关", "关闭", "摘", "摘下", "不戴", "取下", "no"):
        return False
    return None


def _persist_state(store: Any, key: str, spec: WorldProtagonistSpec, st: dict[str, Any]) -> None:
    if store is None or not key:
        return
    is_def = (
        st["variant"] == spec.default_variant
        and st["outfit"] == spec.default_outfit
        and (spec.mask is None or st["masked"] == bool(spec.mask.default))
        and not st.get("note")
    )
    if is_def:
        store.pop(key, persist=True)
        return
    payload: dict[str, Any] = {
        "variant": st["variant"],
        "updated": st.get("updated") or time.time(),
    }
    if spec.outfits:
        payload["outfit"] = st["outfit"]
    if spec.mask is not None:
        payload["masked"] = bool(st["masked"])
    if st.get("note"):
        payload["note"] = st["note"]
    store.set(key, payload, persist=True)


def set_t1_profile(
    store: Any,
    scope: str,
    world: str,
    *,
    variant: str | None = None,
    outfit: str | None = None,
    masked: Any = None,
    note: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """更新 `(scope, world)` 的一个或多个配置项，返回 `(旧生效态, 新生效态, 变更说明列表)`。"""
    spec = world_spec(world)
    if spec is None:
        raise ValueError(f"未知世界观代号：{world!r}（可用：{', '.join(ORDERED_WORLD_CODES)}）")
    s = str(scope or "").strip()
    if not s:
        raise ValueError("缺少有效会话/记忆组 scope")
    key = t1_profile_key(s, spec.code)
    old_eff = resolve_effective_t1_profile(store, s, spec.code)
    next_st = {
        "world": spec.code,
        "variant": old_eff["variant"],
        "outfit": old_eff["outfit"],
        "masked": old_eff["masked"],
        "note": old_eff.get("note", ""),
        "updated": time.time(),
    }
    changes: list[str] = []

    if variant is not None:
        if not spec.variants:
            raise ValueError(f"世界观「{spec.world_name}」不设预设角色性别（可用备注补充自定义形象）")
        vk = _match_variant(spec, str(variant))
        if not vk:
            choices = " / ".join(vs.label for vs in spec.variants.values())
            raise ValueError(f"「{spec.world_name}」不支持性别/角色 `{variant}`（可选：{choices}）")
        if not spec.gender_switchable and vk != spec.default_variant:
            fixed_lbl = spec.variants[spec.default_variant].label
            raise ValueError(f"「{spec.world_name}」仅设【{fixed_lbl}】，不允许切换其它性别")
        if next_st["variant"] != vk:
            old_lbl = spec.variants[next_st["variant"]].name if next_st["variant"] in spec.variants else next_st["variant"]
            new_lbl = spec.variants[vk].name
            changes.append(f"性别/身份：{old_lbl} → {new_lbl}")
            next_st["variant"] = vk

    if outfit is not None:
        if not spec.outfits:
            raise ValueError(f"世界观「{spec.world_name}」当前无多套服饰切换项")
        ok = _match_outfit(spec, str(outfit))
        if not ok:
            choices = " / ".join(spec.outfits[k].title for k in spec.outfit_order)
            raise ValueError(f"「{spec.world_name}」不支持服饰 `{outfit}`（可选：{choices}）")
        if next_st["outfit"] != ok:
            old_o = spec.outfits[next_st["outfit"]].title if next_st["outfit"] in spec.outfits else next_st["outfit"]
            new_o = spec.outfits[ok].title
            changes.append(f"服饰：{old_o} → {new_o}")
            next_st["outfit"] = ok

    if masked is not None:
        if spec.mask is None:
            raise ValueError(f"世界观「{spec.world_name}」没有面具切换项")
        if isinstance(masked, bool):
            mval = masked
        else:
            parsed = _parse_bool_toggle(str(masked))
            if parsed is None:
                raise ValueError(f"面具开关值 `{masked}` 无效（请传 on / off 或 戴 / 摘）")
            mval = parsed
        if bool(next_st["masked"]) != mval:
            old_m = "on（佩戴）" if next_st["masked"] else "off（未戴）"
            new_m = "on（佩戴）" if mval else "off（未戴）"
            changes.append(f"面具：{old_m} → {new_m}")
            next_st["masked"] = mval

    if note is not None:
        cleaned = str(note or "").strip()[:240]
        if cleaned.lower() in ("清空", "清除", "clear", "none", "null", "无"):
            cleaned = ""
        if next_st["note"] != cleaned:
            changes.append(f"补充备注：{cleaned or '（已清空）'}")
            next_st["note"] = cleaned

    if changes:
        _persist_state(store, key, spec, next_st)
    new_eff = resolve_effective_t1_profile(store, s, spec.code)
    return old_eff, new_eff, changes


def reset_t1_profile(store: Any, scope: str, world: str) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """还原 `(scope, world)` 到世界观默认值。"""
    spec = world_spec(world)
    if spec is None:
        raise ValueError(f"未知世界观代号：{world!r}")
    s = str(scope or "").strip()
    old_eff = resolve_effective_t1_profile(store, s, spec.code)
    key = t1_profile_key(s, spec.code)
    if store is not None and key:
        store.pop(key, persist=True)
    new_eff = resolve_effective_t1_profile(store, s, spec.code)
    changes: list[str] = []
    if not old_eff.get("is_default"):
        changes.append("已重置为世界观默认形态")
    return old_eff, new_eff, changes


# ---------------------------------------------------------------- 动态注入渲染

def build_t1_appearance_block(
    doc: Any,
    *,
    store: Any = None,
    scope: str = "",
    tier: str = "friend",
) -> str:
    """构建动态段 `# 对话对象外貌与形态` 文本（严格仅在 Tier 1 返回内容）。"""
    if doc is None or str(tier) not in ("1", "intimate"):
        return ""
    wcode = doc_world_code(doc)
    if not wcode:
        return ""
    spec = world_spec(wcode)
    if spec is None:
        return ""

    eff = resolve_effective_t1_profile(store, scope, wcode)
    note = str(eff.get("note") or "").strip()
    if wcode == "diy":
        if not note:
            return ""
        return (
            f"# 对话对象外貌与形态（{spec.role_name} · 自定义备注）\n"
            f"- 外貌与特征：{note}"
        )

    vk = eff.get("variant") or spec.default_variant
    vspec = spec.variants.get(vk)
    if vspec is None:
        return ""

    lines: list[str] = [
        f"# 对话对象外貌与形态（{spec.role_name} · {vspec.name}）",
        f"- 当前主体：{vspec.appearance}",
    ]
    if vspec.sibling_note:
        lines.append(f"- 亲属关系：{vspec.sibling_note}")

    if spec.outfits:
        ok = eff.get("outfit") or spec.default_outfit
        ospec = spec.outfits.get(ok)
        if ospec is not None:
            dress = ospec.female_desc if (vk == "female" and ospec.female_desc) else ospec.male_desc
            lines.append(f"- 当前着装：{dress}")

    if spec.mask is not None:
        m_on = bool(eff.get("masked"))
        lines.append(f"- 面具状态：{spec.mask.on_desc if m_on else spec.mask.off_desc}")

    if spec.world_note:
        lines.append(f"- 世界设定补充：{spec.world_note}")

    if note:
        lines.append(f"- 额外自定义特征：{note}")

    return "\n".join(lines)


# ---------------------------------------------------------------- 切换过渡纠偏

def set_t1_transition(
    store: Any,
    scope: str,
    world: str,
    summary: str,
    *,
    turns: int = DEFAULT_T1_TRANSITION_TURNS,
) -> dict:
    """记录一次 T1 形象切换后的多轮纠偏状态（按记忆组 scope × world 共享）。"""
    spec = world_spec(world)
    wcode = spec.code if spec else resolve_world_code(world)
    key = t1_profile_key(scope, wcode)
    t = max(1, int(turns or DEFAULT_T1_TRANSITION_TURNS))
    if store is None or not key:
        return {}
    entry = {
        "world": wcode,
        "summary": str(summary or "").strip(),
        "turns_left": t,
        "total_turns": t,
        "umo_anchors": {},
    }
    store.set(key, entry, persist=True)
    return dict(entry)


def consume_t1_transition(
    store: Any,
    scope: str,
    world: str,
    umo: str,
    *,
    tail_sigs: list[str] | tuple[str, ...] = (),
) -> dict | None:
    """在 Tier 1 用户消息到来时消费一轮纠偏计数，并锁定该会话 UMO 的切换前上下文指纹。"""
    spec = world_spec(world)
    wcode = spec.code if spec else resolve_world_code(world)
    key = t1_profile_key(scope, wcode)
    u = str(umo or "").strip() or "_default"
    if store is None or not key:
        return None
    raw = store.get(key)
    if not isinstance(raw, dict):
        return None
    entry = dict(raw)
    rem = int(entry.get("turns_left") or 0)
    if rem <= 0:
        store.pop(key, persist=True)
        return None

    total = max(1, int(entry.get("total_turns") or rem))
    step = max(1, total - rem + 1)
    anchors = dict(entry.get("umo_anchors") or {})
    if u not in anchors:
        anchors[u] = [str(s) for s in (tail_sigs or ()) if s]
    anchor_sigs = [str(s) for s in (anchors.get(u) or []) if s]

    new_rem = rem - 1
    if new_rem <= 0:
        store.pop(key, persist=True)
    else:
        entry["turns_left"] = new_rem
        entry["umo_anchors"] = anchors
        store.set(key, entry, persist=True)

    return {
        "world": wcode,
        "summary": str(entry.get("summary") or "").strip(),
        "step": step,
        "total": total,
        "turns_left_before": rem,
        "turns_left_after": max(0, new_rem),
        "anchor_sigs": anchor_sigs,
    }


# ---------------------------------------------------------------- /tier1 指令解析与状态格式化

_FIELD_SYNONYMS: dict[str, str] = {
    "性别": "variant",
    "角色": "variant",
    "主角": "variant",
    "身份": "variant",
    "gender": "variant",
    "variant": "variant",
    "role": "variant",
    "服饰": "outfit",
    "衣服": "outfit",
    "着装": "outfit",
    "服装": "outfit",
    "套装": "outfit",
    "outfit": "outfit",
    "clothes": "outfit",
    "面具": "masked",
    "mask": "masked",
    "备注": "note",
    "特征": "note",
    "外貌": "note",
    "note": "note",
    "重置": "reset",
    "默认": "reset",
    "还原": "reset",
    "reset": "reset",
    "default": "reset",
    "状态": "status",
    "查看": "status",
    "status": "status",
    "list": "status",
}


def format_world_t1_status(
    store: Any,
    scope: str,
    world: str,
    *,
    group_name: str = "",
) -> str:
    """格式化单个世界观下 T1 可用的切换项、当前值与完整指令用法。"""
    spec = world_spec(world)
    if spec is None:
        return "未识别的世界观代号。可用代号：ak（明日方舟）、arke（终末地）、zzz（绝区零）、sr（星铁）、gi（原神）、strinova（卡拉彼丘）、diy（自定义）。"

    eff = resolve_effective_t1_profile(store, scope, spec.code)
    scope_tag = f"记忆组「{group_name}」共享" if group_name else "当前会话生效"
    lines: list[str] = [
        f"【{spec.world_name}（{spec.code}）· {spec.role_name}】Tier 1 形象设置（{scope_tag}）"
    ]

    if spec.variants:
        vk = eff.get("variant") or spec.default_variant
        v_cur = spec.variants[vk].label if vk in spec.variants else vk
        if spec.gender_switchable:
            v_opts = " / ".join(
                f"{vs.name}" + ("（默认）" if k == spec.default_variant else "")
                for k, vs in spec.variants.items()
            )
            lines.append(
                f"- 性别/角色：当前【{v_cur}】 | 可选：{v_opts}"
                f" | 指令：/tier1 {spec.code} 性别 男|女"
            )
        else:
            lines.append(f"- 性别/角色：当前【{v_cur}】（固定单态，不可切换其它性别）")
    else:
        lines.append("- 性别/角色：（无预设外观，完全按下方备注补充）")

    if spec.outfits:
        ok = eff.get("outfit") or spec.default_outfit
        o_cur = spec.outfits[ok].title if ok in spec.outfits else ok
        o_opts = " / ".join(
            spec.outfits[k].aliases[0] + ("（默认）" if k == spec.default_outfit else "")
            for k in spec.outfit_order
        )
        lines.append(
            f"- 服饰：当前【{o_cur}】 | 可选：{o_opts}"
            f" | 指令：/tier1 {spec.code} 服饰 <名>"
        )

    if spec.mask is not None:
        m_on = bool(eff.get("masked"))
        m_cur = "on（佩戴面具）" if m_on else "off（未戴面具，默认）"
        lines.append(
            f"- 面具：当前【{m_cur}】 | 可选：on / off"
            f" | 指令：/tier1 {spec.code} 面具 on|off"
        )

    cur_note = eff.get("note") or "无"
    lines.append(f"- 备注：当前【{cur_note}】 | 指令：/tier1 {spec.code} 备注 <描述|清空>")
    lines.append(f"- 重置：/tier1 {spec.code} reset")
    return "\n".join(lines)


def format_t1_overview(
    store: Any,
    scope: str,
    *,
    current_world: str = "",
    group_name: str = "",
) -> str:
    """`/tier1` 无参数时的总览卡片：含当前世界现状 + 全世界观入口提示。"""
    parts: list[str] = []
    if current_world and world_spec(current_world) is not None:
        parts.append(format_world_t1_status(store, scope, current_world, group_name=group_name))
        parts.append("")
    parts.append("可用世界观代号（支持英文代号或中文简称）：")
    for code in ORDERED_WORLD_CODES:
        sp = WORLD_SPECS[code]
        eff = resolve_effective_t1_profile(store, scope, code)
        tags: list[str] = []
        if sp.variants:
            tags.append(eff.get("variant_name") or eff.get("variant_label") or "")
        if sp.outfits and eff.get("outfit_title"):
            tags.append(eff["outfit_title"])
        if sp.mask is not None:
            tags.append("面具:" + ("on" if eff.get("masked") else "off"))
        if eff.get("note"):
            tags.append("有备注")
        cur_txt = " / ".join(t for t in tags if t) or "未填备注"
        caps = []
        if sp.gender_switchable:
            caps.append("性别")
        if sp.outfits:
            caps.append("服饰")
        if sp.mask is not None:
            caps.append("面具")
        caps.append("备注")
        parts.append(f"- {code}（{sp.world_name}）：当前[{cur_txt}] | 可调：{'·'.join(caps)}")
    parts.append("\n查看某世界全部切换项：/tier1 <世界观代号>（如 /tier1 arke、/tier1 zzz）")
    return "\n".join(parts)


def parse_tier1_command(tokens: list[str], *, current_world: str = "") -> dict[str, Any]:
    """解析 `/tier1 ...` 结构化参数。

    支持：
    - `/tier1`                                -> overview
    - `/tier1 <world>`                        -> status(world)
    - `/tier1 <world> <field> [value...]`     -> set / field_help / reset / status
    - `/tier1 <field> [value...]`             -> 若省略 world，回退到 current_world
    - `/tier1 <world> <direct_value>`         -> 例 `/tier1 zzz 铃`、`/tier1 zzz 录像店`
    """
    toks = [str(t or "").strip() for t in (tokens or []) if str(t or "").strip()]
    if not toks:
        return {"action": "overview", "world": resolve_world_code(current_world)}

    first = toks[0]
    w = resolve_world_code(first)
    if w:
        rest = toks[1:]
        world = w
    elif first.lower() in _FIELD_SYNONYMS:
        world = resolve_world_code(current_world)
        if not world:
            return {"action": "error", "message": "请先指定世界观代号（例如：/tier1 arke 面具 on 或 /tier1 zzz 服饰 录像店）。"}
        rest = toks
    else:
        return {
            "action": "error",
            "message": f"未识别的世界观或子命令：`{first}`。\n可用世界观代号：ak（明日方舟）、arke（终末地）、zzz（绝区零）、sr（星铁）、gi（原神）、strinova（卡拉彼丘）、diy。",
        }

    if not rest:
        return {"action": "status", "world": world}

    spec = WORLD_SPECS[world]
    sub = rest[0]
    field = _FIELD_SYNONYMS.get(sub.lower())

    if field == "status":
        return {"action": "status", "world": world}
    if field == "reset":
        return {"action": "reset", "world": world}

    if field in ("variant", "outfit", "masked", "note"):
        val_tokens = rest[1:]
        if not val_tokens:
            return {"action": "field_help", "world": world, "field": field}
        val = " ".join(val_tokens).strip()
        return {"action": "set", "world": world, "field": field, "value": val}

    # 快捷直写值：/tier1 arke 男 / /tier1 zzz 铃 / /tier1 zzz 录像店 / /tier1 arke 摘面具
    joined = " ".join(rest).strip()
    if spec.variants and _match_variant(spec, joined):
        return {"action": "set", "world": world, "field": "variant", "value": joined}
    if spec.outfits and _match_outfit(spec, joined):
        return {"action": "set", "world": world, "field": "outfit", "value": joined}
    if spec.mask is not None and _parse_bool_toggle(joined) is not None:
        return {"action": "set", "world": world, "field": "masked", "value": joined}
    if spec.mask is not None and joined in ("戴面具", "摘面具", "摘下面具", "戴上面具"):
        return {
            "action": "set",
            "world": world,
            "field": "masked",
            "value": "on" if "戴" in joined else "off",
        }

    return {
        "action": "error",
        "world": world,
        "message": f"「{spec.world_name}（{world}）」无法识别参数：`{joined}`。\n用 `/tier1 {world}` 查看当前世界可用的切换项与用法。",
    }
