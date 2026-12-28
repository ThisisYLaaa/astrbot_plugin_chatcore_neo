# -*- coding: utf-8 -*-
"""chatcore_neo —— 整合 chatcore_lite / lili_state / livingmemory / proactive_chat。

架构纪律（方案 3.4 / 3.5 / 11.4）
---------------------------------
1. **唯一生成入口**：除 `proactive` 的合成事件外，任何模块都不直接调 provider。
   本文件里没有一处 `text_chat` / `get_provider_by_id`。
2. **唯一注入点**：`on_llm_request` 里由 `PromptAssembler` 统一写 `req`。
   动态内容一律 `extra_user_content_parts` + `mark_as_temp()`，**绝不写 `req.contexts`**。
3. **零反射耦合**：不查 `star_map`、不按类名找别的插件。
4. **禁字符串嗅探**：`world` / 系列一律来自 `persona.yaml` 的外键。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star

from .core import compat, paths, world as world_mod
from .core import style_bank as style_mod
from .core.attention import AttentionManager
from .core.banter import (BanterManager, BanterPeer, BanterTurnPlan,
                          persona_brief)
from .core.groups import MemoryGroups
from .core.group_journal import GroupJournal
from .core.impression import ImpressionSummarizer
from .core.interactions import (MergeGate, PokeHandler, build_quote_block,
                                extract_reply_target, is_poke_event,
                                poke_target)
from .core.interject import (DEFAULT_SETTINGS as INTERJECT_DEFAULTS,
                             GroupInterjectCoordinator,
                             InterjectStore,
                             is_benign_call_prefix,
                             load_settings as interject_settings,
                             mentions_persona_name,
                             migrate_settings_from_cfg as migrate_interject_settings)
from .core.judge import Judge, resolve_using_provider
from .core.agent_pull import (build_group_recent_pointer,
                              format_group_recent_tool_result,
                              lookup_character_detail,
                              resolve_group_recent_mode,
                              resolve_memory_pull_plan,
                              search_recent_history)
from .core.assembler import AssemblyInput, MARK_END, PromptAssembler
from .core.budget import PrefixFingerprintTracker, short_hash
from .core.characters import (DEFAULT_CHARACTERS, CharacterMatcher,
                              CharacterStore)
from .core.costars import CoStarStore
from .core.costars import build_block as build_costar_block
from .core.costars import strip_leading_speaker
from .core.filter_retry import (STRIP_TAG_GROUP_RECENT,
                                filter_retry_stats,
                                install_cross_session_filter_retry,
                                split_group_recent_dynamic)
from .core.persona_voices import PersonaVoiceStore
from .core.qq_profile import QQProfileSyncer
from .core.history_hygiene import (DEFAULT_REFUSAL_PLACEHOLDER,
                                   install_send_side_strip,
                                   quarantine_refusals,
                                   reroute_inner_thoughts,
                                   set_send_side_strip_enabled,
                                   split_inner_thoughts,
                                   strip_history_markers,
                                   strip_reasoning,
                                   strip_system_reminders, strip_tool_results)
from .core.inject import (GROUP_ONLY_NSFW_SKILLS, build_marker_block,
                          soften_private_quoted_text, strip_nsfw_skills)
from .core.memory import build_default as build_memory
from .core.narrative_blocks import NarrativeBlock, parse_narrative_blocks
from .core.output import (clean_segments, fix_literal_mentions,
                         format_speaker_transcript, has_marker_tokens,
                         is_refusal,
                         is_safety_refusal,
                         is_silent_nop,
                         normalize_speaker_segments, parse_markers,
                         split_narrative, split_raw,
                         split_reply_by_speaker,
                         strip_legacy_segment_marks, strip_marker_tokens,
                         strip_markers,
                         strip_refusal_inline,
                         strip_trailing_period)
from .core.proactive import (ProactiveScheduler,
                             is_adapter_online,
                             load_settings as proactive_settings,
                             probe_adapter_online,
                             synthesize_event)
from .core.segment_agent import SegmentAgent
from .core.session_params import MODE_NARRATIVE, MODE_PLAIN
from .core import commands as commands_mod
from .core.persona import PersonaService
from .core.persona import render as R
from .core.persona.model import PersonaDoc
from .core.sessionmap import JsonMap
from .core.nsfw_plot import (PlotStore,
                             build_block as build_plot_block,
                             generate_outline as generate_plot_outline)
from .core.nsfw_state import IDLE_CLOSE_THRESHOLD as NSFW_IDLE_THRESHOLD, NsfwStateStore
from .core.state import Privilege, StateStore, safe_segment
from .core.stream import (StreamSplitter, sent_text_should_replace,
                          should_suppress_tool_preamble)
from .core.tool_replay import ToolReplayGuard
from .core.tts import TTS
from .core import webadmin
from .core.instances import InstanceStore, MINIMAL_PRESET
from .core.persona_pool import PersonaPool

from contextvars import ContextVar

PLUGIN_NAME = "astrbot_plugin_chatcore_neo"

# 当前正在处理的实例 id（UMO 第一段）。由事件入口设置，后台任务显式传参。
_CUR_INST: ContextVar[str] = ContextVar("ccn_inst", default="")
# 当前正在处理的会话 umo。记忆组跨实例共享时要靠它把记忆路由到组的主实例
# （见 `Plugin.mem` / `MemoryGroups.memory_instance_of`）；不是实例维度的。
_CUR_UMO: ContextVar[str] = ContextVar("ccn_umo", default="")


def inst_of_umo(umo: str) -> str:
    """`BotA:GroupMessage:123` -> `BotA`。"""
    return str(umo or "").split(":", 1)[0]


class _DropNoise(logging.Filter):
    """丢掉含指定文案的日志记录（目前只用于框架那条每轮都刷的警告）。"""

    def __init__(self, needles: tuple[str, ...]) -> None:
        super().__init__()
        self.needles = needles

    def filter(self, record) -> bool:                 # noqa: A003
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(n in msg for n in self.needles)


def _install_log_noise_filter() -> None:
    """屏蔽框架的 `pre-send event hook` 警告。

    框架在「流式 + 存在 on_decorating_result 处理器」时每条消息都打一次
    `Plugins that depend on the pre-send event hook may not work correctly…`。
    本插件对流式结果是**显式处理**的（见 `_stream_deliver` 与
    `on_decorating_result` 里的 STREAMING_RESULT 分支），这条警告对本插件
    是误报，留着只会把日志刷满。
    """
    f = _DropNoise(("pre-send event hook",))
    targets = []
    try:
        targets.append(logging.getLogger("astrbot"))
        targets.extend(logging.getLogger().handlers)
        targets.extend(logging.getLogger("astrbot").handlers)
    except Exception:
        pass
    for t in targets:
        try:
            if not any(isinstance(x, _DropNoise) for x in t.filters):
                t.addFilter(f)
        except Exception:
            pass


class _MemProxy:
    """按当前实例把调用转发给对应的 MemoryService。

    271 处 `self.memory.*` 调用点因此**不需要改**：实例由 contextvar 决定，
    后台任务里用 `plugin.mem(inst)` 显式取。
    """

    __slots__ = ("_p",)

    def __init__(self, plugin) -> None:
        object.__setattr__(self, "_p", plugin)

    def __getattr__(self, name):
        return getattr(self._p.mem(), name)

    def __setattr__(self, name, value):
        setattr(self._p.mem(), name, value)

# 管道耗时探针挂在事件 extras 上的键
_TRACE_KEY = "ccn_trace_entry_ts"


def _int_or(value, default: int) -> int:
    """转 int；只在 None / 转换失败时用默认值（`0` 是合法值）。"""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

# 事件 extras 的键（在 on_llm_request 里写，在 on_llm_response 里读）
X_UMO = "_ccn_umo"
X_PERSONA = "_ccn_persona"
X_UID = "_ccn_uid"
# 记忆归属 id：私聊里 X_UID 是空串（状态按会话级存），但记忆/近况必须知道
# "这是谁说的"，否则组内近况在私聊侧永远查不到（见 on_llm_request 注释）。
X_MEM_UID = "_ccn_mem_uid"
X_TIER = "_ccn_tier"
X_NSFW = "_ccn_nsfw"
X_USER_MSG = "_ccn_user_msg"
X_INJECTED = "_ccn_injected"
# 印象的存储键（= 具体用户）。私聊里 `X_UID` 是空串（状态按会话级存），
# 但印象按**人**存，所以单独记一个键，避免请求/响应两侧算出不同的值。
X_IMP_UID = "_ccn_imp_uid"
# 注意力「软触发」命中后自己把消息叫醒时打的标记。
# 两处用它：① 闸门见它就放行（否则会当成"未命中命令的唤醒消息"拦掉）
#           ② `_decide_reply` 见它就跳过重复掷骰子
X_ATTN_WAKE = "_ccn_attention_wake"
X_INTENT_WAKE = "_ccn_intent_wake"
X_SILENT_NOP = "_ccn_silent_nop"
X_BANTER_CTX = "_ccn_banter_ctx"

# 流式传输（见 `_stream_deliver`）：三个挂在事件 extras 上的键。
#   X_STREAM_REQ   —— 本轮的流式由插件开关放行（流式下禁用分段子代理的判据）
#   X_STREAM_READY —— `send_streaming` 已被本插件接管（只装一次）
#   X_STREAMED     —— 本轮真的走了接管后的流式发送（输出层据此不再重复处理）
#   X_STREAM_SENT  —— 流式层实际发出的段数（0 = 一个字都没发出去，见兜底补发）
X_STREAM_REQ = "_ccn_stream_req"
X_STREAM_READY = "_ccn_stream_ready"
X_STREAMED = "_ccn_streamed"
X_STREAM_SENT = "_ccn_stream_sent"
# 流式链路**实际收到的字符数**（`"".join(parts)` 的长度）。与框架最终的
# `resp.completion_text` 比对，不一致就说明流式链路上有内容没送到 ——
# 2026-11-23 排查过一次性：QQ 里只到「重点是」，而模型输出还有 16 字。
X_STREAM_RECV = "_ccn_stream_recv"
# 流式层**实际发出**的清洗后正文（按发送顺序拼接）。与 `resp.completion_text`
# 对齐用：provider 在流末尾被判 content_filter 时，框架只把最终那家（fallback）
# 的正文交回来，用户先看到的前一段不在里面；不补这一段，状态日志/长期记忆就会
# 缺掉用户实际看过的话（2026-12-12 蕾米埃尔 15:03 那轮：强强 3 段 + 回退 4 段）。
X_STREAM_SENT_TEXT = "_ccn_stream_sent_text"
# 工具执行边界：`on_using_llm_tool` 触发 = 本轮 LLM 输出已完整、接下来是工具。
# 流式发送器在这个键上挂一个队列，收到哨兵就把攒着的段落立刻发出去。
# 为什么需要它：框架只在 `show_tool_use_status=True` 时才 yield
# `type="break"` 的分段信号（astr_agent_run_util.py:219），线上该配置是 False，
# 于是"好的。"这类短句会一直攒到整个 agent 循环结束才 flush。
X_STREAM_BOUNDARY = "_ccn_stream_boundary"

# 拒答标记：流式首段命中安全拒答且整轮最终仍拒答时置位，落历史/长期记忆时据此跳过，
# 避免"我拒了"成为下一轮最强的自我锚点（模型读到自己上一轮拒绝会继续拒）。
X_REFUSED_TURN = "_ccn_refused_turn"


# 框架在「本轮被要求停止」时塞给用户的固定文案
# （backend/app/astrbot/core/agent/runners/tool_loop_agent_runner.py:
#  USER_INTERRUPTION_MESSAGE = "Output stopped."）。撤回取消把 agent 停掉后，
# 框架把它当成"最终回复"交付 —— 用户看到的就是一句莫名其妙的英文。
# 这类文本一律按"不是正文"处理：http 输出层与流式兜底各拦一次。
INTERRUPTION_TEXTS = ("Output stopped.", "Stop output.")


def _is_interruption_text(text: str) -> bool:
    return (text or "").strip() in INTERRUPTION_TEXTS


# QQ 状态为「请勿打扰」且设了自动回复时，收到消息会回发固定前缀的自动回复。
# 必须无条件拦截，否则双方互相回复会陷入死循环，也会污染群聊流水与空闲计时。
AUTO_REPLY_PREFIX = "[自动回复]"


def _is_auto_reply_text(text: str) -> bool:
    return (text or "").lstrip().startswith(AUTO_REPLY_PREFIX)
# 叫醒词（call_prefix）：消息以它开头时**只触发 LLM 回复，不触发指令**。
# 三处用它：① 闸门见它就放行（它不是"未命中命令的唤醒消息"）
#           ② 剥词后把 is_at_or_wake_command 置真，让消息走 LLM 链路
#           ③ 让 `_is_command_result` 认得"这条结果不是命令产生的"
X_CALL_PREFIX = "_ccn_call_prefix"
X_COSTARS = "_ccn_costars"


# 群聊流水行的前缀：`[10-01 周三 13:39]`（30 分钟窗口内，年份无意义）
_LIVE_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _live_stamp(ts: int) -> str:
    """把流水时间戳渲染成行前缀——补回历史 reminder 被清理后丢掉的时间线索。"""
    lt = time.localtime(ts)
    return (f"[{lt.tm_mon:02d}-{lt.tm_mday:02d} "
            f"{_LIVE_WEEKDAYS[lt.tm_wday]} "
            f"{lt.tm_hour:02d}:{lt.tm_min:02d}]")


class ChatCoreNeoPlugin(Star):

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        paths.ensure_dirs()
        from .core.global_models import GlobalModels
        self.global_models = GlobalModels(paths.ROOT, config)
        self.global_models.report(context)
        _install_log_noise_filter()

        # ---- 实例化：必须早于任何 _cfg 调用 ----
        self._mem_cache: dict = {}
        try:
            self._inst_store = InstanceStore(context.get_config())
        except Exception:
            self._inst_store = InstanceStore(None)
        if bool(config.get("instance_auto_create", True)):
            self._inst_store.ensure_all(
                template=config,
                use_preset=bool(config.get("instance_new_preset", True)))
        self._default_inst = self._inst_store.default_id()
        self._inst_cfgs: dict = {}
        for _i in self._inst_store.loaded_ids():
            _c = self._inst_store.load_cfg(_i)
            if _c is not None:
                self._inst_cfgs[_i] = _c
        self._ensure_interject_settings()
        self._persona_pool = PersonaPool(paths.INSTANCES_DIR)

        self.personas = PersonaService()
        self.state = StateStore(
            default_affection=self._cfg("initial_affection", 65),
            default_lewdness=self._cfg("initial_lewdness", 20),
            default_depravity=self._cfg("initial_depravity", 0))
        # 特权用户：每个实例有且只有一名（该实例 config.json 的 privilege_uid）。
        # 实例边界本身就是原来的"分会话前缀"，所以不再需要覆盖表。
        self.privilege = Privilege(
            uid_of=lambda inst: self._cfg("privilege_uid", "", inst=inst))
        self.templates = compat.EventTemplateStore()
        # 跨会话记忆组：记忆按组键存取，多会话共享一份
        self.groups = MemoryGroups()
        # 组内近况流水：同一用户在**其他会话**里刚说过的话（1 小时窗口）
        self.group_journal = GroupJournal(paths.STATE_DIR / "_group_recent.jsonl")
        # 多人格同台：会话级副人格列表（仅剧情模式生效，见 core/costars.py）
        self.costars = CoStarStore()
        # 人格音色：人格 id → TTS voice_id。**没填就不发语音**（见 core/persona_voices.py）
        self.persona_voices = PersonaVoiceStore()
        # QQ 账号资料（昵称 + 头像）同步器（按实例维度防抖合并、幂等去重）
        self.qq_profile = QQProfileSyncer(self)
        self.assembler = PromptAssembler()

        self._intent_last: dict = {}
        # 本轮触发消息 id（umo -> message_id），供撤回取消匹配
        self._active_triggers: dict = {}
        # 已收到撤回通知的消息 id（(umo, message_id) -> ts），供早到撤回拦截
        self._recalled_mids: dict = {}
        # 同群多 Bot 识别与防互刷/防抢答协同状态
        self._known_self_ids: set[str] = set()
        for _u, _tpl in self.templates.items():
            _sid = str((_tpl or {}).get("self_id") or "").strip()
            if _sid:
                self._known_self_ids.add(_sid)
        self._group_interject_claims: dict = {}
        self._group_interject_last: dict = {}
        self._group_proactive_last: dict = {}
        self._interject_coord = GroupInterjectCoordinator(
            claims=self._group_interject_claims,
            last_map=self._group_interject_last,
        )
        self.banter = BanterManager(paths.BANTER_SETTINGS)
        self._online_probe_cache: dict[str, tuple[float, bool]] = {}
        # 人格切换提醒（umo -> 提醒文本）：/persona 切换后记下，
        # 在下一轮装配时以"系统通知"注入动态段，强制模型切换到新身份。
        # 不记的话，旧人格在历史上下文里刷过几十条，模型会沿惯性继续扮演
        # 旧角色（实测：切到半言后仍以"香奈美"自称回复）。
        self._persona_switch_notice: dict = {}
        # 暗版/二创属性开关切换后的多轮过渡状态（按 (umo, persona_id) 落盘保存）
        self._yandere_transitions = JsonMap(paths.STATE_DIR / "_yandere_transitions.json")
        # Tier 1 主角（对话对象）外观与形态档案（按「记忆组 scope × world」共享落盘）
        self._t1_profiles = JsonMap(paths.STATE_DIR / "_t1_profiles.json")
        self._t1_transitions = JsonMap(paths.STATE_DIR / "_t1_transitions.json")
        self._mem_tasks: set = set()
        self._char_seeded: set = set()
        # 分段提示词可编辑覆盖（state/_segment_prompts.json，WebUI「交互」页签）。
        # 必须在 runtime 之前建好：SegmentAgent 构造时要拿到它。
        self._segment_prompts = JsonMap(paths.STATE_DIR / "_segment_prompts.json")

        # ---- 每个实例一套运行时 ----
        # 注意力/判定/分段/戳/合并/TTS/印象/角色库/主动消息/记忆全部按实例隔离；
        # 271 处 `self.xxx` 通过下面的 property 自动落到「当前实例」。
        self._runtimes: dict = {}
        self._rt(self._default_inst)
        self.memory = _MemProxy(self)

        self._session_persona = self.state.session_persona
        self._session_convs = self.state.session_convs
        self._initialized = self.state.session_initialized
        # 人格切换上下文对账的每会话异步锁（防并发重入/工具/WebUI 同时建重对话）
        self._conv_locks: dict[str, asyncio.Lock] = {}
        # 会话级发言参数（发言模式 / 额外规则，见 core/session_params.py）
        # WebUI「会话设置」页签读写；未设置的会话按类型默认。
        self._session_params = JsonMap(paths.STATE_DIR / "_session_params.json")
        # 按 (umo, persona_id) 独立保存的病娇/重女开关（仅支持定制 tier.yandere.md 的人格）
        self._session_yandere = JsonMap(paths.STATE_DIR / "_session_yandere.json")
        # NSFW 剧情 flag（core/nsfw_plot.py）：立起后每轮把大纲注入动态段，
        # 剧情结束由 bot 调 `nsfw_plot_end` 放下。落盘，跨重启保留。
        self._nsfw_plot = PlotStore(paths.STATE_DIR / "_nsfw_plot.json")
        # 动态 NSFW 状态机（core/nsfw_state.py）：按会话开关是否在动态段展开完整规则。
        self._nsfw_state = NsfwStateStore(paths.STATE_DIR / "_nsfw_state.json")
        # uid → 昵称：管理页下拉框显示「QQ + 昵称」的数据源。
        # 每条消息顺手更新，只在昵称变化时落盘（见 _note_identity）。
        self._user_names = JsonMap(paths.STATE_DIR / "_user_names.json")
        # 群 umo → 群名。平台把 `group_name` 直接带在群消息里，同样白捡；
        # 历史会话和平台不带群名的场合由管理页的「补齐群名与昵称」调
        # `get_group_info` 补（见 webadmin.refresh_names）。
        self._group_names = JsonMap(paths.STATE_DIR / "_group_names.json")
        self._seed_names_from_templates()
        self._import_legacy_names()
        # 主动消息状态从「全局一份」拆成「每实例一份」（幂等，只跑一次）
        try:
            self._migrate_proactive_state()
        except Exception as e:
            logger.warning(f"[chatcore_neo] 主动消息状态迁移异常：{e!r}")

        self._stats = {"llm_request": 0, "injected": 0, "stripped": 0,
                       "state_updates": 0, "errors": 0,
                       # 风格注入生效的轮数（见 _style_block）
                       "style_injected": 0}
        # 思考块剥离：装在 provider 的 payload 收尾上（发送时剥、库里保留）。
        # 装不上就退回老的请求侧剥离 —— 那条路会被落库反噬（2026-11-25 那次
        # 「历史里的思考看不见了」就是它，见 history_hygiene 的注释）。
        self._ensure_send_side_strip()
        self._ensure_filter_retry_hook()
        self._prefix_tracker = PrefixFingerprintTracker()
        # 流式传输统计（管理页「交互」页签展示；重载即归零）
        self._stream_stats = {"turns": 0, "segments": 0, "chars": 0,
                              "errors": 0, "last_error": "",
                              "last_turn_ms": 0, "degraded": 0,
                              # 上游内容过滤的"软拒绝"整句被丢弃的次数
                              "refusals": 0}
        self._last_error = ""
        # 主动消息「真伪会话」判定的缓存：(状态根目录 mtime, 会话目录名集合)
        # 撤回拍一拍的去重/冷却：原来在方法里 `hasattr` 懒建，
        # 静态接线测试会把它当成"__init__ 没构造的属性"，显式构造更稳。
        self._recall_poke_claims: dict = {}
        self._recall_poke_at: dict = {}
        self._known_cache: tuple[int, set[str]] | None = None
        # AstrBot 侧会话存活缓存：DB `conversations` 里仍有对话记录的 UMO
        # 集合（safe 段格式，与 state 目录名同构）。None = 还没拉到/已过期，
        # `_session_known` 在存活集未知时回退目录判定，并按需后台补拉。
        # 用户在 AstrBot 删掉的会话会从 DB 消失但插件目录还在 —— 这正是
        # 「孤儿会话」判定的依据（见 _session_known 与 webadmin.build_sessions）。
        self._alive: set[str] | None = None
        self._alive_ts: float = 0.0        # 上次成功拉取的时刻（monotonic）
        self._alive_kick_ts: float = 0.0   # 上次发起后台拉取的时刻（防刷任务）
        self._alive_ttl: float = 60.0
        self._alive_inflight: asyncio.Task | None = None
        # 群聊发言流水（内存，不落盘）：umo → 最近群成员发言 `{u,n,t,ts}`。
        # 框架的群聊 contexts 里所有 user 消息**没有说话人标识**，模型因此
        # 分不清"这句话是谁说的"（群聊认错人）。这里由插件自己按事件标注
        # 说话人并在注入时补充给模型。
        self._live: dict[str, list[dict]] = {}

        # WebUI 管理接口（页面在 pages/admin/index.html）
        self.web_paths: list = []
        if bool(self._cfg("enable_admin_page", True)):
            try:
                self.web_paths = webadmin.register(self)
                logger.info(
                    f"[chatcore_neo] 已注册 {len(self.web_paths)} 个管理接口 "
                    f"({webadmin.API_PREFIX}/*)")
            except Exception as e:
                logger.warning(f"[chatcore_neo] 注册管理接口失败: {e!r}")

        # 角色库键位补齐（首次运行建 characters.json；已有文件只补缺不覆盖）
        self.seed_characters()

        logger.info(
            f"[chatcore_neo] 人格 {len(self.personas)} 个；"
            f"世界观 {world_mod.stats().text()}；"
            f"状态 {self.state.stats()}；数据根 {paths.ROOT}"
        )
        for err in self.personas.errors:
            logger.warning(f"[chatcore_neo] 人格加载异常: {err}")

    # ------------------------------------------------------------------ 生命周期
    async def initialize(self):
        # ---- 可选扩展接口（无注册者时零行为；见 core/extapi.py）----
        try:
            from .core.extapi import ExtApi
            self.extapi = ExtApi(self)
            setattr(self.context, "ccn_extapi", self.extapi)
        except Exception as _ext_err:
            logger.warning(f"[chatcore_neo] extapi 挂载失败: {_ext_err!r}")
        """插件加载完成（含热重载）后启动主动消息调度循环。

        旧实现只在 `__init__` 里 new 了 `ProactiveScheduler`，却从不调用
        `start()` —— 主循环从未运行（state.json 里只有用户活动账本在涨、
        ticks 恒为 0），"半夜主动开口"因此一条都发不出来。
        """
        if not self._cfg("enabled", True):
            logger.info("[chatcore_neo] 插件已禁用，主动消息调度不启动")
            return
        # 每个实例一条调度循环（各自的事件模板与会话表）
        for iid in list((getattr(self, "_inst_cfgs", {}) or {}).keys()) or [self._default_inst]:
            try:
                rt = self._rt(iid)
                # 把实例 id 绑进回调：同一条 emit 要写回**发起实例**的调度器状态，
                # 并在合成事件期间切到该实例的上下文（人格/记忆组按会话 umo 走，
                # 其余按实例隔离的配置才不会错用默认实例）。
                rt.scheduler.start(
                    lambda umo, _i=iid: self._emit_proactive(umo, inst=_i))
                if not rt.scheduler.running:
                    logger.warning(f"[chatcore_neo] {iid}: 主动消息调度启动失败（无事件循环）")
                else:
                    logger.info(f"[chatcore_neo] {iid}: 主动消息调度已启动")
            except Exception as e:
                logger.warning(f"[chatcore_neo] {iid}: 主动消息调度启动异常：{e!r}")
        # 主动消息没有"实例级总开关"：每个实例一条循环，谁开口由
        # 「主动消息 → 分会话配置」里该会话的 opt-in 决定（见 should_emit）。

        # 启动后把各在线实例的 QQ 昵称与头像对齐到各自默认人格：
        # 若此前未同步过或默认人格变更，自动在启动后补齐一次（幂等缓存命中则跳过）。
        async def _boot_profile_sync() -> None:
            # 平台适配器是**插件加载之后**才连上的（实测慢 0.5~3 秒，冷启动更久），
            # 所以不能只等 6 秒：全失败就继续等，最多三轮。
            waits = (20, 25, 45)
            last: dict = {}
            for w in waits:
                await asyncio.sleep(w)
                try:
                    last = await self._qq_syncer().sync_all_instances()
                except Exception as e:
                    logger.debug(f"[chatcore_neo] QQ 资料启动对齐失败: {e!r}")
                    continue
                if last.get("ok") or not last.get("total") or not last.get("failed"):
                    break
            if last.get("total"):
                msg = (f"[chatcore_neo] QQ 资料对齐：成功 {last.get('ok', 0)}"
                       f" / 跳过 {last.get('skipped', 0)}"
                       f" / 失败 {last.get('failed', 0)}"
                       f"（共 {last['total']}）")
                if last.get("failed"):
                    reasons = last.get("reasons") or {}
                    top = sorted(reasons.items(), key=lambda kv: -kv[1])[:3]
                    if top:
                        msg += "；原因：" + "、".join(f"{k}×{v}" for k, v in top)
                    if last.get("fail_insts"):
                        msg += "；失败实例：" + "、".join(last["fail_insts"][:4])
                    logger.warning(msg)
                else:
                    logger.info(msg)

        try:
            self._spawn(_boot_profile_sync())
        except Exception:
            pass

    # ------------------------------------------------------------------ 配置
    @staticmethod
    def _num(value, default):
        """只在值为 `None` 时取默认；`0` / `0.0` 是合法值，必须原样保留。

        旧的 `<v> or <默认>` 写法会把用户显式配置的 0 换成默认值，
        使 schema 里标注"0 = 关闭 / 不限"的项永远做不到
        （例如 `max_history_count: 0` 表示不限、`attention_*: 0` 表示关闭该加成）。
        """
        return default if value is None else value

    def cfg_of(self, inst: str = ""):
        """取某实例的配置对象；未指定时取当前上下文 / 默认实例。

        实例是运行中新增的（新平台接进来）时惰性加载，避免启动后才建目录
        的实例拿到模板配置。
        """
        i = inst or _CUR_INST.get() or getattr(self, "_default_inst", "")
        cfgs = getattr(self, "_inst_cfgs", None)
        if cfgs is None:
            cfgs = self._inst_cfgs = {}
        c = cfgs.get(i)
        if c is None and i:
            try:
                c = self._inst_store.load_cfg(i)
            except Exception:
                c = None
            if c is not None:
                cfgs[i] = c
        return c or self.config

    def _cfg(self, key: str, default=None, inst: str | None = None):
        try:
            registry = getattr(self, "global_models", None)
            if registry and key in registry.values:
                return registry.values[key]
            v = self.cfg_of(inst or "").get(key, default)
        except Exception:
            return default
        return default if v is None else v

    def mem(self, inst: str = ""):
        """取 MemoryService（惰性建、按实例缓存）。

        **记忆组跨实例共享的落点在这里**：会话若在某个记忆组里，一律用该组的
        主实例（`groups.home_instance`）那份库，而不是会话自己实例的库 ——
        否则 BotA 群聊 + BotC 私聊进同一个组时，各自写各自的 memory.db，
        "共享"就成了空话。主实例已不存在（实例被删）时退回本实例，不让整个
        链路因为一个失效的主实例挂掉。

        显式传 `inst` 的（后台任务）按传入值走，不看上下文里的 umo。
        """
        if inst:
            return self._rt(inst).memory
        home = ""
        umo = _CUR_UMO.get()
        if umo:
            try:
                home = self.groups.memory_instance_of(umo)
            except Exception:
                home = ""
            if home:
                try:
                    live = set(self._inst_store.live_ids())
                except Exception:
                    live = set()
                if live and home not in live:
                    home = ""
        return self._rt(home or "").memory

    def mem_inst_of(self, umo: str) -> str:
        """某会话的记忆该落哪个实例：在组里 → 主实例，否则 → 自己的实例。"""
        inst = inst_of_umo(str(umo or ""))
        try:
            return self.groups.memory_instance_of(str(umo or "")) or inst
        except Exception:
            return inst

    # ---------------------------------------------------------- 实例运行时
    def _rt(self, inst: str = ""):
        """取某实例的运行时（懒建）。没有实例上下文时落默认实例。"""
        i = inst or _CUR_INST.get() or getattr(self, "_default_inst", "")
        table = getattr(self, "_runtimes", None)
        if table is None:
            table = self._runtimes = {}
        r = table.get(i)
        if r is None:
            r = self._make_runtime(i)
            table[i] = r
        return r

    def _migrate_proactive_state(self) -> None:
        """把旧版「全局一份 proactive/state.json」按实例拆开（一次性）。

        旧实现里四个实例的调度器共用同一个 state.json：BotA 里配的会话
        覆盖会被 BotB/BotC 的调度器一起读到，页面之间还会互相矛盾。
        现在每个实例一份，这里按 umo 前缀把旧条目分流，旧文件改名保留。
        """
        legacy = paths.PROACTIVE_DIR / "state.json"
        try:
            if not legacy.exists():
                return
            raw = json.loads(legacy.read_text(encoding="utf-8") or "{}")
        except Exception as e:
            logger.warning(f"[chatcore_neo] 主动消息旧状态读取失败，跳过迁移：{e!r}")
            return
        payloads: dict[str, dict] = {}
        for key in ("sessions", "overrides"):
            data = raw.get(key) if isinstance(raw, dict) else None
            if not isinstance(data, dict):
                continue
            for umo, val in data.items():
                inst = inst_of_umo(str(umo))
                if not inst:
                    continue
                slot = payloads.setdefault(
                    inst, {"version": 1, "sessions": {}, "overrides": {}})
                slot[key][str(umo)] = val
        written = 0
        for inst, payload in payloads.items():
            target = paths.inst_proactive_dir(inst) / "state.json"
            if target.exists():
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                tmp.replace(target)
                written += 1
            except Exception as e:
                logger.warning(f"[chatcore_neo] 主动消息状态迁移失败（{inst}）：{e!r}")
        if written:
            bak = legacy.with_name(f"state.legacy-{time.strftime('%Y%m%d-%H%M%S')}.json")
            try:
                legacy.replace(bak)
            except Exception:
                pass
            logger.info(f"[chatcore_neo] 主动消息状态已按实例拆分：{written} 个实例"
                        + f"（旧文件保留为 {bak.name}）")

    def _make_runtime(self, inst: str):
        """按实例配置装配一套子对象。

        这些对象在旧版是 `__init__` 里用**全局配置**固化出来的；实例化之后
        每个实例必须有自己的那份，否则 BotB 会跑 BotA 的注意力参数。
        """
        from types import SimpleNamespace
        cfg = self.cfg_of(inst)
        registry = getattr(self, "global_models", None)
        model_cfg = registry.overlay(cfg) if registry else cfg
        n = self._num

        def c(key, default=None):
            return self._cfg(key, default, inst=inst)

        idir = paths.inst_root(inst)
        cpath = idir / "characters.json"
        if not cpath.exists():
            # 只有默认实例继承旧全局名册（它的外号是历史资产）；
            # 其它实例从空白起，由 seed_characters 按自己的人格补。
            try:
                import shutil as _sh
                if inst == getattr(self, "_default_inst", "") \
                        and paths.CHARACTERS_JSON.exists():
                    idir.mkdir(parents=True, exist_ok=True)
                    _sh.copy2(paths.CHARACTERS_JSON, cpath)
            except Exception:
                pass
        chars = CharacterStore(cpath)

        id_ = interject_settings()
        interject = InterjectStore(
            overrides_path=paths.inst_interject_dir(inst) / "overrides.json",
            defaults=id_,
            scope=lambda umo, _i=inst: inst_of_umo(umo) == _i,
        )
        attention = AttentionManager(
            bubble_base=float(id_.get("bubble_base", 0.03)),
            active_cap=float(id_.get("active_cap", 0.30)),
            decay_minutes=float(id_.get("decay_minutes", 3.0)),
            hard_trigger_boost=float(id_.get("hard_trigger_boost", 0.10)),
            cool_down_seconds=float(id_.get("cool_down_seconds", 20.0)),
            no_action_backoff=float(id_.get("no_action_backoff", 0.5)),
            backoff_floor=float(id_.get("backoff_floor", 0.25)),
            followup_boost=float(id_.get("followup_boost", 0.15)),
            others_window_seconds=float(id_.get("others_window_seconds", 60.0)),
            others_density_threshold=int(id_.get("others_density_threshold", 6)),
        )
        interject.sync_attention(attention)
        # 主动消息是**独立功能**（不再读实例配置里的 enable_proactive /
        # proactive_*）：默认参数来自 proactive/settings.json，状态落
        # instances/<inst>/proactive/state.json —— 每实例一份，否则 BotA
        # 的会话覆盖会被 BotB/BotC 的调度器一起读到（用户 2026-10-30 报的问题）。
        pd = proactive_settings()
        scheduler = ProactiveScheduler(
            enabled=True,                      # 功能级：没有"实例级总开关"了
            min_interval_min=int(pd.get("min_interval", 45)),
            idle_threshold_min=int(pd.get("idle_minutes", 90)),
            quiet_hours=str(pd.get("quiet_hours", "") or ""),
            silent_max=int(pd.get("silent_max", 2)),
            state_path=paths.inst_proactive_dir(inst) / "state.json",
            known=self._session_known,
        )
        # 每个实例只管自己前缀下的会话；人格/记忆组按 umo 自动归实例。
        scheduler.set_scope(lambda umo, _i=inst: inst_of_umo(umo) == _i)
        # 每个实例共享 60s TTL 的 AstrBot 会话存活集缓存：避免 5 个实例
        # 每次 tick 强刷撞库（同时 _refresh_alive 仅拉元数据不拉历史正文）。
        scheduler.set_pre_tick(lambda: self._refresh_alive(force=False))

        memory = build_memory(self.context, model_cfg, inst=inst)
        if registry:
            registry.bind_cache(memory.embedder)
        return SimpleNamespace(
            inst=inst,
            cfg=cfg,
            memory=memory,
            interject=interject,
            attention=attention,
            judge=Judge(self.context, model_cfg),
            segmenter=SegmentAgent(self.context, cfg,
                                   prompts_store=self._segment_prompts),
            poke=PokeHandler(
                enabled=bool(c("poke_enabled", True)),
                probability=float(c("poke_probability", 1.0) or 0.0),
                cooldown=float(c("poke_cool_down_seconds", 60.0) or 0.0),
                only_self=bool(c("poke_only_self", True)),
                reply_mode=str(c("poke_reply_mode", "llm") or "llm"),
                text=str(c("poke_text", "别戳我啦~") or "")),
            merge=MergeGate(
                enabled=bool(c("merge_pending_messages", True)),
                window=float(c("merge_window_seconds", 8.0) or 8.0),
                notice=str(c("merge_notice", "") or "")),
            tts=TTS(self.context,
                    provider_id=str(c("tts_provider", "") or ""),
                    enabled=bool(c("enable_tts", False)),
                    only_private=bool(c("tts_only_private", True)),
                    max_chars=int(c("tts_max_chars", 200) or 200)),
            impressions=ImpressionSummarizer(
                self.context, model_cfg, self.state,
                threshold=int(c("impression_threshold", 10) or 10)),
            characters=chars,
            char_matcher=CharacterMatcher(chars, self.personas.all()),
            scheduler=scheduler,
        )

    @property
    def interject(self):
        return self._rt().interject

    @property
    def attention(self):
        return self._rt().attention

    @property
    def judge(self):
        return self._rt().judge

    @property
    def segmenter(self):
        return self._rt().segmenter

    @property
    def poke(self):
        return self._rt().poke

    @property
    def merge(self):
        return self._rt().merge

    @property
    def tts(self):
        return self._rt().tts

    @property
    def impressions(self):
        return self._rt().impressions

    @property
    def scheduler(self):
        return self._rt().scheduler

    @property
    def characters(self):
        return self._rt().characters

    @property
    def char_matcher(self):
        return self._rt().char_matcher

    def set_inst(self, umo: str) -> str:
        """把「当前实例」和「当前会话」压进 contextvar；返回实例 id。

        会话那条也要压：记忆组跨实例时 `mem()` 需要知道 umo 才能把记忆路由到
        组的主实例，光有实例 id 是推不出来的。
        """
        i = inst_of_umo(umo)
        if i:
            _CUR_INST.set(i)
        if umo:
            _CUR_UMO.set(str(umo))
        return i

    def use_inst(self, inst: str = "", umo: str = ""):
        """临时把上下文切到某实例（WebAPI 用）。返回 token，配 end_inst 复位。

        `umo` 可选：传了就连会话一起切（记忆组路由需要）；不传则清空当前
        umo —— 否则上一条消息的组会把这次 API 调用的记忆路由带歪。
        """
        token = _CUR_INST.set(inst or getattr(self, "_default_inst", ""))
        _CUR_UMO.set(str(umo or ""))
        return token

    def end_inst(self, token) -> None:
        try:
            _CUR_INST.reset(token)
        except Exception:
            pass

    # ---------------------------------------------------------- 角色名识别

    def seed_characters(self) -> int:
        """首次运行补齐角色库键位（人格名 + 默认名册），不覆盖已有外号。

        每个实例一份 `characters.json`，各自补自己的名册（只补已授权人格）。
        """
        inst = _CUR_INST.get() or self._default_inst
        if inst in self._char_seeded:
            return 0
        try:
            docs = self.personas.all()
            if inst:
                docs = self._persona_pool.available_docs(inst, docs)
            names = [d.display_name for d in docs if d.display_name]
            added = self.characters.ensure([*names, *DEFAULT_CHARACTERS])
            self._char_seeded.add(inst)
            if added:
                logger.info(f"[chatcore_neo] 角色库已补齐 {added} 个角色键位（{inst}）")
            self.char_matcher.reload(self.personas.all())
            return added
        except Exception as e:
            logger.warning(f"[chatcore_neo] 角色库初始化失败: {e!r}")
            return 0

    def reload_characters(self) -> None:
        """重读角色库与索引（改完外号、换完人格数据后调用，全实例生效）。"""
        for rt in (getattr(self, "_runtimes", {}) or {}).values():
            try:
                rt.char_matcher.reload(self.personas.all())
            except Exception:
                pass

    def _character_block(self, msg: str, doc: PersonaDoc | None) -> str:
        """本轮消息命中的角色卡片正文；没命中返回空串。"""
        if not bool(self._cfg("char_mention_enabled", True)):
            return ""
        if not str(msg or "").strip():
            return ""
        self.seed_characters()
        try:
            return self.char_matcher.render_block(
                msg, doc=doc,
                min_len=int(self._num(self._cfg("char_mention_min_len"), 2) or 2),
                max_hits=int(self._num(self._cfg("char_mention_max_hits"), 3) or 3),
                brief_chars=int(self._num(self._cfg("char_mention_brief_chars"), 60) or 60),
                max_chars=int(self._num(self._cfg("char_mention_max_chars"), 240) or 240))
        except Exception as e:
            logger.warning(f"[chatcore_neo] 角色名识别失败: {e!r}")
            return ""

    # ---------------------------------------------------------- 多人格同台

    def _costar_inst(self, umo: str = "", inst: str = "") -> str:
        i = str(inst or "").strip()
        if not i and umo:
            i = inst_of_umo(umo)
        return i

    def _costar_max(self, umo: str = "", inst: str = "") -> int:
        """同台副人格上限（配置 `costar_max`，钳到 [0, 8]）。"""
        try:
            n = int(self._cfg("costar_max", 3,
                              inst=self._costar_inst(umo, inst)) or 0)
        except (TypeError, ValueError):
            n = 3
        return max(0, min(n, 8))

    def _costar_on(self, umo: str = "", inst: str = "") -> bool:
        return bool(self._cfg("costar_enabled", True,
                              inst=self._costar_inst(umo, inst)))

    def _pname(self, pid: str) -> str:
        d = self.personas.get(str(pid))
        return d.display_name if d is not None else str(pid)

    def _costar_mode_ok(self, umo: str, is_private: bool) -> bool:
        """本会话当前是否剧情模式（同台的可启用/生效条件）。"""
        try:
            eff_mode, _ = self._resolve_session_params(umo, is_private)
        except Exception:
            return False
        return eff_mode == MODE_NARRATIVE

    def _costars_for(self, umo: str) -> list[str]:
        """当前会话的副人格 id 列表（只读本会话配置，不再从记忆组继承）。"""
        try:
            return list(self.costars.cast_of(umo) or [])
        except Exception:
            return []

    def _set_costars(self, umo: str, pids) -> list[str]:
        """写入副人格。**只写本会话**（2026-11-30 起不再是整组同步）。

        组里的副人格留作「新成员种子」（见 `apply_group_to_session`），
        老会话想统一成组里那套，去「记忆组」页点一下保存副人格即可。
        """
        clean: list[str] = []
        for p in (pids or []):
            s = str(p).strip()
            if s and s not in clean:
                clean.append(s)
        return self.costars.set(umo, clean)

    def _platform_client(self, inst: str):
        """按实例 id 取平台客户端（aiocqhttp 的 CQHttp），拿不到返回 None。"""
        try:
            for p in self.context.platform_manager.get_insts():
                meta = getattr(p, "metadata", None)
                if getattr(meta, "id", "") != inst:
                    continue
                if hasattr(p, "get_client"):
                    return p.get_client()
        except Exception:
            pass
        return None

    def _qq_syncer(self) -> QQProfileSyncer:
        syncer = getattr(self, "qq_profile", None)
        if syncer is None:
            syncer = QQProfileSyncer(self)
            self.qq_profile = syncer
        return syncer

    async def _set_group_card(self, umo: str, doc, bot=None) -> str:
        """（原群名片对齐入口已改为同步 QQ 账号昵称与头像）。"""
        try:
            if doc is None:
                return "skip:无人格"
            inst = inst_of_umo(umo) if umo else getattr(self, "_default_inst", "")
            res = await self._qq_syncer().sync_instance(inst, doc, bot=bot)
            return str(res.get("status") or "skip")
        except Exception as e:
            return f"fail:{e!r}"

    async def sync_group_cards(self, group: str = "",
                               umos: list[str] | None = None) -> dict:
        """（原批量群名片对齐入口已改为同步对应实例的 QQ 昵称与头像）。"""
        syncer = self._qq_syncer()
        if not group and umos is None:
            return await syncer.sync_all_instances(force=True)

        targets_by_inst: dict[str, Any] = {}
        if group:
            meta = self.groups.meta(group)
            insts = [str(meta.get("instance") or "").strip()]
            insts += [str(i).strip() for i in (meta.get("instances") or [])]
            insts = [i for i in dict.fromkeys(insts) if i]
            for u in self.groups.members(group):
                iid = inst_of_umo(u)
                if iid and iid not in targets_by_inst:
                    doc = self._persona_for(u)
                    if doc is not None:
                        targets_by_inst[iid] = doc
            for iid in insts:
                if iid not in targets_by_inst:
                    pid = str(self._cfg("persona_current", "", inst=iid) or "").strip()
                    doc = self.personas.resolve(pid) if pid else None
                    if doc is not None:
                        targets_by_inst[iid] = doc
        else:
            for u in (umos or []):
                us = str(u).strip()
                if not us:
                    continue
                iid = inst_of_umo(us)
                if iid and iid not in targets_by_inst:
                    doc = self._persona_for(us)
                    if doc is not None:
                        targets_by_inst[iid] = doc

        ok = fail = skip = 0
        details = []
        fail_insts: list[str] = []
        reasons: dict[str, int] = {}
        for iid, doc in targets_by_inst.items():
            res = await syncer.sync_instance(iid, doc, force=True)
            details.append(res)
            st = str(res.get("status") or "")
            if st == "ok":
                ok += 1
            elif st.startswith("fail:"):
                fail += 1
                fail_insts.append(iid)
                k = st[5:]
                reasons[k] = reasons.get(k, 0) + 1
            else:
                skip += 1
                reasons[st] = reasons.get(st, 0) + 1
        return {"total": len(targets_by_inst), "ok": ok, "failed": fail,
                "skipped": skip, "reasons": reasons,
                "fail_insts": fail_insts, "details": details}

    # ------------------------------------------------------------------ 切换人格上下文隔离
    def _conv_mgr(self):
        ctx = getattr(self, "context", None)
        return getattr(ctx, "conversation_manager", None) if ctx is not None else None

    def _conv_lock(self, umo: str) -> asyncio.Lock:
        locks = getattr(self, "_conv_locks", None)
        if locks is None:
            locks = self._conv_locks = {}
        lk = locks.get(umo)
        if lk is None:
            lk = asyncio.Lock()
            locks[umo] = lk
        return lk

    def _ensure_filter_retry_hook(self) -> bool:
        """确认「content_filter 摘除重试 + 正文内联工具调用守卫」钩子已装好。"""
        ok = getattr(self, "_filter_retry_ok", None)
        if not ok:
            ok = install_cross_session_filter_retry()
            self._filter_retry_ok = ok
            if ok:
                logger.info(
                    "[chatcore_neo] 跨会话近况：content_filter 摘除重试钩子已就绪"
                    "（v5 内联工具调用守卫生效）"
                )
        return bool(ok)

    def _ensure_send_side_strip(self) -> bool:
        """确认「发送时剥离思考」的钩子已装好，返回是否可用。

        钩子装在 `ProviderOpenAIOfficial._finally_convert_payload`，把历史
        think 分块的**正文**清空后再交给框架收尾 —— 上游拿到的
        `reasoning_content` 是空串，而 `req.contexts` 与落库历史一字不动。

        Returns:
            bool: True = 发送侧接管；False = 装不上，调用方须退回请求侧剥离
            （那条路会被 `_save_to_history` 反噬，把库里的 think 删掉）。
        """
        ok = getattr(self, "_send_strip_ok", None)
        if ok is None:
            ok = install_send_side_strip()
            self._send_strip_ok = ok
            if ok:
                logger.info("[chatcore_neo] 思考块：发送时剥离"
                            "（库里保留、不回灌上游）")
            else:
                logger.warning("[chatcore_neo] 思考块发送侧剥离装不上，退回"
                               "请求侧剥离（库里的思考会被本轮落库覆盖删掉）")
        return bool(ok)

    async def _prune_saved_reasoning(self, umo: str) -> int:
        """把**刚落库**的 assistant 思考块删掉，返回删掉的字符数（默认关）。

        这是**可选**的留档策略，不是污染对策：

        * 污染对策是发送侧的 `strip_history_reasoning`（`on_llm_request` ②.6 →
          `core.history_hygiene.install_send_side_strip`）—— 历史里的 think
          正文在**provider 组 payload 的最后一跳**被清空，`reasoning_content`
          是空串，所以库里有 think 也不会回灌给模型；
        * 这一层只是"连库也不留"。适合"历史越大越慢、或不想让内部独白
          出现在管理页"的场景；
        * 代价是**丢掉模型当时的内心独白**——排查"它为什么这么说"时，
          这是最直接的一条线索（2026-11-20 凌晨正是靠它找到记忆污染源）。

        所以默认 `False`。打开时只在**本轮确实存了 think** 时写一次库。
        """
        cm = self._conv_mgr()
        if cm is None:
            return 0
        cid = await cm.get_curr_conversation_id(umo)
        if not cid:
            return 0
        conv = await cm.get_conversation(umo, cid)
        if conv is None:
            return 0
        raw = getattr(conv, "history", None)
        if not raw:
            return 0
        try:
            history = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return 0
        if not isinstance(history, list):
            return 0
        new, removed = strip_reasoning(history)
        if removed <= 0 and len(new) == len(history):
            return 0
        async with self._conv_lock(umo):
            await cm.update_conversation(umo, cid, history=new,
                                         token_usage=None)
        if removed > 0:
            self._stats["reasoning_pruned"] = int(
                self._stats.get("reasoning_pruned", 0)) + removed
            logger.info(f"[chatcore_neo] 已从落盘历史删掉思考块 {removed} 字符"
                        f"　umo={umo!r}")
        return removed

    def _switch_context_mode(self, umo: str = "") -> str:
        inst = inst_of_umo(umo) if umo else ""
        mode = str(self._cfg("persona_switch_context_mode", "per_persona",
                              inst=inst) or "per_persona").strip().lower()
        return mode if mode in ("per_persona", "always_new", "keep") else "per_persona"

    async def _conv_exists(self, conv_mgr, umo: str, cid: str) -> bool:
        if not cid:
            return False
        try:
            conv = await conv_mgr.get_conversation(umo, cid)
        except Exception:
            return False
        if conv is None:
            return False
        owner = str(getattr(conv, "user_id", "") or "")
        return (not owner) or owner == umo

    def _sync_session_persona_context_bg(self, umo: str, *,
                                         new_pid: str = "",
                                         event: AstrMessageEvent | None = None,
                                         allow_silent_bind: bool = True) -> None:
        """在后台任务里同步对话上下文（给同步方法 / 工具兼容用）。"""
        coro = self._sync_session_persona_context(
            umo, new_pid=new_pid, event=event,
            allow_silent_bind=allow_silent_bind)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        self._spawn(coro)

    async def _sync_session_persona_context(
        self,
        umo: str,
        *,
        new_pid: str = "",
        event: AstrMessageEvent | None = None,
        allow_silent_bind: bool = True,
    ) -> dict[str, Any]:
        """按当前人格把 AstrBot 对话（cid）与插件侧会话流水对齐。

        触发点覆盖两类：
          1. 显式切换入口（`/persona`、`persona_switch`、WebUI 会话设置/记忆组/默认人格）；
          2. `on_waiting_llm_request` 管道前兜底（捕获授权剥夺回退、磁盘直改等隐式变化）。

        返回 `{"changed": bool, "mode": str, "action": str, "cid": str, "from": str, "to": str}`。
        """
        if not umo:
            return {"changed": False, "action": "noop"}
        conv_mgr = self._conv_mgr()
        if not new_pid:
            doc = self._persona_for(umo)
            new_pid = doc.id if doc is not None else ""
        if not new_pid:
            return {"changed": False, "action": "no_persona"}

        mode = self._switch_context_mode(umo)
        convs_map = getattr(self, "_session_convs", None)
        if convs_map is None:
            convs_map = self.state.session_convs
            self._session_convs = convs_map

        async with self._conv_lock(umo):
            raw = convs_map.get(umo)
            rec = dict(raw) if isinstance(raw, dict) else {}
            by_persona = dict(rec.get("convs") or {}) if isinstance(rec.get("convs"), dict) else {}
            last_pid = str(rec.get("last") or "").strip()

            curr_cid = ""
            if conv_mgr is not None:
                try:
                    curr_cid = str(await conv_mgr.get_curr_conversation_id(umo) or "")
                except Exception:
                    curr_cid = ""

            # 首次纳入追踪（老会话升级）：只把当前人格与当前对话静默绑定，
            # 绝不新建/清掉用户原本的上下文。
            if not last_pid and allow_silent_bind:
                if curr_cid:
                    by_persona[new_pid] = curr_cid
                convs_map.set(umo, {"last": new_pid, "convs": by_persona})
                return {"changed": False, "mode": mode, "action": "init_bind",
                        "cid": curr_cid, "from": "", "to": new_pid}

            # 人格没变：若用户刚用 /new 或 WebChat 切了新 cid，顺手同步当前绑定的 cid
            if last_pid == new_pid:
                if curr_cid and by_persona.get(new_pid) != curr_cid:
                    by_persona[new_pid] = curr_cid
                    convs_map.set(umo, {"last": new_pid, "convs": by_persona})
                return {"changed": False, "mode": mode, "action": "same",
                        "cid": curr_cid, "from": last_pid, "to": new_pid}

            # 确实发生了人格切换：先记录旧人格当前正在用的 cid（便于以后切回）
            if last_pid and curr_cid:
                by_persona[last_pid] = curr_cid

            # 切换后立刻清理「群聊近期发言流水」与框架内置群上下文缓冲，
            # 避免群友刚才对着旧人格说的话继续留在新人格眼前。
            if mode != "keep":
                try:
                    self._live.pop(umo, None)
                except Exception:
                    pass
                try:
                    self.merge.cancel(umo)
                except Exception:
                    pass
                if event is not None:
                    try:
                        event.set_extra("_clean_group_context_session", True)
                        event.set_extra("_ccn_persona_switch_clean", True)
                    except Exception:
                        pass
                # 干净对话模式（per_persona / always_new）切入新/独立历史后，
                # 没必要在动态段里强行提起旧角色名字；只有在共享历史（keep）
                # 或切回旧人格已有历史时保留切换提醒，防止惯性串台。
                # （per_persona 新建时清空 notice；切回老 cid 时保留 notice 提示角色回归）

            action = "keep"
            target_cid = curr_cid
            if mode == "keep" or conv_mgr is None:
                pass
            elif mode == "always_new":
                plat = umo.split(":", 1)[0] or None
                try:
                    target_cid = str(await conv_mgr.new_conversation(
                        umo, platform_id=plat, persona_id=None) or "")
                    action = "new"
                    if target_cid:
                        by_persona[new_pid] = target_cid
                    self._persona_switch_notice.pop(umo, None)
                except Exception as e:
                    logger.warning(
                        f"[chatcore_neo] 切换人格新建对话失败 umo={umo!r}: {e!r}")
            else:
                # per_persona：若新人格已有专属对话且仍存在于 DB，则切回；否则新建空白对话
                saved_cid = str(by_persona.get(new_pid) or "")
                reused = False
                if saved_cid and saved_cid != curr_cid and await self._conv_exists(
                        conv_mgr, umo, saved_cid):
                    try:
                        await conv_mgr.switch_conversation(umo, saved_cid)
                        target_cid = saved_cid
                        action = "switch"
                        reused = True
                    except Exception as e:
                        logger.warning(
                            f"[chatcore_neo] 切换人格切回对话失败 umo={umo!r} "
                            f"cid={saved_cid!r}: {e!r}")
                elif saved_cid and saved_cid == curr_cid and await self._conv_exists(
                        conv_mgr, umo, saved_cid):
                    target_cid = saved_cid
                    action = "reuse_curr"
                    reused = True
                if not reused:
                    plat = umo.split(":", 1)[0] or None
                    try:
                        target_cid = str(await conv_mgr.new_conversation(
                            umo, platform_id=plat, persona_id=None) or "")
                        action = "new"
                        if target_cid:
                            by_persona[new_pid] = target_cid
                        self._persona_switch_notice.pop(umo, None)
                    except Exception as e:
                        logger.warning(
                            f"[chatcore_neo] 切换人格新建对话失败 umo={umo!r}: {e!r}")

            convs_map.set(umo, {"last": new_pid, "convs": by_persona})
            logger.info(f"[chatcore_neo] 会话人格上下文同步 umo={umo!r} "
                        f"{last_pid!r}→{new_pid!r} mode={mode} action={action} "
                        f"cid={(target_cid or '')[:8]!r}")
            return {"changed": True, "mode": mode, "action": action,
                    "cid": target_cid, "from": last_pid, "to": new_pid}

    async def sync_instance_persona_contexts(self, inst: str, *,
                                             notice: str = "") -> int:
        """实例默认人格变更时，对齐该实例下所有已知会话的上下文。"""
        inst = str(inst or "").strip()
        if not inst:
            return 0
        umos: set[str] = set()
        prefix = inst + ":"
        for u in list(getattr(self, "_session_convs", {}) or {}):
            if str(u).startswith(prefix):
                umos.add(str(u))
        for u in list(getattr(self, "_session_persona", {}) or {}):
            if str(u).startswith(prefix):
                umos.add(str(u))
        for dirname in self.state.sessions():
            if dirname.startswith(inst + "_") and dirname.count("_") >= 2:
                # 若已在 session_convs/session_persona 中上面已覆盖；
                # 没有记录的新会话等它下次说话时 on_waiting_llm_persona_sync 会兜底
                pass
        changed = 0
        for u in sorted(umos):
            try:
                if notice and not str(self._session_persona.get(u) or "").strip():
                    self._persona_switch_notice[u] = notice
                r = await self._sync_session_persona_context(u)
                if r.get("changed"):
                    changed += 1
            except Exception:
                pass
        return changed

    @filter.on_waiting_llm_request(priority=95)
    async def on_waiting_llm_persona_sync(self, event: AstrMessageEvent):
        """在 build_main_agent 读取 req.contexts 之前兜底对齐对话上下文。

        无论人格是如何变化的（授权被撤回、磁盘配置修改、或任意外部路径），
        只要到了即将拉取历史前，就保证当前对话 cid 与当前人格匹配。
        """
        if not self._cfg("enabled", True):
            return
        if compat.should_skip_side_effects(event):
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        try:
            self.set_inst(umo)
        except Exception:
            pass
        try:
            doc = self._persona_for(umo)
            if doc is not None:
                await self._sync_session_persona_context(
                    umo, new_pid=doc.id, event=event)
        except Exception as e:
            logger.warning(f"[chatcore_neo] LLM 前人格上下文对齐失败: {e!r}")

    def apply_group_to_session(self, umo: str, *,
                               sync_context: bool = True) -> None:
        """记忆组已改为仅共享长期记忆，不再向会话统一下发人格或副人格。"""
        return None

    def _costar_docs(self, umo: str,
                     main_doc: PersonaDoc | None) -> list[PersonaDoc]:
        """当前会话的副人格文档；解析失败 / 重复 / 未授权给本实例的自动忽略。"""
        out: list[PersonaDoc] = []
        for pid in self._costars_for(umo):
            if main_doc is not None and pid == main_doc.id:
                continue
            d = self.personas.get(pid)
            if d is not None and self._persona_ok(umo, d):
                out.append(d)
        return out

    def _costar_block(self, umo: str, main_doc: PersonaDoc | None, *,
                      is_private: bool, msg_mode: int,
                      docs: list[PersonaDoc] | None = None,
                      tier: str = "",
                      nsfw_enabled: bool = False,
                      costar_states: dict[str, Any] | None = None,
                      costar_memories: dict[str, list[str]] | None = None,
                      costar_impressions: dict[str, str] | None = None) -> str:
        """本轮要注入的同台块（temp 动态段）；不满足条件返回空串。"""
        if not self._costar_on(umo=umo):
            return ""
        if docs is None:
            docs = self._costar_docs(umo, main_doc)
        if not docs or main_doc is None:
            return ""
        try:
            return build_costar_block(
                main_doc, docs, msg_mode=msg_mode, is_private=is_private,
                tier=tier, nsfw_enabled=nsfw_enabled,
                costar_states=costar_states,
                costar_memories=costar_memories,
                costar_impressions=costar_impressions)
        except Exception as e:
            logger.warning(f"[chatcore_neo] 同台装配失败: {e!r}")
            return ""

    def _speaker_doc_map(self, umo: str, is_private: bool) -> dict[str, PersonaDoc]:
        """多人格同台生效时，显示名 → PersonaDoc 映射（含主角与副人格）。"""
        if not self._costar_on(umo=umo):
            return {}
        try:
            if not self._costar_mode_ok(umo, is_private):
                return {}
            doc = self._persona_for(umo)
            if doc is None:
                return {}
            docs = self._costar_docs(umo, doc)
            if not docs:
                return {}
            out: dict[str, PersonaDoc] = {}
            for d in [doc, *docs]:
                nm = str(getattr(d, "display_name", "") or "").strip()
                if nm and nm not in out:
                    out[nm] = d
            return out
        except Exception:
            return {}

    def _speaker_names(self, umo: str, is_private: bool) -> list:
        """多人格同台生效时，模型可能写在段尾/段首的**角色名前缀**集合。

        输出层据此把名牌归位到它自己那段的开头
        （见 `core/output.py:normalize_speaker_segments`）。

        闸门与注入侧完全一致（`on_llm_request` → `_costar_block`）：
        **剧情模式 + 本会话确有副人格**。否则返回空列表 = 不做任何处理
        —— 没开同台时模型不会写【角色名】，正文里的方括号不能被当名牌切。
        """
        return list(self._speaker_doc_map(umo, is_private).keys())

    def _costar_resolve(self, names) -> tuple[list[PersonaDoc], list[str]]:
        """名字列表 → (命中文档, 未命中名字)。去重、保序。"""
        ok: list[PersonaDoc] = []
        bad: list[str] = []
        seen: set[str] = set()
        for raw in names or []:
            name = str(raw or "").strip()
            if not name:
                continue
            d = self.personas.resolve(name)
            if d is None:
                bad.append(name)
                continue
            if d.id not in seen:
                seen.add(d.id)
                ok.append(d)
        return ok, bad

    @staticmethod
    def _costar_mode_hint() -> str:
        return ("多人格同台仅在**剧情模式**下可用：先用 /ccn mode bracket 切到括号描写，"
                "或在 WebUI「会话设置」把本会话设为剧情向，再试。")

    def _costar_view(self, umo: str, doc: PersonaDoc | None, *,
                     mode_ok: bool = False, cap: int = 0) -> str:
        docs = self._costar_docs(umo, doc)
        on = self._costar_on(umo=umo)
        cap = cap or self._costar_max(umo=umo)
        lines = [f"🎭 多人格同台（{len(docs)}/{cap}"
                 + ("，已关闭" if not on else "") + "）",
                 f"主角：{doc.display_name if doc else '（无）'}"]
        lines.append("登场：" + ("、".join(
            f"{d.display_name}（{d.id}）" for d in docs) if docs else "（无）"))
        status = (
            "未生效（当前实例已关闭多人格同台）" if (docs and not on)
            else "生效中（剧情模式）" if (docs and mode_ok)
            else "未生效（本会话不是剧情模式）" if docs
            else "未开启"
        )
        lines.append("状态：" + status)
        lines.append("用法：/cast [list|add|rm|set|clear] <角色名...>；"
                     "别名：/cast join <名>、/cast leave <名>")
        return "\n".join(lines)

    def _handle_costar_command(self, umo: str, sub: str, args: list[str],
                               *, is_private: bool) -> str:
        """`/persona cast|join|leave` 的落点，返回要给用户看的文本。"""
        doc = self._persona_for(umo)
        # 全局开关只管「注入」，不影响查看/清理；添加时单独把关。
        mode_ok = self._costar_mode_ok(umo, is_private)
        on = self._costar_on(umo=umo)
        cap = self._costar_max(umo=umo)

        if sub in ("join", "leave"):
            action, names = ("add" if sub == "join" else "rm"), list(args)
        else:
            names = [str(a) for a in args]
            if names and names[0].lower() in (
                    "add", "rm", "remove", "del", "set", "clear", "list", "ls"):
                action = names.pop(0).lower()
            else:
                action = "add" if names else "list"
        action = {"remove": "rm", "del": "rm", "ls": "list"}.get(action, action)

        if action == "list":
            return self._costar_view(umo, doc, mode_ok=mode_ok, cap=cap)
        if action == "clear":
            had = self._costars_for(umo)
            if not had:
                return "当前会话没有开启多人格同台。"
            self._set_costars(umo, [])
            return "已关闭多人格同台。\n" + "\n".join(
                f"「{self._pname(p)}」已离开会话" for p in had)
        if action in ("add", "set") and not on:
            return "当前实例未开启多人格同台（请在 WebUI 配置页开启 costar_enabled）。"
        if action in ("add", "set") and not mode_ok:
            return self._costar_mode_hint()
        if not names:
            return "用法：/cast [add|rm|set|clear] <角色名...>"

        docs, bad = self._costar_resolve(names)
        lines: list[str] = []
        if bad:
            lines.append("没找到这些角色：" + "、".join(bad))
        ids: list[str] = []
        skipped: list[str] = []
        denied: list[str] = []
        for d in docs:
            if action != "rm" and doc is not None and d.id == doc.id:
                skipped.append(d.display_name)
            elif action != "rm" and not self._persona_ok(umo, d):
                denied.append(d.display_name)
            else:
                ids.append(d.id)
        if skipped:
            lines.append("「%s」是当前主角，已跳过" % "、".join(skipped))
        if denied:
            lines.append("未授权给当前实例，已跳过：" + "、".join(denied))
        if not ids:
            if not lines:
                lines.append("没有可操作的角色。")
            return "\n".join(lines)

        cur = self.costars.cast_of(umo)
        if action == "add":
            new = list(cur)
            head: list[str] = []
            for pid in ids:
                if pid in new:
                    lines.append(f"「{self._pname(pid)}」已在会话中")
                elif cap and len(new) >= cap:
                    lines.append(f"已达上限 {cap}，未加入「{self._pname(pid)}」")
                else:
                    new.append(pid)
                    head.append(f"「{self._pname(pid)}」已加入会话")
            self._set_costars(umo, new)
            lines = head + lines
        elif action == "rm":
            removed = [p for p in cur if p in set(ids)]
            self._set_costars(umo, [p for p in cur if p not in set(ids)])
            lines = [f"「{self._pname(p)}」已离开会话" for p in removed] + lines
            if not removed:
                lines.insert(0, "这些角色本就不在会话中。")
        else:  # set
            keep = ids[:cap] if cap else list(ids)
            overflow = ids[cap:] if cap else []
            old = set(cur)
            added = [p for p in keep if p not in old]
            removed = [p for p in cur if p not in set(keep)]
            self._set_costars(umo, keep)
            lines = ([f"「{self._pname(p)}」已加入会话" for p in added]
                     + [f"「{self._pname(p)}」已离开会话" for p in removed]
                     + lines)
            if overflow:
                lines.append("已达上限 %d，未加入：%s"
                             % (cap, "、".join(self._pname(p) for p in overflow)))
        if not lines:
            lines.append("多人格同台已更新（无变化）。")
        lines.append(self._costar_view(
            umo, doc, mode_ok=self._costar_mode_ok(umo, is_private), cap=cap))
        return "\n".join(lines)

    def sync_config(self) -> dict:
        """把配置热同步到**每个实例**的子对象（WebUI 保存配置后调用）。

        绝大多数配置项在读取时走 `self._cfg()` 是天然实时的；只有少数在
        建 runtime 时被固化为子对象参数，这里逐个实例原地更新。
        """
        from .core.proactive import parse_quiet_hours
        applied: list[str] = []
        ids = list((getattr(self, "_inst_cfgs", {}) or {}).keys()) \
            or [self._default_inst]
        for iid in ids:
            try:
                rt = self._rt(iid)
            except Exception:
                continue

            def c(key, default=None, _i=iid):
                return self._cfg(key, default, inst=_i)

            n = self._num
            f = float
            try:
                id_ = interject_settings()
                rt.interject.update_defaults(id_)
                rt.interject.sync_attention(rt.attention)
                applied.append(f"{iid}:interject")
                applied.append(f"{iid}:attention")
            except Exception:
                pass
            try:
                p = rt.poke
                p.enabled = bool(c("poke_enabled", True))
                p.probability = max(0.0, min(f(n(c("poke_probability"), 1.0)), 1.0))
                p.cooldown = max(0.0, f(n(c("poke_cool_down_seconds"), 60.0)))
                p.only_self = bool(c("poke_only_self", True))
                p.reply_mode = str(c("poke_reply_mode", "llm") or "llm").strip().lower()
                p.text = str(c("poke_text", "别戳我啦~") or "")
                applied.append(f"{iid}:poke")
            except Exception:
                pass
            try:
                m = rt.merge
                m.enabled = bool(c("merge_pending_messages", True))
                m.window = max(0.5, f(n(c("merge_window_seconds"), 8.0)))
                m.notice = str(c("merge_notice", "") or "")
                applied.append(f"{iid}:merge")
            except Exception:
                pass
            try:
                t = rt.tts
                t.enabled = bool(c("enable_tts", False))
                t.only_private = bool(c("tts_only_private", True))
                t.max_chars = max(1, int(n(c("tts_max_chars"), 200)))
                pid = str(c("tts_provider", "") or "").strip()
                if pid != t.provider_id:
                    t.provider_id = pid
                    t._provider = None      # 换 provider 必须清缓存
                applied.append(f"{iid}:tts")
            except Exception:
                pass
            try:
                # 主动消息的默认参数是**功能级**的（proactive/settings.json），
                # 不再来自实例配置；这里只把最新值推给每条实例循环。
                pd = proactive_settings()
                s = rt.scheduler
                s.min_interval = max(1, int(pd.get("min_interval", 45))) * 60
                s.idle_threshold = max(1, int(pd.get("idle_minutes", 90))) * 60
                s.quiet = parse_quiet_hours(str(pd.get("quiet_hours", "") or ""))
                s.silent_max = max(0, int(pd.get("silent_max", 2)))
                s.apply_enabled(True)
                applied.append(f"{iid}:scheduler")
            except Exception:
                pass
            try:
                rt.impressions.threshold = max(
                    1, int(n(c("impression_threshold"), 10)))
                applied.append(f"{iid}:impression")
            except Exception:
                pass
        try:
            self._inst_store.invalidate()
            applied.append("privilege")
        except Exception:
            pass
        return {"synced": applied}

    def _persona_ok(self, umo: str, doc) -> bool:
        """该人格是否已授权给 umo 所属实例（无池/无实例时放行）。"""
        inst = inst_of_umo(umo)
        pool = getattr(self, "_persona_pool", None)
        if pool is None or not inst or doc is None:
            return True
        return pool.is_available(inst, getattr(doc, "id", ""))

    def _persona_denied(self, umo: str) -> str:
        inst = inst_of_umo(umo)
        pool = getattr(self, "_persona_pool", None)
        names = []
        if pool is not None and inst:
            names = [d.display_name for d in
                     pool.available_docs(inst, self.personas.all())]
        return (f"❌ 该人格不在本实例（{inst}）的授权池内。\n"
                f"可用：{'、'.join(names) if names else '（空）'}\n"
                "管理员可到 WebUI「人格分配」把人格拖到该实例。")

    def _persona_for(self, umo: str) -> PersonaDoc | None:
        inst = inst_of_umo(umo)
        pool = getattr(self, "_persona_pool", None)

        def _ok(pid: str) -> bool:
            if not pid or pid not in self.personas:
                return False
            return pool is None or not inst or pool.is_available(inst, pid)

        # ① 单会话绑定优先（保留显式单会话覆写能力）。
        sid = self._session_persona.get(umo)
        if _ok(sid):
            return self.personas.get(sid)
        if sid:
            logger.warning(
                f"[chatcore_neo] 会话 {umo} 记录的人格 {sid!r} 在实例 {inst} "
                f"未授权，按实例默认回退")
        # ② 实例人格（当前主要切换单位：每个 QQ 号对应一个统一头像与昵称）。
        #    注意：显式读取 inst 所属实例配置，不让记忆组或历史 state 压过实例设置。
        g = str(self._cfg("persona_current", "", inst=inst) or "").strip()
        if g:
            doc = self.personas.resolve(g)
            if doc is not None and _ok(doc.id):
                return doc
        # ③ 兜底：仅当实例未配置默认人格时，尝试状态历史或授权池默认
        try:
            used = [p for p in self.state.personas_in(umo) if _ok(p)]
            if len(used) == 1:
                return self.personas.get(used[0])
            if used:
                return self.personas.get(sorted(used)[0])
        except Exception:
            pass
        if pool is not None and inst:
            picked = pool.resolve_default(inst, self.personas.all(), "")
            if picked is not None:
                return picked
        docs = self.personas.all()
        return docs[0] if docs else None

    def voice_of(self, umo: str, doc: PersonaDoc | None = None) -> str:
        """当前会话生效人格的 TTS 音色；没配过（或拿不到人格）返回空串。

        空串的语义是**不发语音**（用户 2026-11-30 明确要求：人格没填音色就
        别出声，不要拿别人的音色兜底）。调用方据此决定要不要合成。
        """
        try:
            d = doc if doc is not None else self._persona_for(umo)
            pid = str(getattr(d, "id", "") or "")
            if not pid:
                return ""
            return self.persona_voices.get(pid)
        except Exception:
            return ""

    # ---------------------------------------------------------- TTS 闸门与发送
    def _tts_for(self, umo: str):
        """取该会话所属实例的 TTS 对象。

        不直接用 `self.tts`（走 contextvar）：输出阶段不一定还在同一条任务链上，
        实例漂了就会读到别人格的开关。
        """
        try:
            return self._rt(inst_of_umo(umo)).tts
        except Exception:
            return self.tts

    def _tts_gate(self, umo: str, *, is_private: bool,
                  doc: PersonaDoc | None = None) -> tuple[bool, str, str]:
        """能不能发语音 → `(ok, voice_id, 跳过原因)`。原因只用于日志。"""
        try:
            t = self._tts_for(umo)
            if not t.enabled:
                return False, "", "该实例未开启 TTS"
            if t.only_private and not is_private:
                return False, "", "tts_only_private：仅私聊发语音"
            voice = self.voice_of(umo, doc)
            if not voice:
                return False, "", "当前人格没有配 TTS 音色（人格页「TTS 音色」留空）"
            return True, voice, ""
        except Exception as e:
            return False, "", f"TTS 判定异常: {e!r}"

    @staticmethod
    def _is_scene_desc(seg: str) -> bool:
        """这一段是不是「括号描写」——剧情向里只有台词才配音。

        与 `core/output.py:split_narrative` 同源规则：括号块自成一段，
        所以段首是 `（`/`(` 的就是描写。
        """
        s = str(seg or "").lstrip()
        return bool(s) and s[0] in "（("

    async def _send_voice(self, event: AstrMessageEvent, tts: Any,
                          voice: str, text: str, umo: str) -> None:
        """合成并发送一条语音；失败只记日志，绝不影响已经发出去的文字。"""
        from astrbot.core.message.message_event_result import MessageChain
        t = (text or "").strip()
        if not t:
            return
        limit = int(getattr(tts, "max_chars", 200) or 200)
        if len(t) > limit:
            # 段级文本超长就截断合成（旧实现是整条跳过，用户以为"语音坏了"）
            logger.info(f"[chatcore_neo] TTS 文本超长截断 {len(t)}→{limit} 字"
                        f"　umo={umo!r}")
            t = t[:limit]
        try:
            rec = await tts.synthesize(t, voice_id=voice)
        except Exception as e:
            logger.warning(f"[chatcore_neo] TTS 合成异常（保持纯文字）: {e!r}"
                           f"　voice={voice!r} umo={umo!r}")
            return
        if rec is None:
            logger.warning(
                f"[chatcore_neo] TTS 合成失败（保持纯文字）"
                f"　voice={voice!r} reason={getattr(tts, 'stats', {}).get('last_error', '')!r}"
                f"　umo={umo!r}")
            return
        try:
            await event.send(MessageChain([rec]))
            logger.info(f"[chatcore_neo] TTS 已发送 {len(t)} 字 voice={voice!r}"
                        f"　umo={umo!r}")
        except Exception as e:
            logger.warning(f"[chatcore_neo] TTS 音频发送失败: {e!r}　umo={umo!r}")

    async def _emit_with_tts(self, event: AstrMessageEvent, res: Any) -> bool:
        """按「描写/台词」逐段发送，台词段紧跟自己的语音。返回是否接管了发送。

        剧情向（mode=1）：段序天然是 描写 → 台词 → 描写 → 台词…
        每发完一段台词就 await 合成、await 发送，**发完才回到循环**
        —— 这就是"下一段描写之前，上一段语音已经发出"的保证。
        纯信息模式：文字段照常逐段发完，最后整条合成一条语音。
        没有语音可发时（开关关/仅私聊/人格没音色）返回 False，把发送交回框架。
        """
        from astrbot.api.message_components import Plain
        from astrbot.core.message.message_event_result import MessageChain
        umo = event.unified_msg_origin
        is_private = event.is_private_chat()
        try:
            mode, _nsfw = self._resolve_session_params(umo, is_private)
        except Exception:
            mode = MODE_NARRATIVE if is_private else MODE_PLAIN
        narrative = (mode == MODE_NARRATIVE)
        sp_fn = getattr(self, "_speaker_doc_map", None)
        sp_map = sp_fn(umo, is_private) if callable(sp_fn) else {}
        if sp_map:
            t = self._tts_for(umo)
            if not getattr(t, "enabled", False):
                logger.debug(f"[chatcore_neo] TTS 跳过：该实例未开启 TTS　umo={umo!r}")
                return False
            if getattr(t, "only_private", False) and not is_private:
                logger.debug(f"[chatcore_neo] TTS 跳过：tts_only_private：仅私聊发语音　umo={umo!r}")
                return False
            if not any(self.voice_of(umo, d) for d in sp_map.values()):
                logger.debug(f"[chatcore_neo] TTS 跳过：同台角色均未配 TTS 音色　umo={umo!r}")
                return False
            tts = t
            cur_doc = self._persona_for(umo)
        else:
            ok, voice, reason = self._tts_gate(umo, is_private=is_private)
            if not ok:
                logger.debug(f"[chatcore_neo] TTS 跳过：{reason}　umo={umo!r}")
                return False
            tts = self._tts_for(umo)
            cur_doc = None
        _block_meta = getattr(res, "_ccn_block_meta", None)
        _groups: list[tuple[list, Any]] = []
        _pending: list = []
        _p_idx = 0
        for _c in (res.chain or []):
            if isinstance(_c, Plain):
                if (getattr(_c, "text", "") or "").strip():
                    _m = _block_meta[_p_idx] if (_block_meta and _p_idx < len(_block_meta)) else None
                    _groups.append((_pending, (_c, _m)))
                    _pending = []
                _p_idx += 1
            else:
                _pending.append(_c)
        if not _groups:
            return False
        logger.info(
            f"[chatcore_neo] TTS 分段发送 模式={'剧情向' if narrative else '纯信息'} "
            f"段数={len(_groups)}"
            + (f" 同台={len(sp_map)}人" if sp_map else f" voice={voice!r}")
            + f" umo={umo!r}")
        try:
            for i, (_lead, (_plain, _meta)) in enumerate(_groups):
                if sp_map and self._cast_stopped(event):
                    res.chain = []
                    return True
                s = str(getattr(_plain, "text", "") or "")
                comps = list(_lead) + [Plain(s)]
                await event.send(MessageChain(comps))
                if narrative and _meta is not None:
                    # 块级精确归属：动作跳过；有明确说话人（或单人）用纯台词配音
                    if _meta.kind == "speech":
                        if sp_map:
                            seg_doc = sp_map.get(_meta.speaker) if _meta.speaker else None
                            seg_voice = self.voice_of(umo, seg_doc) if seg_doc is not None else ""
                        else:
                            seg_voice = voice
                        if seg_voice and _meta.tts_text.strip():
                            await self._send_voice(event, tts, seg_voice, _meta.tts_text.strip(), umo)
                    continue
                if sp_map:
                    spk_name, tts_body = strip_leading_speaker(s, sp_map.keys())
                    if spk_name and spk_name in sp_map:
                        cur_doc = sp_map[spk_name]
                    seg_voice = self.voice_of(umo, cur_doc)
                else:
                    tts_body = s
                    seg_voice = voice
                if narrative and not self._is_scene_desc(tts_body) and seg_voice:
                    await self._send_voice(event, tts, seg_voice, tts_body, umo)
            if not narrative:
                segs = [str(getattr(_p, "text", "") or "") for _, (_p, _) in _groups]
                if sp_map:
                    bodies = [strip_leading_speaker(s, sp_map.keys())[1] for s in segs]
                    nv = self.voice_of(umo, cur_doc)
                    if nv:
                        await self._send_voice(event, tts, nv, "".join(bodies), umo)
                else:
                    await self._send_voice(event, tts, voice, "".join(segs), umo)
        except Exception as e:
            # 半路出错也要把链清空，否则框架会把整条再发一遍（重复消息）
            logger.warning(f"[chatcore_neo] TTS 分段发送中断（改为纯文字兜底）: {e!r}"
                           f"　umo={umo!r}")
            res.chain = []
            return True
        res.chain = []
        return True

    # ------------------------------------------------------------------ 昵称/群名
    def _note_identity(self, event: AstrMessageEvent) -> None:
        """把这条消息里白捡的「谁」和「哪个群」记进本地映射表。

        平台把这些信息**直接带在消息体里**，读一下不产生任何额外开销；
        管理页的会话标签与用户下拉全靠这两张表，否则页面上只剩一串 QQ 号。
        """
        try:
            uid = str(event.get_sender_id() or "").strip()
            name = str(event.get_sender_name() or "").strip()
            # 平台偶尔把 QQ 号当昵称返回（`100000002` → `"100000002"`）。
            # 那不是昵称，存下来只会让页面上出现「100000002（100000002）」。
            if name == uid:
                name = ""
            if uid and name and self._user_names.get(uid) != name:
                self._user_names.set(uid, name)
        except Exception:
            pass
        self._note_group_name(event)

    def _note_group_name(self, event: AstrMessageEvent) -> str:
        """记下群名。返回本次取到的群名（取不到返回空串）。

        AstrBot 把 OneBot 事件的 `group_name` 放进
        `message_obj.group.group_name`；**不是所有实现都带这个字段**，
        没带的会被适配器填成 `"N/A"` —— 那种值绝不能当成群名存下来，
        否则页面上会排出一串「N/A」。真取不到就留空，交给管理页的
        「补齐群名与昵称」走 `get_group_info`。
        """
        try:
            gid = str(event.get_group_id() or "").strip()
            if not gid:
                return ""
            umo = str(event.unified_msg_origin or "")
            if not umo:
                return ""
            grp = getattr(getattr(event, "message_obj", None), "group", None)
            name = str(getattr(grp, "group_name", "") or "").strip()
            if not name or name.upper() == "N/A" or name == gid:
                return ""
            if self._group_names.get(umo) != name:
                self._group_names.set(umo, name)
                logger.info(f"[chatcore_neo] 记下群名 {umo} → {name!r}")
            return name
        except Exception:
            return ""

    def _impression_uid(self, event: AstrMessageEvent, uid: str,
                        umo: str, *, persona_id: str = "") -> str:
        """印象的存储键：**记忆组/会话 × 人格 × 用户**（`{mem_key}__{pid}__{uid}`）。

        1. 私聊 uid 为空时用 `sender_id` 作基础键，退无可退才用 `umo`；
        2. 纳入 `mem_key = groups.group_of(umo)`，使记忆、图谱、印象统一遵循
           「隶属会话 → 入记忆组共享 → 人格严格隔离」；
        3. 拿不到人格（如极简测试桩）时退回 `base`，不阻断读写。
        """
        if uid:
            base = uid
        else:
            sid = self._sender_id(event)
            base = sid or umo
        pid = str(persona_id or "").strip()
        if not pid and umo:
            try:
                doc = self._persona_for(umo)
                pid = str(getattr(doc, "id", "") or "")
            except Exception:
                pid = ""
        if not (pid and base):
            return base
        scope = ""
        if umo:
            try:
                g = getattr(self, "groups", None)
                raw_scope = g.group_of(umo) if g is not None else umo
                scope = safe_segment(str(raw_scope or ""))
            except Exception:
                scope = safe_segment(umo)
        return f"{scope}__{pid}__{base}" if scope else f"{pid}__{base}"

    def _seed_names_from_templates(self) -> int:
        """用会话模板里存过的 `sender.nickname` 补齐还没见过的昵称。

        模板是**第一条**消息留下的，之后昵称表才逐条累积；补齐它能让
        那些"只在很久以前说过一句话"的用户在下拉框里也有名字。
        """
        n = 0
        try:
            for umo, tpl in self.templates.items():
                uid = str((tpl.get("sender") or {}).get("user_id") or "").strip()
                name = str((tpl.get("sender") or {}).get("nickname") or "").strip()
                if uid and name and not self._user_names.get(uid):
                    self._user_names.set(uid, name, persist=False)
                    n += 1
            if n:
                self._user_names.save()
        except Exception as e:
            logger.debug(f"[chatcore_neo] 从会话模板补齐昵称失败: {e!r}")
        return n

    def _import_legacy_names(self) -> dict:
        """一次性把**旧环境** lili_state 的昵称/群名缓存补进本地映射表。

        老插件的 `_name_cache.json` 里有 15 个群名 + 5805 条「成员 QQ→昵称」，
        新环境凭空造不出来 —— 平台的 `get_group_list` 只给群名，成员昵称还得
        逐群 `get_group_member_list`。这些数据没必要丢。

        三条纪律：
        * **只补缺，绝不覆盖**。旧缓存是 2026-09-02 的快照，比实时采集旧；
          群改名了（如「…丨开学快乐」→「…丨梁文谷」）必须以新的为准。
        * **每次加载都补**，不做"导过了就跳过"的标记。曾经按源文件签名去重，
          结果踩了个坑：这两张表在运行期是**整份内存快照回写**的
          （`_note_identity` 一有变化就 `save()`），离线导入的几千条会被
          在线实例的旧内存版本覆盖；签名却已经写下，于是插件重载时判定
          "导过了"直接跳过，数据就永远回不来了。补缺是幂等的，
          220KB 解析约 10ms，不值得为省这点去冒风险。
        * **fail-open**：旧环境不在、文件坏了，都只是跳过，不影响启动。
        """
        out = {"groups": 0, "users": 0, "skipped": False, "src": ""}
        try:
            src = paths.LEGACY_NAME_CACHE
            if not src.is_file():
                out["skipped"] = True
                return out
            raw = json.loads(src.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                out["skipped"] = True
                return out
            gm_up: dict[str, str] = {}
            un_up: dict[str, str] = {}
            for key, val in raw.items():
                if not isinstance(key, str) or not isinstance(val, list) or not val:
                    continue
                name = val[0]
                if key.startswith("g:") and isinstance(name, str):
                    # `g:实例:群号` → umo
                    parts = key[2:].split(":", 1)
                    if len(parts) == 2 and name.strip():
                        umo = f"{parts[0]}:GroupMessage:{parts[1]}"
                        if not self._group_names.get(umo):
                            gm_up[umo] = name.strip()
                elif key.startswith("ml:") and isinstance(name, dict):
                    for uid, nm in name.items():
                        u, n = str(uid).strip(), str(nm or "").strip()
                        if u and n and n != u and not self._user_names.get(u):
                            un_up[u] = n
                elif key.startswith("u:") and isinstance(name, str):
                    parts = key[2:].split(":", 1)
                    n = name.strip()
                    if (len(parts) == 2 and n and n != parts[1]
                            and not self._user_names.get(parts[1])):
                        un_up[parts[1]] = n
            if gm_up:
                out["groups"] = self._group_names.update_many(gm_up)
            if un_up:
                out["users"] = self._user_names.update_many(un_up)
            out["src"] = str(src)
            if out["groups"] or out["users"]:
                logger.info(
                    f"[chatcore_neo] 已从旧环境补进昵称/群名：群名 {out['groups']}、"
                    f"用户 {out['users']}（只补缺，不覆盖）源={src.name}")
            else:
                out["skipped"] = True
        except Exception as e:
            logger.warning(f"[chatcore_neo] 导入旧环境昵称缓存失败（忽略）: {e!r}")
        return out

    # ------------------------------------------------------------------ 事件骨架
    @filter.event_message_type(filter.EventMessageType.ALL, priority=10)
    async def on_any_message(self, event: AstrMessageEvent):
        """记录事件模板，供日后合成主动事件使用。

        参考实现在"该会话从未收到过消息"时只能回退旧路径；
        这里把骨架持久化，冷启动也能重入管道（方案 3.6-2）。
        """
        if compat.is_gutoken(event):
            return
        # 自己发的消息**绝不能**当用户输入。OneBot 在某些会话（收藏 / 文件传输
        # 助手 / 给自己发）会把 bot 自己的消息以普通消息事件回显上来，发送者
        # 就是 bot 的号。放行会形成死循环：回复 → 回显 → 再请求 LLM → 再回复。
        # 2026-11-23 实测：每秒一次、40+ 次刷屏，且每一轮都被上游内容过滤拒
        # （`get_final_completion error: ... rejected by the content filter`），
        # 持续烧 API。合成事件（主动消息 / 戳一戳回应）的 sender 可能就是自己，
        # 所以必须排除掉再判。
        try:
            if not compat.is_simulated(event):
                _self_id = str(event.get_self_id() or "")
                if _self_id:
                    self._known_self_ids.add(_self_id)
                _from_id = str(event.get_sender_id() or "")
                if _self_id and _from_id and _self_id == _from_id:
                    logger.debug(
                        "[chatcore_neo] 跳过 bot 自己发的消息 "
                        f"umo={event.unified_msg_origin!r}")
                    event.stop_event()      # 只 return 拦不住框架的兜底 LLM 请求
                    return
        except Exception:
            pass
        # 实例绑定：本事件后续所有 _cfg / memory 调用都按这个实例走
        try:
            self.set_inst(str(event.unified_msg_origin or ""))
        except Exception:
            pass
        # 无条件排除 QQ「请勿打扰」自动回复（`[自动回复]...`）：
        # 必须在流式准备 / 模板 / 连发合并 / 注意力 / 主动空闲计时 / 群流水之前拦掉，
        # 避免回声死循环与上下文污染。
        try:
            if self._block_auto_reply(event):
                return
        except Exception:
            pass
        # 流式传输必须**在 LLM 请求之前**就位：框架在 AgentRequestSubStage
        # 里读一次 `enable_streaming`（internal.py:171），读完再置就晚了。
        # 这个 Handler 挂在 ProcessStage → StarRequestSubStage（先于 LLM 请求），
        # 正好卡在那个读点之前。`on_llm_request` 里还会再兜一次（补装包装）。
        try:
            self._stream_prepare(event)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 流式准备失败（按非流式继续）: {e!r}")
        # 每条消息进来顺手刷新「AstrBot 侧会话存活集」：被误判为孤儿的会话
        # 一旦重新开口，DB 会立刻出现新的对话记录，孤儿判定随即失效。
        try:
            self._kick_alive_refresh()
        except Exception:
            pass
        # 顺手记下「uid → 昵称」「群 umo → 群名」（管理页下拉框/会话标签用）。
        # 只在真的变了的时候写盘，平时零 IO 开销。
        try:
            self._note_identity(event)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 记录昵称/群名失败: {e!r}")
        try:
            self.templates.ensure_from_event(event)
            self.templates.save()
        except Exception as e:
            logger.debug(f"[chatcore_neo] 记录事件模板失败: {e!r}")
        # 撤回取消：OneBot 的 group_recall / friend_recall 通知
        try:
            if self._handle_recall(event):
                return
        except Exception as e:
            logger.debug(f"[chatcore_neo] 撤回处理失败: {e!r}")

        # 戳一戳：独立通知类型，按概率回应
        try:
            # `not is_simulated`：戳一戳 llm 模式回应的方式，就是造一条
            # 正文为 `POKE_NOTICE` 的合成事件重入管道 —— 而 `is_poke_event`
            # 的文本兜底恰好认这个字符串，于是**合成事件会被再判成一次戳一戳**：
            # 一次戳让 `should_reply` 被调用两次（seen 翻倍），并且
            # `poke_cool_down_seconds=0` 时会无限套娃。合成事件不可能是
            # 真实用户戳的，直接排除。
            if (is_poke_event(event) and not compat.is_simulated(event)
                    and self._cfg("enabled", True)):
                umo = event.unified_msg_origin
                # target_is_self 必须真的去读被戳对象 ——
                # 旧实现硬编码 True，导致 poke_only_self 两个取值行为完全相同
                target = poke_target(event)
                self_id = ""
                try:
                    self_id = str(event.get_self_id() or "")
                except Exception:
                    pass
                # 取不到目标时按"戳的是自己"处理（宽松），否则按实际比较
                target_is_self = (not target) or (not self_id) or (target == self_id)
                if self.poke.should_reply(umo, target_is_self=target_is_self):
                    self._spawn(self._reply_poke(event, umo))
                return
        except Exception as e:
            logger.debug(f"[chatcore_neo] 戳一戳处理失败: {e!r}")

        # ── 叫醒词分流（call_prefix）──
        # 以叫醒词开头的消息：剥掉词、叫醒进 LLM 链路，但**不触发指令**。
        # 必须放在连发合并 / 注意力判定之前：既让剥词后的正文进 MergeGate，
        # 又让它不会被当成命令过滤掉（见 `_maybe_call_prefix` 的文档）。
        try:
            self._maybe_call_prefix(event)
        except Exception as e:
            logger.warning(f"[chatcore_neo] 叫醒词处理异常（忽略，按普通消息继续）: {e!r}")

        is_cmd = False
        try:
            is_cmd = self._is_command_event(event)
        except Exception:
            is_cmd = False

        is_peer_bot = False
        try:
            is_peer_bot = self._is_peer_bot_sender(event)
        except Exception:
            is_peer_bot = False

        # 连发合并计数（指令与兄弟 bot 消息绝不进连发队列）
        if not is_cmd and not is_peer_bot:
            try:
                if not compat.is_simulated(event):
                    self.merge.note(
                        event.unified_msg_origin,
                        event.message_str or "",
                        uid=str(event.get_sender_id() or ""),
                    )
            except Exception:
                pass

        # ── 注意力触发 / 隐性意图触发（软触发）──
        # 普通群消息走不到 on_llm_request，判定必须在这里做；
        # 命中就把消息叫醒（见 `_maybe_attention_wake` / `_maybe_intent_wake` 的文档）。
        woke_attn = False
        if not is_peer_bot:
            try:
                woke_attn = self._maybe_attention_wake(event)
            except Exception as e:
                logger.warning(f"[chatcore_neo] 注意力判定异常（忽略，按不接话处理）: {e!r}")
            if not woke_attn:
                try:
                    await self._maybe_intent_wake(event)
                except Exception as e:
                    logger.warning(f"[chatcore_neo] 隐性意图判定异常（忽略，按不接话处理）: {e!r}")

        # 记录用户活动时间，主动消息据此判断"多久没说话了"。
        # **合成事件、指令与兄弟 bot 消息不算用户聊天** —— 避免重置空闲计时。
        if not compat.is_simulated(event) and not is_cmd:
            if not is_peer_bot:
                try:
                    _gid_h = self._group_id_of_umo(str(event.unified_msg_origin or ""))
                    if _gid_h and self.banter.note_human_message(_gid_h):
                        logger.info(
                            f"[chatcore_neo] 群聊串门因真人群友发言立即让位 gid={_gid_h}")
                except Exception:
                    pass
                try:
                    doc = self._persona_for(event.unified_msg_origin)
                    self.scheduler.note_user_message(
                        event.unified_msg_origin, doc.id if doc else "")
                except Exception:
                    pass
            # 群聊发言流水（带说话人，修复"认错人"；兄弟 bot 的话也记入，让同群姐妹看得见）
            try:
                self._record_live(event)
            except Exception:
                pass
            # 提前登记触发消息 ID，消除入队到 on_llm_request 末尾的 3–6s 撤回盲区
            try:
                _umo_early = str(event.unified_msg_origin or "")
                _mid_early = self._extract_event_mid(event)
                if _mid_early and self._is_recall_stopped(event, _umo_early, _mid_early):
                    logger.info(
                        f"[chatcore_neo] 撤回取消（入队前已撤回） umo={_umo_early!r} 消息={_mid_early}"
                    )
                    if self._active_triggers.get(_umo_early) == _mid_early:
                        self._active_triggers.pop(_umo_early, None)
                    event.stop_event()
                    return
                if _mid_early and self._will_trigger_llm_in_any_message(event, is_cmd=is_cmd):
                    self._active_triggers[_umo_early] = _mid_early
            except Exception as e:
                logger.debug(f"[chatcore_neo] 提前登记触发消息失败: {e!r}")

    # ------------------------------------------------- 命令闸门（原 hook2optimize）
    @filter.on_llm_request(priority=95)
    async def on_llm_request_gate(self, event: AstrMessageEvent,
                                  req: ProviderRequest):
        """群聊里「被唤醒词唤醒、但没 @ 也没引用机器人」的消息**不触发 LLM**。

        对应旧 `chatcore_lite/main.py:581-650` 的 `hook2optimize`：
        用户打了 `/` 开头却**没命中任何命令**时（打错字、命令不存在），
        不该白烧一次 LLM 请求。

        判定三条同时成立才拦：
          ① 群聊（私聊一律放行）
          ② 没 @ 机器人、也没引用机器人的消息
          ③ **是被唤醒前缀唤醒的**

        ③ 用 `is_at_or_wake_command` 而不是 `is_wake`：
        框架在插件 handler 过滤器通过时也会置 `is_wake=True`
        （`waking_check/stage.py:223-224`），而本插件自己就注册了
        `EventMessageType.ALL` 的 `on_any_message` —— 于是**每条群消息**
        都会 `is_wake=True`。拿它当判据会把普通聊天也全拦掉
        （实测：普通聊天 `llm_request +0 / blocked_llm +1`），
        机器人会在群里彻底变哑巴。
        `is_at_or_wake_command` 只在「前缀 / @bot / 引用bot / 私聊」四处置位
        （`stage.py:121 / 142 / 151`），handler 路径不置位 —— 正是我们要的。

        **命中命令的情况不会走到这里** —— 命令处理器会先停止事件。
        """
        try:
            self.set_inst(str(event.unified_msg_origin or ""))
        except Exception:
            pass
        if not self._cfg("enabled", True):
            return
        # 撤回早到拦截：入队期间若已收到撤回通知，在闸门处直接停掉
        try:
            if not compat.is_simulated(event):
                _gate_umo = str(getattr(event, "unified_msg_origin", "") or "")
                _gate_mid = self._extract_event_mid(event)
                if self._is_recall_stopped(event, _gate_umo, _gate_mid):
                    logger.info(
                        f"[chatcore_neo] 撤回取消（LLM 闸门前拦截） umo={_gate_umo!r} 消息={_gate_mid}"
                    )
                    if self._active_triggers.get(_gate_umo) == _gate_mid:
                        self._active_triggers.pop(_gate_umo, None)
                    event.stop_event()
                    return
        except Exception:
            pass
        # 兜底：bot 自己发的消息绝不请求 LLM。`on_any_message` 已经
        # `stop_event()`，这里再判一次防漏（平台把自发消息回显成消息事件时，
        # 只有这道闸门能保证不产生「回复→回显→再请求」的死循环）。
        try:
            if not compat.is_simulated(event):
                _sid = str(event.get_self_id() or "")
                _fid = str(event.get_sender_id() or "")
                if _sid and _fid and _sid == _fid:
                    event.stop_event()
                    return
        except Exception:
            pass
        # 无条件排除 `[自动回复]` 开头消息（不受 `block_unmatched_command` 开关和私聊放行影响）
        try:
            if self._block_auto_reply(event):
                return
        except Exception:
            pass
        if not bool(self._cfg("block_unmatched_command", True)):
            return
        if compat.should_skip_side_effects(event):
            return
        try:
            if event.is_private_chat():
                return
            if event.get_extra(X_ATTN_WAKE, False) or event.get_extra(X_INTENT_WAKE, False):
                # 注意力 / 隐性意图主动唤醒的消息：`on_any_message` 已经判定并命中，
                # 闸门不能再按"未命中命令的唤醒消息"把它拦掉
                # （旧 chatcore_lite 用 `_ALLOW_KEY` 解决同一问题）。
                return
            if event.get_extra(X_CALL_PREFIX, False):
                # 叫醒词（call_prefix）消息：用户明确在跟机器人说话，
                # 剥词后**故意不触发指令**，本来就是要进 LLM 的。
                # 不排除就会被下面第 ③ 条当成"未命中命令的唤醒消息"拦掉。
                return
            if self._bot_at_mentioned(event) or self._bot_quoted(event):
                return                      # 明确在叫机器人 → 放行
            if compat.is_simulated(event):
                # **合成事件**（戳一戳回应 / 主动消息重入管道）是我们自己造的一轮，
                # 不是"用户打了前缀却没命中命令"。`synthesize_event` 必然把
                # `is_at_or_wake_command` 置真，所以不排除就会在群里被下面第 ③ 条拦掉。
                #
                # 线上实录（戳一戳 llm 模式，群里）：
                #   戳一戳已重入管道 umo='...:GroupMessage:200000001' 成功=True
                #   闸门拦截：唤醒前缀唤醒，未 @/引用机器人　文本='（对方戳了你一下）'
                # 私聊因为第 ① 条早就放行了，所以**只在群里复现**。
                return
            blocked = ""
            if bool(getattr(event, "is_at_or_wake_command", False)):
                # 被唤醒前缀唤醒（@/引用的已在上面放行）
                blocked = "唤醒前缀唤醒，未 @/引用机器人"
            else:
                # 兜底：万一框架没置位，就看原文（前缀可能已被框架剥掉）
                raw = (event.message_str or "").lstrip()
                for p in (self._wake_prefixes() or ["/"]):
                    if raw.startswith(p):
                        blocked = f"以唤醒前缀「{p}」开头，未 @/引用机器人"
                        break
            if not blocked:
                return
            logger.info(f"[chatcore_neo] 闸门拦截：{blocked}"
                        f"　文本={(event.message_str or '')[:40]!r}")
            try:
                self._stats["blocked_llm"] = self._stats.get("blocked_llm", 0) + 1
            except Exception:
                pass
            event.stop_event()
        except Exception as e:
            logger.debug(f"[chatcore_neo] 命令闸门异常（放行）: {e!r}")

    def _block_auto_reply(self, event: AstrMessageEvent) -> bool:
        """无条件拦截以 `[自动回复]` 开头的消息（QQ 请勿打扰自动回复）。

        不设配置开关、不放行私聊，也不受 `block_unmatched_command` 影响；
        仅在当前实例插件整体禁用（`enabled=False`）时让出控制权。
        """
        if not self._cfg("enabled", True):
            return False
        if compat.should_skip_side_effects(event):
            return False
        raw = getattr(event, "message_str", None)
        if not str(raw or "").strip():
            msg_obj = getattr(event, "message_obj", None)
            raw = getattr(msg_obj, "message_str", None) if msg_obj is not None else ""
        text = str(raw or "")
        if not _is_auto_reply_text(text):
            return False
        logger.info(
            "[chatcore_neo] 闸门拦截：自动回复消息"
            f"　umo={getattr(event, 'unified_msg_origin', '')!r}"
            f"　文本={text[:40]!r}"
        )
        try:
            stats = getattr(self, "_stats", None)
            if isinstance(stats, dict):
                stats["blocked_llm"] = stats.get("blocked_llm", 0) + 1
        except Exception:
            pass
        event.stop_event()
        return True

    # ------------------------------------------------------ 管道耗时探针
    @filter.event_message_type(filter.EventMessageType.ALL, priority=1000)
    async def on_trace_entry(self, event: AstrMessageEvent):
        """最先执行的钩子：记下事件进入管道的时刻。

        **必须挂在事件自己身上**，不能按 UMO 存字典：群里多条消息共用同一个
        `unified_msg_origin`，后到的会把先到的覆盖掉，探针就永远只量到最新那条
        （实测因此一次都没告警过）。
        """
        try:
            event.set_extra(_TRACE_KEY, time.time())
        except Exception:
            pass

    @staticmethod
    def _recv_ts(event: AstrMessageEvent) -> float:
        """事件自带的**收信时刻**（适配器写入，见 aiocqhttp 适配器）。

        有它就能算出真实端到端延迟，**不必再去配对日志时间戳** ——
        靠配对推算已经被证明很容易得出假数据。
        """
        try:
            ts = getattr(getattr(event, "message_obj", None), "timestamp", None)
            if ts:
                return float(ts)
        except Exception:
            pass
        return 0.0

    def _trace_settle(self, event: AstrMessageEvent, stage: str) -> None:
        """结算并打印超过阈值的耗时。

        打两个数：
          * `total` = 收信 → 此刻（用户实际等了多久）
          * `inner` = 进入管道（唤醒检查之后）→ 此刻（我这边的链路）
        `total - inner` 就是唤醒检查 + 排队的时间。
        """
        now = time.time()
        try:
            t_in = event.get_extra(_TRACE_KEY, None)
        except Exception:
            t_in = None
        inner = (now - float(t_in)) if t_in else -1.0
        recv = self._recv_ts(event)
        total = (now - recv) if recv else -1.0

        thr = float(self._cfg("pipeline_trace_seconds", 8.0) or 8.0)
        if total < thr and inner < thr:
            return
        # 注意：**必须用 warning**。实测本插件里的 logger.info 不落盘、
        # warning 才落盘 —— 这一点让我今天几次"加了日志却看不到"。
        logger.warning(
            f"[chatcore_neo] 到「{stage}」耗时：收信起 {total:.1f}s / "
            f"入管道起 {inner:.1f}s（差 {max(0.0, total - inner):.1f}s "
            f"是唤醒检查与排队）：{(event.message_str or '')[:40]!r}")

    # ------------------------------------------------------------------ 注入
    @filter.on_llm_request(priority=89)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        try:
            self.set_inst(str(event.unified_msg_origin or ""))
        except Exception:
            pass
        if not self._cfg("enabled", True):
            return
        if compat.should_skip_side_effects(event):
            return
        if compat.strip_redundant_delivery_tools(event, req):
            logger.debug("[chatcore_neo] 已移除普通对话中的冗余 send_message_to_user 工具")
        # 流式开关由 on_any_message 置（必须在 LLM 请求之前）；这里只补装
        # `send_streaming` 包装 —— 万一那条路径提前返回漏装，流式结果会退回
        # 框架自己的硬切发送，插件的标记/分段规则就全丢了。
        try:
            self._stream_prepare(event)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 流式接管失败（按框架默认发送）: {e!r}")
        self._stats["llm_request"] += 1
        self._trace_settle(event, "LLM 请求")
        try:
            umo = event.unified_msg_origin
            _trig_mid = "" if compat.is_simulated(event) else self._extract_event_mid(event)
            if self._is_recall_stopped(event, umo, _trig_mid):
                logger.info(
                    f"[chatcore_neo] 撤回取消（注入前拦截） umo={umo!r} 消息={_trig_mid}"
                )
                if _trig_mid and self._active_triggers.get(umo) == _trig_mid:
                    self._active_triggers.pop(umo, None)
                event.stop_event()
                return
            doc = self._persona_for(umo)
            if doc is None:
                logger.warning(
                    f"[chatcore_neo] 该会话没匹配到人格，已放弃回复: umo={umo!r}"
                    f"　已载入人格={len(self.personas)}"
                    f"　映射={self._session_persona.get(umo)!r}"
                    f"　会话数={len(self._session_persona)}")
                return
            is_private = event.is_private_chat()
            if _trig_mid and is_private:
                self._active_triggers[umo] = _trig_mid
            msg_mode = int(self._cfg("private_msg_mode", 1) or 1)
            # 会话级发言参数：显式覆盖 > 按会话类型默认（私聊=全局模式/开NSFW，群聊=纯信息/关NSFW）
            eff_mode, eff_rules = self._resolve_session_rules(umo, is_private)
            eff_nsfw = "nsfw" in eff_rules
            # 病娇/重女开关按 (umo, doc.id) 独立解析；未定制 tier.yandere.md 的人格恒为 False
            eff_yandere = self._resolve_yandere(umo, doc)
            # 合成事件（主动消息/戳一戳回应）是 bot 自己发起的：不主动开车，
            # 强制关闭 NSFW；发言格式仍跟会话走（剧情向/纯信息）。
            # **例外见 `_nsfw_suppressed`**：persona_switch 的重入是"用户对话的
            # 延续"，NSFW 必须跟会话参数走，否则切换那一轮会莫名丢掉露骨许可。
            sim_source = compat.simulated_source(event) if compat.is_simulated(event) else ""
            is_proactive_init = (sim_source == "proactive")
            is_poke_turn = (sim_source == "poke")
            is_banter = (sim_source == "banter")
            is_group_proactive = (is_proactive_init and not is_private)
            is_group_neutral = (is_banter or is_group_proactive)
            _banter_ctx = (event.get_extra(X_BANTER_CTX) or {}) if is_banter else {}
            _banter_block = str(_banter_ctx.get("banter_block") or "")
            proactive = is_proactive_init
            if is_group_neutral:
                eff_yandere = False
            if self._nsfw_suppressed(event) and self._cfg("enabled", True):
                eff_nsfw = False
            event.set_extra(X_NSFW, bool(eff_nsfw))

            # 解析本轮说话人：群聊用发送者 uid，私聊用会话对象；
            # 群聊串门（banter）与群聊主动冒泡（is_group_proactive）强隔离：
            # 绝不把模板 sender 误认成 Tier 1 或关联用户状态
            uid = "" if (is_private or is_group_neutral) else self._sender_id(event)
            # 记忆/近况的「归属人」必须与上面那个 uid 解耦。
            # 私聊里 `uid` 被强制置空（特权判定把所有私聊当 intimate），但把它
            # 当记忆键用会出事：①`GroupJournal.recent()` 见空 uid 直接 `return []`
            # —— 于是在群里聊完再私聊，bot 完全不知道刚聊过什么（用户 2026-10-29
            # 报的"记忆组坏了"就是这个）；②私聊写入的记忆条目 uid 为空，而召回
            # 只在不同非空 uid 之间过滤，等于**别人私聊的记忆会被你的群聊召回**。
            mem_uid = "" if is_group_neutral else ((self._sender_id(event) or "") if is_private else uid)
            # 特权按**会话**解析：分会话覆盖（`BotB`→朋友的号）优先于全局
            if is_group_neutral:
                tier = "friend"
            else:
                tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
            tier_label = doc.world_role or ""

            if is_group_neutral:
                from .core.state.model import MemberState
                st = MemberState(
                    affection=int(self._cfg("initial_affection", 65) or 65),
                    lewdness=0,
                    depravity=0,
                    emotion=self._bot_mood_in_group(
                        inst_of_umo(umo), self._group_id_of_umo(umo), doc.id),
                )
            else:
                st = self.state.load(
                    umo, doc.id, uid,
                    default_affection=self._default_affection(
                        is_private=is_private, uid=uid, umo=umo))
            msg = event.message_str or ""

            # ⓪ 群聊接话决策：注意力 + 不回复判定 + 隐性意图
            #    私聊、@、指令属"硬触发"，一律直接回复（不浪费判定调用）
            if not is_private and not compat.is_simulated(event):
                decision = await self._decide_reply(event, umo, uid, doc, msg)
                if not decision:
                    logger.info(
                        "[chatcore_neo] 决策=不回复"
                        f"　umo={umo!r}"
                        f"　hard={self._is_hard_trigger(event)}"
                        f"　force={bool(self._interject_policy(umo).get('hard_trigger_force', True))}"
                        f"　is_wake={getattr(event, 'is_wake', None)}"
                        f"　is_at_or_wake_command="
                        f"{getattr(event, 'is_at_or_wake_command', None)}"
                        f"　self_id={event.get_self_id()!r}"
                        f"　comps={self._describe_components(event)}"
                        f"　msg={(event.message_str or '')[:40]!r}")
                    event.stop_event()
                    return
                if _trig_mid:
                    if self._is_recall_stopped(event, umo, _trig_mid):
                        logger.info(
                            f"[chatcore_neo] 撤回取消（决策后拦截） umo={umo!r} 消息={_trig_mid}"
                        )
                        if self._active_triggers.get(umo) == _trig_mid:
                            self._active_triggers.pop(umo, None)
                        event.stop_event()
                        return
                    self._active_triggers[umo] = _trig_mid

            # ① 幂等：先剔除自己上一轮的注入
            req.system_prompt = self.assembler.strip_previous(
                req.system_prompt or "")

            # ② 剥离被取代的工具结果（flag 管不到 role="tool"）
            keep = max(0, int(self._cfg("tool_result_keep_rounds", 1) or 0))
            before = self._tool_bytes(req.contexts)
            req.contexts = strip_tool_results(req.contexts, keep_recent=keep)
            after = self._tool_bytes(req.contexts)
            if after < before:
                self._stats["stripped"] += 1

            # ②.5 剥掉历史里沉积的 <system_reminder>（框架的 User ID/时间戳
            # 与 group_chat_context 的群聊流水块都随消息落库且永不清理，
            # 实测占整个提示词的 17%）。当轮消息的 reminder 走
            # extra_user_content_parts，不在这里，不受影响。
            # 改写口径：群聊 → 说话人标签；私聊 → 丢身份、留时间。
            if bool(self._cfg("strip_history_reminders", True)):
                try:
                    req.contexts, _rem = strip_system_reminders(
                        req.contexts,
                        private=is_private,
                        keep_recent_group_ctx=(0 if is_private else 2),
                        keep_group_time=(not is_private),
                    )
                    if _rem > 0:
                        logger.info(
                            f"[chatcore_neo] 已剥离历史 reminder {_rem} 字符"
                            f"　umo={umo!r}")
                except Exception as e:
                    logger.debug(f"[chatcore_neo] 剥离历史 reminder 失败: {e!r}")

            # ②.6 历史思考块：**发送时剥**，不动 `req.contexts`。
            #
            # 为什么不能在这里剥：`req.contexts` 会被 ToolLoopAgentRunner
            # 灌进 `run_context.messages`，跑完再由 `internal._save_to_history()`
            # **全量覆盖**写回 conversations.history —— 在这里剥等于连库一起删
            # （2026-11-25 用户报「历史里的思考看不见了」的真因，详见
            # `core/history_hygiene.py` 的「发送侧剥离」注释）。
            # 现在剥离落在 provider 组完 payload 的最后一跳，库原封不动。
            #
            # 破甲目的不变：模型上一轮"这段是未成年向、必须拒"的思考不会
            # 再以 reasoning_content 回灌下一轮（grok-4.7 实测 5 连拒的那个）。
            # ②.6 历史里「（心想：…）」归位到思考块（2026-11-30）。
            #      已经落库的旧记录里，内心独白是**普通 text**；后面若开着
            #      strip_history_reasoning，新搬成的 think 分块会在 provider
            #      收尾时被剥掉（→ 干脆不出现）；没开则作为思考被模型读到、
            #      而不是被当成"我说过的台词"。放在剥离之前，两条路径都覆盖。
            try:
                req.contexts, _moved = reroute_inner_thoughts(req.contexts or [])
                if _moved:
                    self._stats["inner_thoughts_rerouted"] = (
                        int(self._stats.get("inner_thoughts_rerouted", 0)) + 1)
                    logger.info(
                        f"[chatcore_neo] 历史内心思考已归位 {_moved} 字"
                        f"（正文→reasoning）　umo={umo!r}")
            except Exception as e:
                logger.debug(f"[chatcore_neo] 历史内心思考归位失败: {e!r}")

            if bool(self._cfg("strip_history_reasoning", True)):
                set_send_side_strip_enabled(True)
                if not self._ensure_send_side_strip():
                    # 兜底：provider 收尾钩子装不上（框架改了方法名）。
                    # 这种时候宁可库里丢，也不能让思考回灌上游。
                    try:
                        _before = len(req.contexts or [])
                        req.contexts, _rc = strip_reasoning(req.contexts)
                        if _rc > 0:
                            self._stats["reasoning_stripped"] = (
                                int(self._stats.get("reasoning_stripped", 0)) + 1)
                            logger.info(
                                f"[chatcore_neo] 已剥离历史思考块 {_rc} 字符"
                                f"（消息 {_before}→{len(req.contexts or [])} 条）"
                                f"　umo={umo!r}")
                    except Exception as e:
                        logger.debug(f"[chatcore_neo] 剥离历史思考块失败: {e!r}")
            else:
                set_send_side_strip_enabled(False)

            # ②.7 历史里的**安全拒答**改写成中性过场（"这是违法的，不画"
            # 这类）。拒答由模型自己产出、绕过内容过滤器，落库后就是最强前例。
            # 只改 assistant 正文，不动 user 原文，结构不变。
            if bool(self._cfg("quarantine_refusal_history", True)):
                try:
                    _ph = str(self._cfg("refusal_placeholder",
                                        DEFAULT_REFUSAL_PLACEHOLDER) or
                              DEFAULT_REFUSAL_PLACEHOLDER)
                    req.contexts, _qn = quarantine_refusals(
                        req.contexts, placeholder=_ph)
                    if _qn > 0:
                        self._stats["refusals_quarantined"] = (
                            int(self._stats.get("refusals_quarantined", 0))
                            + _qn)
                        logger.info(
                            f"[chatcore_neo] 已隔离历史拒答 {_qn} 条"
                            f"　umo={umo!r}")
                except Exception as e:
                    logger.debug(f"[chatcore_neo] 隔离历史拒答失败: {e!r}")

            # ②.8 剥除历史 assistant 正文里残留的 `[[reply:...]]` / `[引用:...]` / `[[at:...]]`，
            # 防止模型在多轮上下文里继续模仿已逃逸或已失效的标记文本。
            try:
                req.contexts, _mkn = strip_history_markers(req.contexts)
                if _mkn > 0:
                    logger.info(
                        f"[chatcore_neo] 已剥离历史协议标记 {_mkn} 条"
                        f"　umo={umo!r}")
            except Exception as e:
                logger.debug(f"[chatcore_neo] 剥离历史协议标记失败: {e!r}")

            # ③ 引用回溯 + 连发合并提示
            quote_block = ""
            if not is_banter and bool(self._cfg("enable_quote", True)):
                try:
                    _has_fw_quote = any(
                        isinstance(getattr(p, "text", None), str)
                        and "<Quoted Message>" in p.text
                        for p in (getattr(req, "extra_user_content_parts", None) or [])
                    )
                    if not _has_fw_quote:
                        qi = extract_reply_target(
                            event, max_chars=int(self._cfg("quote_max_chars", 400) or 400))
                        quote_block = build_quote_block(qi)
                except Exception as e:
                    logger.debug(f"[chatcore_neo] 引用回溯失败: {e!r}")
            merge_notice = ""
            if not proactive and not is_banter:
                try:
                    merge_notice = self.merge.take_notice(umo, uid=mem_uid)
                except Exception:
                    pass

            # 多人格同台列表提前解析：同台时用 asyncio.gather 并发召回全员记忆
            # （共用 embed_dedup 的同一次向量化，只发 1 次 embedding 请求）
            costar_docs: list[PersonaDoc] = []
            if not is_banter and eff_mode == MODE_NARRATIVE and self._costar_on(umo=umo):
                costar_docs = self._costar_docs(umo, doc)
            event.set_extra(X_COSTARS, [d.id for d in costar_docs])

            # 记忆召回 + 薄目录线索（按 context_paradigm 分档：push / hybrid / agent_pull）
            memories: list[str] = []
            costar_memories: dict[str, list[str]] = {}
            memory_digest = ""
            mem_key = self.groups.group_of(umo)
            _inst_cfg = self.cfg_of()
            _mem_plan = resolve_memory_pull_plan(_inst_cfg, is_private=is_private)
            _priv_mem_cap = (
                self._cfg("private_memory_inject_max_chars", None)
                if is_private else None
            )
            _mem_cap_override = (
                int(_priv_mem_cap) if _priv_mem_cap is not None else None
            )
            _policy = int(self._cfg("memory_persona_policy", 0) or 0)
            if (_mem_plan["auto_recall"] and self.memory.available
                    and not is_proactive_init and not is_poke_turn and not is_banter
                    and str(event.message_str or "").strip()):
                _q = event.message_str or ""
                _labels = self._persona_labels()
                _co_topk = max(1, int(self._cfg("costar_memory_top_k", 3) or 3))
                _plan_topk = _mem_plan["top_k"]
                _plan_min = _mem_plan["min_score"]
                logger.info(
                    f"[chatcore_neo] 记忆召回·请求 umo={umo!r} key={mem_key!r} "
                    f"persona={doc.id!r} costars={[d.id for d in costar_docs]!r} "
                    f"uid={mem_uid!r} 范式={_mem_plan['paradigm']!r} 查询={_q[:50]!r}")
                _t0 = time.time()

                async def _recall_one(target_pid: str, top_k: int | None = None) -> list[str]:
                    try:
                        return await self.memory.recall_texts(
                            mem_key, _q, persona=target_pid, uid=mem_uid,
                            top_k=top_k, persona_labels=_labels, policy=_policy,
                            include_nsfw=bool(eff_nsfw),
                            min_score_override=_plan_min,
                            max_chars_override=_mem_cap_override)
                    except Exception as _re:
                        logger.warning(
                            f"[chatcore_neo] 记忆召回·失败 umo={umo!r} "
                            f"persona={target_pid!r} 错误={_re!r}")
                        return []

                if costar_docs:
                    _rec_res = await asyncio.gather(
                        _recall_one(doc.id, _plan_topk),
                        *(_recall_one(cd.id, _co_topk) for cd in costar_docs),
                    )
                    memories = _rec_res[0]
                    for cd, _cm in zip(costar_docs, _rec_res[1:]):
                        costar_memories[cd.id] = _cm
                else:
                    try:
                        memories = await self.memory.recall_texts(
                            mem_key, _q, persona=doc.id, uid=mem_uid,
                            top_k=_plan_topk, persona_labels=_labels, policy=_policy,
                            include_nsfw=bool(eff_nsfw),
                            min_score_override=_plan_min,
                            max_chars_override=_mem_cap_override)
                    except Exception as e:
                        logger.warning(
                            f"[chatcore_neo] 记忆召回·失败 umo={umo!r} key={mem_key!r} "
                            f"耗时 {(time.time()-_t0)*1000:.0f}ms 错误={e!r}")

                _ms = (time.time() - _t0) * 1000
                logger.info(
                    f"[chatcore_neo] 记忆召回·结果 主命中 {len(memories)} 条 "
                    + (f"副命中 { {k: len(v) for k, v in costar_memories.items()} } "
                       if costar_memories else "")
                    + f"耗时 {_ms:.0f}ms"
                    + (f" 首条={memories[0][:60]!r}" if memories else "（无命中）"))
            elif not _mem_plan["auto_recall"]:
                logger.info(
                    f"[chatcore_neo] 记忆召回·按需模式（{_mem_plan['paradigm']}）跳过自动召回 "
                    f"umo={umo!r} key={mem_key!r}")
            elif (is_proactive_init or is_poke_turn or is_banter
                  or not str(event.message_str or "").strip()):
                logger.info(
                    f"[chatcore_neo] 记忆召回·跳过（主动/戳一戳/轻聊或空消息）umo={umo!r} "
                    f"key={mem_key!r}")
            else:
                logger.info(
                    f"[chatcore_neo] 记忆召回·跳过（embedding 不可用）umo={umo!r} "
                    f"key={mem_key!r}")

            if self._is_recall_stopped(event, umo, _trig_mid):
                logger.info(
                    f"[chatcore_neo] 撤回取消（记忆召回后拦截） umo={umo!r} 消息={_trig_mid}"
                )
                if _trig_mid and self._active_triggers.get(umo) == _trig_mid:
                    self._active_triggers.pop(umo, None)
                event.stop_event()
                return

            if not is_banter and _mem_plan["show_digest"] and self.memory.enabled:
                try:
                    memory_digest = self.memory.build_digest(
                        mem_key, persona=doc.id, uid=mem_uid,
                        policy=_policy, include_nsfw=bool(eff_nsfw))
                except Exception as e:
                    logger.debug(f"[chatcore_neo] 记忆目录线索构建失败: {e!r}")

            # ③.5 @ / 引用协议：把**本轮真实可用的 id** 告诉模型。
            # 之前完全没教过它，于是模型自己发明 `[@昵称]` —— 输出层只认
            # `[[at:QQ号]]`，结果就是既没 @ 成，还把 `[@江一楠 这条呀` 这种
            # 坏文本原样发给了用户。
            #
            # **合成事件（主动消息）没有"本轮说话人"**：它的 sender 是从事件
            # 模板里抄来的（= 该会话历史上第一个说话的人，且模板只写一次、
            # 此后不再更新）。拿它当 @ 目标，就变成"每一条主动消息都 @ 同一个人"
            # —— 群友看到的就是莫名其妙被反复点名。没有真实说话人时把目标留空，
            # `build_marker_block` 会明确告诉模型"本轮没有可用的 @ / 引用目标"。
            _uname = event.get_sender_name() or ""
            _no_target_turn = is_proactive_init or is_banter
            _at_uid = "" if _no_target_turn else uid
            _mk_uname = "" if _no_target_turn else _uname
            # 引用目标 id 必须取**本轮**消息：`_active_triggers[umo]` 要等到本函数
            # 末尾（撤回取消登记点）才更新为本轮 id，这里读到的永远是上一轮的，
            # 模型就会被误导去 `[[reply:上一条]]`（日志实测 reply 偏移早一条）。
            _mid = ""
            if not _no_target_turn:
                try:
                    _mid = str(getattr(getattr(event, "message_obj", None),
                                       "message_id", "") or "")
                except Exception:
                    _mid = ""
            marker_block = ""
            if bool(self._cfg("enable_markers", True)):
                try:
                    marker_block = build_marker_block(
                        uid=_at_uid, user_name=_mk_uname, message_id=_mid,
                        at_enabled=(not is_private and bool(self._cfg("enable_markers", True))),
                        reply_enabled=bool(self._cfg("enable_markers", True)))
                except Exception as e:
                    logger.debug(f"[chatcore_neo] 标记协议段生成失败: {e!r}")

            # ④ 装配（提前收集动态块，统一纳入 PromptBudget 分级预算）
            _nsfw_imp = bool(eff_nsfw) and bool(self._cfg("enable_nsfw_impression", True))
            imp_uid = "" if is_group_neutral else self._impression_uid(event, uid, umo, persona_id=doc.id)
            event.set_extra(X_IMP_UID, imp_uid)
            # 人格切换提醒：一次性消费，注入动态段的"系统通知"。
            # `/persona` 是真实指令（非合成事件）才会写入这个槽，所以
            # 无论本轮回合是普通消息还是该会话的主动消息，消费到都成立。
            _switch_notice = "" if is_banter else self._persona_switch_notice.pop(umo, "")
            _yandere_notice = (
                "" if is_group_neutral else
                self._pop_yandere_switch_notice(
                    umo, doc, tier=tier, proactive=proactive, contexts=req.contexts)
            )
            _t1_notice = (
                "" if is_group_neutral else
                self._pop_t1_switch_notice(
                    umo, doc, tier=tier, proactive=proactive, contexts=req.contexts)
            )
            _notices = [n for n in (_switch_notice, _yandere_notice, _t1_notice) if n]
            _identity_ok = False if is_group_neutral else self._identity_block_ok(event)
            # 多人格同台：**仅剧情模式**下注入；否则静默（配置保留，切回即恢复）。
            costar_block = ""
            if eff_mode == MODE_NARRATIVE and costar_docs:
                costar_states = {
                    cd.id: self.state.load(umo, cd.id, uid)
                    for cd in costar_docs
                }
                costar_impressions = {
                    cd.id: self.state.impression_text(
                        self._impression_uid(event, uid, umo, persona_id=cd.id),
                        nsfw=_nsfw_imp)
                    for cd in costar_docs
                }
                costar_block = self._costar_block(
                    umo, doc, is_private=is_private, msg_mode=eff_mode,
                    docs=costar_docs,
                    tier=tier,
                    nsfw_enabled=bool(eff_nsfw),
                    costar_states=costar_states,
                    costar_memories=costar_memories,
                    costar_impressions=costar_impressions)

            # 人格组·跨会话近况（同组其他会话的近期发言）
            _gr = "" if is_group_neutral else self._group_recent_block(
                umo, mem_uid, persona=doc.id, include_nsfw=bool(eff_nsfw))

            # NSFW 剧情 flag（core/nsfw_plot.py）：立起后每轮把大纲注进动态段
            _plot_blk = ""
            if not is_banter:
                try:
                    _store = getattr(self, "_nsfw_plot", None)
                    if _store is not None and bool(self._cfg("enable_nsfw_plot", True)):
                        _plot = _store.get(umo)
                        if _plot:
                            _plot["turns"] = _store.bump(umo)
                            _plot_blk = build_plot_block(_plot)
                except Exception as e:
                    logger.debug(f"[chatcore_neo] 剧情大纲注入失败: {e!r}")

            # 外部扩展（extapi）：按 placement 分流，默认走动态段不污染前缀
            _ext_stable: list[str] = []
            _ext_dynamic: list[str] = []
            try:
                _ext_api = getattr(self, "extapi", None)
                if _ext_api is not None:
                    _ext_stable = _ext_api.collect_context_lines(
                        umo, nsfw=eff_nsfw, mode=eff_mode, placement="stable")
                    _ext_dynamic = _ext_api.collect_context_lines(
                        umo, nsfw=eff_nsfw, mode=eff_mode, placement="dynamic")
            except Exception:
                _ext_stable = []
                _ext_dynamic = []
                logger.warning("[chatcore_neo] ext 上下文注入失败", exc_info=True)

            # 风格库（仅对命中的模型 + NSFW 会话）：静动拆分，规则卡进前缀、样例进动态段
            _model_name = self._resolve_req_model(req, umo)
            _style_static, _style_exemplars = self._style_split_blocks(
                req, umo, event, nsfw=bool(eff_nsfw), model=_model_name)

            # 动态 NSFW 状态（core/nsfw_state.py）：仅正常用户轮次参与关键词触发与 5 轮冷却。
            # system_prompt 固定只放轻量 gate.md（nsfw_detail=False），完整规则按本状态进动态段，
            # 彻底避免开关频繁变化炸毁 DeepSeek Prefix KV Cache。
            _nsfw_state_active = False
            if eff_nsfw and not is_proactive_init and not is_poke_turn and not is_banter:
                try:
                    _st_store = getattr(self, "_nsfw_state", None)
                    if _st_store is not None:
                        _st_res = _st_store.on_user_turn(
                            umo, msg, allowed=True, hold_active=bool(_plot_blk))
                        _nsfw_state_active = bool(_st_res.get("active"))
                        if _st_res.get("changed") == "opened":
                            logger.info(
                                f"[chatcore_neo] 动态 NSFW 状态开启 umo={umo!r} "
                                f"hit={_st_res.get('hit')!r}")
                        elif _st_res.get("changed") == "closed":
                            logger.info(
                                f"[chatcore_neo] 动态 NSFW 状态自动关闭 umo={umo!r} "
                                f"reason={_st_res.get('reason')!r}")
                except Exception as e:
                    logger.debug(f"[chatcore_neo] 动态 NSFW 状态判定失败: {e!r}")

            _interject_mode = (
                "intent" if event.get_extra(X_INTENT_WAKE, False)
                else ("attention" if event.get_extra(X_ATTN_WAKE, False) else "")
            )
            inp = AssemblyInput(
                doc=doc, state=st, tier=tier, is_private=is_private,
                msg_mode=eff_mode, uid=uid,
                user_name=("" if is_group_proactive else (str(_banter_ctx.get("partner_name") or "") if is_banter else _uname)),
                marker_block=marker_block,
                user_msg=msg,
                impression=("" if is_group_neutral else self.state.impression_text(imp_uid, nsfw=_nsfw_imp)),
                memories=memories,
                memory_digest=memory_digest,
                quote_block=quote_block,
                merge_notice=merge_notice,
                include_dialog=bool(self._cfg("include_dialog", False)),
                tier_label=tier_label,
                cfg=self.cfg_of(),
                unrestricted=self._unrestricted(umo),
                mem_uid=mem_uid,
                identity_confirm=_identity_ok,
                nsfw_enabled=eff_nsfw,
                proactive=is_proactive_init,
                poke=is_poke_turn,
                interject_mode=_interject_mode,
                banter_block=_banter_block,
                live_speakers=self._live_text(umo, "" if is_group_neutral else uid, msg) if not is_private else "",
                empty_user_text=not str(msg or "").strip(),
                characters=self._character_block(msg, doc),
                costars=costar_block,
                costar_names=tuple(d.display_name for d in costar_docs) if costar_block else (),
                notices=_notices,
                yandere=eff_yandere,
                # system_prompt 固定仅带轻量守卫保 KV Cache；完整 NSFW 规则由动态 state 注入动态段
                nsfw_detail=False,
                nsfw_dynamic_full=_nsfw_state_active,
                t1_appearance=("" if is_group_neutral else self._t1_appearance_block(umo, doc, tier=tier)),
                group_recent=_gr,
                nsfw_plot=_plot_blk,
                style_exemplars=_style_exemplars,
                ext_dynamic=_ext_dynamic,
            )
            result = self.assembler.build(inp)

            # 未开露骨内容的会话：把技能清单里**只服务 NSFW 的那几条**删掉；
            # 私聊已开 NSFW 时：仍剥掉群聊专用的 `func_sex_in_group`（含「禁止主动提起色情内容」），
            # 防止群聊禁令污染私聊触发判断。
            try:
                if not eff_nsfw:
                    req.system_prompt = strip_nsfw_skills(
                        req.system_prompt or "")
                elif is_private:
                    req.system_prompt = strip_nsfw_skills(
                        req.system_prompt or "",
                        names=GROUP_ONLY_NSFW_SKILLS)
            except Exception as e:
                logger.debug(f"[chatcore_neo] 剥离 NSFW 技能条目失败: {e!r}")

            _base_sys_hash = short_hash(req.system_prompt or "")
            _private_think_on = bool(
                is_private and str(self._cfg("thinking_mode", "开启")) == "开启"
            )
            if result.system_suffix:
                _ext_block = "".join(
                    f"\n\n<!--EXT:{i}-->\n{t}\n<!--/EXT:{i}-->"
                    for i, t in enumerate(_ext_stable)
                ) if _ext_stable else ""
                _suffix = result.system_suffix
                _tail_addons = _ext_block + (f"\n\n{_style_static}" if _style_static else "")
                if _tail_addons:
                    if MARK_END in _suffix:
                        _suffix = _suffix.replace(MARK_END, _tail_addons + "\n" + MARK_END, 1)
                    else:
                        _suffix = _suffix + _tail_addons
                req.system_prompt = (req.system_prompt or "") + _suffix
                self._stats["injected"] += 1
            elif _style_static:
                req.system_prompt = (req.system_prompt or "") + f"\n\n{_style_static}"

            if is_private and getattr(req, "extra_user_content_parts", None):
                for _qp in req.extra_user_content_parts:
                    _qt = getattr(_qp, "text", None)
                    if isinstance(_qt, str) and "<Quoted Message>" in _qt:
                        _qp.text = soften_private_quoted_text(_qt)

            if result.dynamic_text:
                _main_dyn, _gr_dyn = split_group_recent_dynamic(result.dynamic_text)
                # 近况需独立标记以便重试时剥离，私聊末尾提醒仍排在它后面。
                _cue = ""
                if _gr_dyn and (_private_think_on or "speaking_tail" in result.parts):
                    _main_dyn, _, _cue = _main_dyn.rpartition("\n\n")
                if _main_dyn:
                    self._append_dynamic(req, _main_dyn)
                if _gr_dyn:
                    self._ensure_filter_retry_hook()
                    self._append_dynamic(req, _gr_dyn, strip_tag=STRIP_TAG_GROUP_RECENT)
                if _cue:
                    self._append_dynamic(req, _cue)

            # 前缀指纹监控：同会话同人格同配置下若 system_prompt 意外变化，立即告警并标出段名
            _tracker = getattr(self, "_prefix_tracker", None)
            if _tracker is None:
                _tracker = PrefixFingerprintTracker()
                self._prefix_tracker = _tracker
            _sec_hashes = dict(result.section_hashes)
            _sec_hashes["base"] = _base_sys_hash
            if _style_static:
                _sec_hashes["style_static"] = short_hash(_style_static)
            if _ext_stable:
                _sec_hashes["ext_stable"] = short_hash("\n".join(_ext_stable))
            _sys_hash, _changed_secs = _tracker.check(
                umo,
                doc.id,
                (is_private, eff_mode, bool(eff_nsfw), bool(eff_yandere),
                 _model_name, bool(_style_static), _private_think_on),
                req.system_prompt or "",
                _sec_hashes,
            )
            if _changed_secs:
                logger.warning(
                    f"[chatcore_neo] 前缀缓存指纹异常变动 umo={umo!r} persona={doc.id!r} "
                    f"hash={_sys_hash} 变动段={_changed_secs}")

            # 图片转述：框架在 build_main_agent 阶段就把 `<image_caption>` 注入了
            # `extra_user_content_parts`，但它自己只打 DEBUG，日志里看不见结果。
            # 这里把转述原文捞出来打 INFO，用于确认转述是否真的生效。
            self._log_image_caption(req, umo)

            # 请求主代理（注入完成、真正发出去之前的最后一站）
            try:
                _trim_info = f" 预算裁剪={result.trimmed_parts}" if result.trimmed_parts else ""
                logger.info(
                    f"[chatcore_neo] 请求主代理 umo={umo!r} persona={doc.id!r} "
                    f"uid={uid!r} 消息={msg[:50]!r} "
                    f"system_prompt={len(req.system_prompt or '')}字符 "
                    f"sys_hash={_sys_hash} 动态={result.dynamic_bytes}B "
                    f"上下文={len(req.contexts or [])}条 "
                    f"召回记忆={len(memories)}条 "
                    f"引用块={'有' if quote_block else '无'} "
                    f"合并提示={'有' if merge_notice else '无'} "
                    f"状态=好感{st.affection}/淫乱{st.lewdness}/"
                    f"恶堕{st.depravity}/情绪{st.emotion}{_trim_info}")
            except Exception as _e:
                logger.debug(f"[chatcore_neo] 主代理日志失败: {_e!r}")

            # ⑤ 把本轮上下文传给 on_llm_response
            event.set_extra(X_UMO, umo)
            event.set_extra(X_PERSONA, doc.id)
            event.set_extra(X_UID, uid)
            event.set_extra(X_MEM_UID, mem_uid)
            event.set_extra(X_TIER, tier)
            event.set_extra(X_USER_MSG, event.message_str or "")
            # 登记本轮触发消息，供撤回取消匹配（仅在未撤回时写入）
            try:
                mid = _trig_mid or ("" if compat.is_simulated(event) else self._extract_event_mid(event))
                if self._is_recall_stopped(event, umo, mid):
                    logger.info(
                        f"[chatcore_neo] 撤回取消（装配完成前拦截） umo={umo!r} 消息={mid}"
                    )
                    if mid and self._active_triggers.get(umo) == mid:
                        self._active_triggers.pop(umo, None)
                    event.stop_event()
                    return
                if mid:
                    self._active_triggers[umo] = mid
            except Exception:
                pass
            # 结巴是一次性的：注入时可能已置位，这里确保落盘（群串门/群主动用中性态，绝不落盘覆盖）
            if st.stutter_done and not is_group_neutral:
                try:
                    self.state.save(umo, doc.id, uid, st)
                except Exception:
                    pass
            event.set_extra(X_INJECTED, True)
            self._last_parts = result.parts
        except Exception as e:
            self._stats["errors"] += 1
            self._last_error = repr(e)
            logger.warning(f"[chatcore_neo] 注入失败: {e!r}")

    @staticmethod
    def _sender_id(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_sender_id() or "")
        except Exception:
            return ""

    @staticmethod
    def _tool_bytes(contexts) -> int:
        if not isinstance(contexts, list):
            return 0
        n = 0
        for ctx in contexts:
            if isinstance(ctx, dict) and ctx.get("role") == "tool":
                c = ctx.get("content")
                n += len(c.encode("utf-8")) if isinstance(c, str) else 0
        return n

    def _short_label(self, umo: str) -> str:
        try:
            if "GroupMessage" in umo:
                n = self._group_names.get(umo)
                return str(n) if n else ("群" + umo.rsplit(":", 1)[-1])
            return "私聊"
        except Exception:
            return "会话"

    def _group_recent_block(self, umo: str, uid: str,
                            persona: str = "",
                            *, include_nsfw: bool = True) -> str:
        """同组 + 同用户 + **其他会话** + 窗口内最近几轮的原文。

        需求：甲在会话 a 说了一堆，然后到会话 b 说话时，b 的提示词里要能看到
        甲在 a 最近的 5 条（含 bot 当时怎么回的），且只算 1 小时内的。
        传入 `persona` 时只取同人格的跨会话近况，防止切换人格后串台。
        `include_nsfw=False` 时跳过 NSFW 回合产生的近况，避免污染全年龄群聊。
        """
        try:
            if not bool(self._cfg("group_recent_enabled", True)):
                return ""
            if not self.groups.in_group(umo):
                return ""
            gname = self.groups.group_of(umo)
            win_min = int(self._num(self._cfg("group_recent_window_min"), 60) or 60)
            lim = int(self._num(self._cfg("group_recent_limit"), 5) or 5)
            hits = self.group_journal.recent(
                gname, uid, exclude_umo=umo, window_sec=win_min * 60, limit=lim,
                persona=persona, include_nsfw=include_nsfw)
            if not hits:
                return ""
            if resolve_group_recent_mode(self.cfg_of()) == "pointer":
                logger.debug(f"[chatcore_neo] 组内近况薄指针注入 {len(hits)} 条（{gname}）")
                return build_group_recent_pointer(
                    hits, window_min=win_min, short_label_fn=self._short_label)
            cap = int(self._num(self._cfg("group_recent_max_chars"), 800) or 800)
            lines = [f"【同组近况｜其他会话】这个人最近在别处跟你说过"
                     f"（{win_min} 分钟内，最多 {lim} 条，按时间正序）："]
            for e in hits:
                ts = time.strftime("%H:%M", time.localtime(e["t"]))
                q = (e.get("q") or "").strip().replace("\n", " ")[:160]
                a = (e.get("a") or "").strip().replace("\n", " ")[:240]
                lines.append(f"· [{ts}]（{self._short_label(e['u'])}）")
                if q:
                    lines.append(f"  对方：{q}")
                if a:
                    lines.append(f"  你：{a}")
            text = "\n".join(lines)
            logger.debug(f"[chatcore_neo] 组内近况注入 {len(hits)} 条（{gname}）")
            return text[:cap]
        except Exception as e:
            logger.debug(f"[chatcore_neo] 组内近况组装失败: {e!r}")
            return ""

    @staticmethod
    def _append_dynamic(req: ProviderRequest, text: str, *,
                        strip_tag: str = "") -> None:
        """动态内容一律走 extra_user_content_parts + mark_as_temp()。

        不写 `req.prompt`：那会把注入烘焙进 user 消息并持久化累积
        （旧实现的血泪注释，lili_state/main.py:1906-1912）。
        """
        from astrbot.core.agent.message import TextPart
        parts = req.extra_user_content_parts
        if parts is None:
            parts = []
            req.extra_user_content_parts = parts
        part = TextPart(text=text).mark_as_temp()
        if strip_tag:
            setattr(part, "_ccn_strip_tag", strip_tag)
        parts.append(part)

    @staticmethod
    def _extract_image_captions(req: ProviderRequest) -> list[str]:
        """捞出框架注入的 `<image_caption>` 原文（可能有多个）。

        框架侧只有 `logger.debug`，全局 INFO 级别时完全不可见，所以这里
        主动读 `extra_user_content_parts`——只读不写，不违反注入纪律。
        """
        out: list[str] = []
        for part in (req.extra_user_content_parts or []):
            text = getattr(part, "text", None)
            if not isinstance(text, str) or "<image_caption>" not in text:
                continue
            for seg in text.split("<image_caption>")[1:]:
                body = seg.split("</image_caption>")[0].strip()
                if body:
                    out.append(body)
        return out

    def _log_image_caption(self, req: ProviderRequest, umo: str) -> None:
        """把图片转述模型的输出打出来；有图却没转述时给一条告警。"""
        try:
            caps = self._extract_image_captions(req)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 读取图片转述失败: {e!r}")
            return
        if caps:
            for i, cap in enumerate(caps, 1):
                logger.info(
                    f"[chatcore_neo] 图片转述·结果 umo={umo!r} "
                    f"第{i}/{len(caps)}张 {len(cap)}字：{cap}")
            return
        try:
            marks = [
                p for p in (req.extra_user_content_parts or [])
                if isinstance(getattr(p, "text", None), str)
                and "Image Attachment" in p.text
            ]
        except Exception:
            marks = []
        if marks:
            logger.warning(
                f"[chatcore_neo] 本轮含图片但未收到转述（框架未注入 "
                f"<image_caption>）：umo={umo!r} 图片标记={len(marks)} 条")

    # -------------------------------------------------------------- 流式工具边界
    @filter.on_using_llm_tool()
    async def on_using_llm_tool(self, event: AstrMessageEvent, tool,
                                tool_args: dict | None = None) -> None:
        """工具即将执行 —— 此刻本轮的 LLM 输出已经完整。

        把攒在分段器里的段落立刻发出去，否则工具跑多久、前面那段话就卡多久。
        框架自带的 `type="break"` 分段信号只在 `show_tool_use_status=True`
        时才发（`astr_agent_run_util.py:219`），线上是 False，拿不到，所以靠
        这个 hook 兜。

        `sp.flush()` 与 `sp.feed()` 都是同步方法，调用间不会撕裂；这里只是
        在消费循环 `await` 发送的间隙插入一次 flush，**最多把一句话切成两段，
        绝不丢字**（对比：曾用后台 pump + 队列来"叫醒"，线上出现少收，已回退）。
        """
        st = event.get_extra(X_STREAM_BOUNDARY)
        if not isinstance(st, dict):
            return
        try:
            _tname = str(getattr(tool, "name", "") or "").strip()
            await st["flush"](tool=True, tool_names=([_tname] if _tname else None))
        except Exception:
            pass

    # ------------------------------------------------------------------ 状态更新
    @filter.on_llm_response(priority=90)
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        try:
            self.set_inst(str(event.unified_msg_origin or ""))
        except Exception:
            pass
        if not self._cfg("enabled", True):
            return
        if compat.should_skip_side_effects(event):
            return
        if not event.get_extra(X_INJECTED, False):
            return
        try:
            umo = event.get_extra(X_UMO)
            pid = event.get_extra(X_PERSONA)
            uid = event.get_extra(X_UID, "")
            mem_uid = event.get_extra(X_MEM_UID, "") or uid
            user_msg = event.get_extra(X_USER_MSG, "")
            if not umo or not pid:
                return
            st = self.state.load(umo, pid, uid)
            # 流式实际发出的全文对齐：上游在流末尾判 content_filter 时，框架只把
            # 最终那家（fallback）的 completion_text 交回来，用户先看到的前一段
            # 不在里面。以「真正发出去的」为准，否则状态日志/长期记忆会缺一段
            # （2026-12-12 蕾米埃尔 15:03：强强 3 段 + 回退 4 段）。
            _sent_full = str(event.get_extra(X_STREAM_SENT_TEXT, "") or "")
            _cur_len = len(str(resp.completion_text or ""))
            if sent_text_should_replace(str(resp.completion_text or ""), _sent_full):
                resp.completion_text = _sent_full
                event.set_extra("_ccn_sync_assistant_text", _sent_full)
                logger.warning(
                    f"[chatcore_neo] 流式全文对齐 completion_text："
                    f"框架 {_cur_len} 字 → 实发 {len(_sent_full)} 字"
                    f"　umo={umo!r}")
            _orig_txt = str(resp.completion_text or "")
            _split_changed = False
            try:
                _clean, _inner = split_inner_thoughts(_orig_txt)
                if _inner:
                    resp.completion_text = _clean
                    _split_changed = True
                    _payload = "\n".join(_inner)
                    _base = str(getattr(resp, "reasoning_content", "") or "")
                    try:
                        resp.reasoning_content = (
                            (_base + "\n" + _payload) if _base.strip() else _payload)
                    except Exception:
                        # 少数 provider 的 LLMResponse 可能不让写这个字段
                        pass
                    logger.info(
                        f"[chatcore_neo] 内心思考已移出正文 {len(_payload)} 字"
                        f"（归入 reasoning）　umo={umo!r} persona={pid!r}")
            except Exception as e:
                logger.debug(f"[chatcore_neo] 内心思考归位失败: {e!r}")
            if _split_changed:
                event.set_extra("_ccn_sync_assistant_text", str(resp.completion_text or ""))
                event.set_extra("_ccn_sync_assistant_think", str(getattr(resp, "reasoning_content", "") or ""))
            # 诊断：流式实际收到的字符数 vs 框架最终给出的文本。前者更少就是
            # "有内容没送到用户眼前"（用户看到的是半句话）。这条 WARN 只在
            # 真发生不一致时出现，平时零噪音 —— 排查时不必再靠对照状态文件。
            _recv = event.get_extra(X_STREAM_RECV)
            _final = resp.completion_text or ""
            if isinstance(_recv, int):
                _diff = int(_recv) - len(_final)
                if _diff < 0:
                    logger.warning(
                        f"[chatcore_neo] 流式少收 {-_diff} 字"
                        f"（流式收到 {_recv} / 框架最终 {len(_final)}）"
                        f"　umo={umo!r} 结尾={_final[-30:]!r}")
                elif _diff > 0:
                    # 流式收到比框架最终多：provider 在流末尾报错/被判过滤，
                    # 或发生过回退拼接 —— 多出的那段用户已经看见了。
                    logger.warning(
                        f"[chatcore_neo] 流式多收 {_diff} 字"
                        f"（流式收到 {_recv} / 框架最终 {len(_final)}）"
                        f"　umo={umo!r} 结尾={_final[-30:]!r}")
            # 主动消息/戳一戳回应是**合成事件**：没有真实用户发言。
            # 历史里只留 bot 的回复（append_assistant），绝不把
            # SIMULATED_USER_TEXT 当成用户消息写进账号（污染状态/记忆），
            # 印象 msg_count 也只计真实用户轮。
            simulated = compat.is_simulated(event)
            is_banter = simulated and (compat.simulated_source(event) == "banter")
            _final_trimmed = (_final or "").strip()
            if event.get_extra(X_SILENT_NOP, False) or is_silent_nop(_final_trimmed):
                if is_banter:
                    try:
                        _bctx = event.get_extra(X_BANTER_CTX) or {}
                        _gid_nop = str(_bctx.get("group_id") or self._group_id_of_umo(umo))
                        _sid_nop = str(_bctx.get("session_id") or "")
                        self.banter.finish_session(_gid_nop, session_id=_sid_nop, reason="nop")
                    except Exception:
                        pass
                try:
                    self.attention.record_soft_miss(umo)
                except Exception:
                    pass
                try:
                    self._interject_release(event, umo)
                except Exception:
                    pass
                logger.info(f"[chatcore_neo] 主模型主动静默 [[NOP]]，跳过状态/记忆写入 umo={umo!r}")
                return
            if not simulated and event.get_extra(X_NSFW, False):
                try:
                    self._nsfw_state.on_assistant_reply(umo, _final)
                except Exception as e:
                    logger.warning(f"[chatcore_neo] 动态 NSFW 回复续期失败: {e!r}")
            # 本轮回复完成：把已回应的消息从连发桶移出，防 8s 内追问误合并
            if not simulated and user_msg:
                try:
                    self.merge.mark_replied(umo, uid=mem_uid, text=user_msg)
                except Exception:
                    pass
            # 群聊把 bot 自己的回复简短写入 _live（供 Judge/Intent 看上下文；_live_text 对主模型跳过）
            try:
                if (not event.is_private_chat() and _final_trimmed
                        and not bool(event.get_extra(X_REFUSED_TURN, False))):
                    _self_id = ""
                    try:
                        _self_id = str(event.get_self_id() or "")
                    except Exception:
                        pass
                    _bdoc = self.personas.get(pid)
                    _bname = _bdoc.display_name if _bdoc is not None else pid
                    _safe_bot_txt = strip_marker_tokens(_final_trimmed).replace("\r", " ").replace("\n", " ")[:160]
                    if _safe_bot_txt:
                        _buf = self._live.setdefault(umo, [])
                        _buf.append({"u": _self_id, "n": _bname, "t": _safe_bot_txt,
                                     "ts": int(time.time()), "is_bot": True})
                        _cutoff = time.time() - self._LIVE_WINDOW
                        _buf[:] = [x for x in _buf if x["ts"] >= _cutoff][-self._LIVE_LIMIT:]
            except Exception:
                pass
            if is_banter:
                try:
                    _bctx = event.get_extra(X_BANTER_CTX) or {}
                    _gid_b = str(_bctx.get("group_id") or self._group_id_of_umo(umo))
                    _sid_b = str(_bctx.get("session_id") or "")
                    _refused_b = bool(event.get_extra(X_REFUSED_TURN, False))
                    _clean_b = strip_marker_tokens(_final_trimmed).strip()
                    if _refused_b or not _clean_b:
                        self.banter.finish_session(
                            _gid_b, session_id=_sid_b, reason="refused_or_empty")
                    else:
                        _peers_b = self._banter_group_peers(_gid_b)
                        _next_plan = self.banter.on_turn_completed(
                            _gid_b, _sid_b, inst_of_umo(umo), _clean_b, _peers_b)
                        if _next_plan is not None:
                            self._schedule_banter_plan(_next_plan)
                except Exception as _be:
                    logger.warning(f"[chatcore_neo] 群聊串门推进异常: {_be!r}")
                return
            active_costars = [
                str(x).strip()
                for x in (event.get_extra(X_COSTARS) or [])
                if str(x).strip() and str(x).strip() != pid
            ]
            spoke_map: dict[str, str] = {}
            if active_costars:
                _name_to_pid: dict[str, str] = {}
                for _ap in [pid, *active_costars]:
                    _ad = self.personas.get(_ap)
                    if _ad is not None:
                        if _ad.display_name:
                            _name_to_pid[_ad.display_name] = _ap
                        _name_to_pid[_ad.id] = _ap
                    else:
                        _name_to_pid[_ap] = _ap
                spoke_map = split_reply_by_speaker(
                    resp.completion_text or "", _name_to_pid, default_pid=pid)

            main_spoke = (not active_costars) or (pid in spoke_map)
            # 修复全员静默纯动作轮（或未署名的非空现场轮）短期状态/日志整轮蒸发：
            # 此时 spoke_map 为空，但主角仍需记录本轮用户消息与现场动作，不向 group_journal 写假台词。
            _silent_scene_turn = bool(
                active_costars and not spoke_map and (resp.completion_text or "").strip()
            )
            _record_main = main_spoke or _silent_scene_turn
            main_log_reply = (
                spoke_map.get(pid, "") if main_spoke and active_costars
                else (resp.completion_text or "") if _record_main
                else ""
            )
            if main_log_reply and has_marker_tokens(main_log_reply):
                _stripped_log = strip_marker_tokens(main_log_reply)
                if _stripped_log:
                    main_log_reply = _stripped_log

            _en_aff = bool(self._cfg("enable_affection", True))
            _en_lewd = bool(self._cfg("enable_lewdness", True)) and bool(event.get_extra(X_NSFW, False))
            if _record_main:
                st.update(main_log_reply, user_msg,
                          enable_affection=_en_aff,
                          enable_lewdness=_en_lewd)

            # 印象的 uid 与轮数**只对真实用户轮有意义**
            imp_uid = ""
            imp_count = 0
            if not simulated and _record_main:
                imp_uid = (event.get_extra(X_IMP_UID, "")
                           or self._impression_uid(event, uid, umo, persona_id=pid))
                try:
                    imp = self.state.load_impression(imp_uid)
                    imp["msg_count"] = int(imp.get("msg_count", 0) or 0) + 1
                    self.state.save_impression(imp_uid, imp)
                    imp_count = imp["msg_count"]
                except Exception:
                    imp_count = 0

            _refused = bool(event.get_extra(X_REFUSED_TURN, False))
            _keep_refusal = bool(self._cfg("save_refusal_to_history", False))
            if self._cfg("save_conversation_log", True):
                if not simulated and _record_main:
                    st.append_user(self._store_user_msg(user_msg), uid)
                if self._cfg("save_bot_state_to_history", True) and not (
                        _refused and not _keep_refusal) and main_log_reply:
                    st.append_assistant(
                        self._thought(st, main_log_reply),
                        content=main_log_reply)
                elif _refused and not _keep_refusal:
                    logger.info(
                        "[chatcore_neo] 拒答未落历史（防自我锚点）"
                        f"　umo={umo!r}")
                st.groom(
                    _int_or(self._cfg("max_history_count"), 30),
                    _int_or(self._cfg("history_timeout_seconds"), 600))
            self.state.save(umo, pid, uid, st)
            self._stats["state_updates"] += 1
            try:
                self.attention.record_reply(umo)
            except Exception:
                pass

            if bool(self._cfg("debug", False)):
                logger.info(f"[chatcore_neo] {st.snapshot()}")

            # 副人格印象平权：本轮实际开口的副人格同样记录各自对话日志并推进印象总结
            costar_imp_tasks: list[tuple[str, str, list[dict], int]] = []
            if active_costars and not simulated:
                _max_hist = _int_or(self._cfg("max_history_count"), 30)
                _hist_to = _int_or(self._cfg("history_timeout_seconds"), 600)
                for _cid in active_costars:
                    _creply = spoke_map.get(_cid, "")
                    if not _creply:
                        continue
                    if has_marker_tokens(_creply):
                        _creply = strip_marker_tokens(_creply) or _creply
                    _cdoc = self.personas.get(_cid)
                    if _cdoc is None:
                        continue
                    _co_st = self.state.load(umo, _cid, uid)
                    _co_st.update(_creply, user_msg,
                                  enable_affection=_en_aff,
                                  enable_lewdness=_en_lewd)
                    if self._cfg("save_conversation_log", True):
                        _co_st.append_user(self._store_user_msg(user_msg), uid)
                        if self._cfg("save_bot_state_to_history", True) and not (
                                _refused and not _keep_refusal):
                            _co_st.append_assistant(
                                self._thought(_co_st, _creply),
                                content=_creply)
                        _co_st.groom(_max_hist, _hist_to)
                    self.state.save(umo, _cid, uid, _co_st)
                    _c_imp_uid = self._impression_uid(
                        event, uid, umo, persona_id=_cid)
                    _c_imp_count = 0
                    try:
                        _c_imp = self.state.load_impression(_c_imp_uid)
                        _c_imp["msg_count"] = int(_c_imp.get("msg_count", 0) or 0) + 1
                        self.state.save_impression(_c_imp_uid, _c_imp)
                        _c_imp_count = _c_imp["msg_count"]
                    except Exception:
                        _c_imp_count = 0
                    if _c_imp_count:
                        costar_imp_tasks.append((
                            _c_imp_uid, _cdoc.display_name,
                            list(_co_st.conversation_log), _c_imp_count))

            # 记忆写入放后台任务，不阻塞本轮回复；合成事件无真实用户消息，跳过。
            _refused_final = bool(event.get_extra(X_REFUSED_TURN, False))
            _mem_tier = str(event.get_extra(X_TIER, "") or "")
            _turn_nsfw = bool(event.get_extra(X_NSFW, False))
            if (self.memory.available and user_msg.strip() and not simulated
                    and not _refused_final):
                if active_costars:
                    _participating = self._costar_participating(
                        [pid, *active_costars], spoke_map,
                        user_msg, resp.completion_text or "", default_pid=pid)
                    _sp_names = [self._pname(p) for p in [pid, *active_costars]]
                    _sp_transcript = format_speaker_transcript(
                        resp.completion_text or "", _sp_names,
                        main_name=self._pname(pid))
                    self._spawn(self._remember_multi(
                        umo, _participating, mem_uid, user_msg,
                        resp.completion_text or "", _sp_transcript,
                        event.get_sender_name() or "", spoke_map=spoke_map,
                        tier=_mem_tier, nsfw=_turn_nsfw))
                else:
                    self._spawn(self._remember(
                        umo, pid, mem_uid, user_msg, resp.completion_text or "",
                        event.get_sender_name() or "", tier=_mem_tier,
                        nsfw=_turn_nsfw))

            # 印象总结同样后台化（到轮数阈值才真的跑）。
            _doc = self.personas.get(pid)
            if _doc is not None and imp_count and main_spoke:
                self._spawn(self.impressions.maybe_update(
                    umo, imp_uid, _doc.display_name,
                    st.conversation_log, imp_count))
            for _c_uid, _c_name, _c_log, _c_cnt in costar_imp_tasks:
                self._spawn(self.impressions.maybe_update(
                    umo, _c_uid, _c_name, _c_log, _c_cnt))

            # 同群 Bot 间低概率顺嘴接茬（纯情绪 + 随机数，不依赖 OneBot 回显）
            if not event.is_private_chat() and not simulated and not _refused_final and _final_trimmed:
                try:
                    _gid_c = self._group_id_of_umo(umo)
                    if _gid_c and self.banter.is_enabled(_gid_c):
                        _clean_c = strip_marker_tokens(_final_trimmed).strip()
                        if _clean_c:
                            _peers_c = self._banter_group_peers(_gid_c)
                            _chime_plan = self.banter.try_start_chime_in(
                                _gid_c, inst_of_umo(umo), _clean_c, _peers_c)
                            if _chime_plan is not None:
                                self._schedule_banter_plan(_chime_plan)
                except Exception as _ce:
                    logger.debug(f"[chatcore_neo] 群聊串门接茬判定异常: {_ce!r}")
        except Exception as e:
            self._stats["errors"] += 1
            self._last_error = repr(e)
            logger.warning(f"[chatcore_neo] 状态更新失败: {e!r}")

    # ---------------------------------------------------------------- 风格库
    #
    # 只在「露骨内容规范」已经进了 system prompt 的轮次里生效——那条规范只有
    # NSFW 会话才会被装配，因此拿它当判据，不用另造一套开关。
    # 注入内容全部来自 data/plugin_data/chatcore_neo/style_bank.json（管理页可改）。

    def _style_bank_path(self) -> str:
        return str(paths.STYLE_BANK)

    def _style_split_blocks(self, req, umo: str, event, nsfw: bool | None = None,
                            model: str | None = None) -> tuple[str, str]:
        """返回 (静态规则卡+词表, 动态样例块)，各自进前缀与动态段以保 KV Cache 命中。"""
        try:
            if not bool(self.config.get("style_bank_enabled", True)):
                return "", ""
            sp = str(getattr(req, "system_prompt", "") or "")
            if nsfw is True:
                pass
            elif nsfw is False:
                return "", ""
            elif "露骨内容规范" not in sp and "已启用露骨内容模式" not in sp:
                return "", ""
            kw_raw = str(self.config.get("style_bank_model_keywords", "deepseek") or "")
            for _sep in ("，", "；", ";", "\n", "\r", "\t", " "):
                kw_raw = kw_raw.replace(_sep, ",")
            kws = [k.strip().lower() for k in kw_raw.split(",") if k.strip()]
            if kws:
                m = str(model or "").lower()
                if (not m) or (not any(k in m for k in kws)):
                    return "", ""

            bank_path = self._style_bank_path()
            bank = style_mod.load(bank_path)
            if not bank:
                import os as _os
                if _os.path.exists(bank_path) and _os.path.getsize(bank_path) > 2 \
                        and not getattr(self, "_style_broken_warned", False):
                    self._style_broken_warned = True
                    logger.warning(
                        f"[chatcore_neo] 风格库文件存在但解析失败，已跳过：{bank_path}")
                return "", ""
            limit = int(self.config.get("style_bank_exemplars", 2) or 0)
            cap = int(self.config.get("style_bank_max_chars", 900) or 900)
            static_blk = style_mod.render_static(bank, cap)
            dyn_blk = ""
            if limit > 0:
                text = str(getattr(event, "message_str", "") or "")
                tags = style_mod.detect_tags(text)
                _plot_active = False
                try:
                    _ps = getattr(self, "_nsfw_plot", None)
                    _plot_active = bool(_ps and _ps.get(umo))
                except Exception:
                    _plot_active = False
                if tags or _plot_active or not bool(bank.get("only_adult", False)):
                    picks = style_mod.select(bank, tags, limit)
                    ex_cap = max(200, cap - len(static_blk)) if cap > 0 else 0
                    dyn_blk = style_mod.render_exemplars(picks, ex_cap)
            if static_blk or dyn_blk:
                self._stats["style_injected"] = self._stats.get("style_injected", 0) + 1
            return static_blk, dyn_blk
        except Exception:
            if not getattr(self, "_style_warned", False):
                self._style_warned = True
                logger.warning("[chatcore_neo] 风格库注入失败，已跳过（只提示一次）", exc_info=True)
            return "", ""

    def _style_inject(self, req, umo: str, event, nsfw: bool | None = None,
                      model: str | None = None) -> None:
        """兼容旧调用点的薄包装。"""
        static_blk, dyn_blk = self._style_split_blocks(
            req, umo, event, nsfw=nsfw, model=model)
        if static_blk:
            sp = str(getattr(req, "system_prompt", "") or "")
            req.system_prompt = (sp + "\n\n" + static_blk) if sp else static_blk
        if dyn_blk:
            self._append_dynamic(req, dyn_blk)

    def _resolve_req_model(self, req: ProviderRequest, umo: str) -> str:
        """获取本轮实际使用的对话模型名。"""
        try:
            m = str(getattr(req, "model", "") or "").strip()
        except Exception:
            m = ""
        if m:
            return m
        try:
            prov = resolve_using_provider(self.context, umo)
            getter = getattr(prov, "get_model", None)
            if callable(getter):
                return str(getter() or "").strip()
        except Exception:
            pass
        return ""

    def _spawn(self, coro) -> None:
        """后台任务统一入口：留下引用，避免被 GC 提前回收。"""
        try:
            task = asyncio.create_task(coro)
        except RuntimeError:
            return
        self._mem_tasks.add(task)

        def _done(t) -> None:
            self._mem_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                # 旧写法只 discard：异常要等 GC 时由 asyncio 无上下文地打一句
                # "Task exception was never retrieved"，定位不到是哪个会话。
                try:
                    self._stats["errors"] += 1
                    self._last_error = repr(exc)
                except Exception:
                    pass
                logger.warning(f"[chatcore_neo] 后台任务异常: {exc!r}")

        task.add_done_callback(_done)

    def _persona_labels(self) -> dict[str, str]:
        """pid → 显示名，供记忆召回标注"来源人格"。"""
        try:
            return {d.id: d.display_name for d in self.personas.all()}
        except Exception:
            return {}

    def _world_role(self, pid: str) -> str:
        """人格在世界观中对 Tier 1 核心对话对象的称谓（如「管理员」「开拓者」）。"""
        try:
            d = self.personas.get(pid)
            return str(getattr(d, "world_role", "") or "").strip() if d else ""
        except Exception:
            return ""

    def _tier1_uids_for(self, umo: str) -> set[str]:
        """收集本会话（及同记忆组各实例）的 Tier 1 特权用户 uid。"""
        out: set[str] = set()
        try:
            u = self.privilege.uid_for(umo)
            if u:
                out.add(u)
            if self.groups.in_group(umo):
                g = self.groups.group_of(umo)
                for m in self.groups.members(g):
                    mu = self.privilege.uid_for(m)
                    if mu:
                        out.add(mu)
        except Exception:
            pass
        return out

    def _persona_desc(self, pid: str) -> str:
        """构造总结代理用的角色身份描述。

        第一人称记忆的前提是总结代理知道"我"是谁：这里给出角色名、
        人设简介与一段人设摘录；找不到人格时返回空串（退化通用口吻）。
        注意：`d.world_role` 是对方（Tier 1）的称谓，绝不能写成角色自己的身份。
        """
        try:
            d = self.personas.get(pid)
        except Exception:
            return ""
        if d is None:
            return ""
        parts = [f"你扮演的角色是「{d.display_name}」"]
        desc = str((getattr(d, "skill_frontmatter", None) or {}).get("description") or "").strip()
        if desc:
            parts.append(f"角色定位：{desc[:220]}")
        body = (d.skill_body or "").strip()
        if body:
            parts.append("角色人设摘录（帮助把握口吻）：\n" + body[:300])
        return "\n".join(parts)

    def _costar_participating(self, active_pids: list[str],
                              spoke_map: dict[str, str],
                              user_msg: str, reply: str,
                              *, default_pid: str = "") -> list[str]:
        """筛选本轮实际参与的激活人格（开口说话 或 被明确提及）。"""
        haystack = f"{user_msg or ''}\n{reply or ''}"
        out: list[str] = []
        for p in active_pids:
            if not p or p in out:
                continue
            if p in spoke_map:
                out.append(p)
                continue
            d = self.personas.get(p)
            if d is None:
                continue
            names = [d.display_name, *(getattr(d, "aliases", None) or ())]
            if any(str(nm).strip() and len(str(nm).strip()) >= 2
                   and str(nm).strip() in haystack for nm in names):
                out.append(p)
        if not out and default_pid:
            out.append(default_pid)
        return out

    async def _maybe_refix_degraded(self, key: str, umo: str,
                                    t1_uids: set[str]) -> None:
        """总结模型刚刚正常跑通时，顺手把本库里遗留的 1 条降级记忆补量化。"""
        try:
            from .core.memory.service import is_degraded_atom
            atoms = list(self.memory.store.load(key))
            target = next((a for a in atoms if is_degraded_atom(a)), None)
            if target is None:
                return
            apid = str(target.persona or "")
            res = await self.memory.refix_atom(
                key, target.id, umo=umo,
                persona_desc=self._persona_desc(apid) if apid else "",
                tier_role=self._world_role(apid) if apid else "",
                tier1_uids=t1_uids)
            if res and not res.get("error"):
                logger.info(
                    f"[chatcore_neo] 自动补量化降级记忆成功 id={target.id!r} "
                    f"persona={apid!r} 事实={res.get('facts', 0)}")
        except Exception as e:
            logger.debug(f"[chatcore_neo] 自动补量化降级记忆跳过: {e!r}")

    async def _remember_multi(self, umo: str, pids: list[str], uid: str,
                              user_msg: str, reply: str,
                              speaker_reply: str,
                              user_name: str = "",
                              spoke_map: dict[str, str] | None = None,
                              tier: str = "",
                              nsfw: bool = False) -> None:
        """多人同台共享现场记录：缓冲只存 1 份，按各自第一人称并发固化。"""
        try:
            clean_pids = [p for p in dict.fromkeys(pids) if p]
            if not clean_pids:
                return
            key = self.groups.group_of(umo)
            self.memory.note_turn(
                key, user_msg, reply,
                persona=clean_pids[0], uid=uid, user_name=user_name,
                tier=tier, personas=clean_pids, speaker_reply=speaker_reply,
                source_umo=umo, nsfw=nsfw)
            if self.groups.in_group(umo):
                # 只写入本轮真正开口的角色自己的台词，沉默副人格不继承全员回复
                smap = spoke_map or {}
                for p in clean_pids:
                    own_reply = strip_marker_tokens(smap.get(p, "")).strip()
                    if not own_reply:
                        continue
                    try:
                        self.group_journal.add(
                            key, umo, uid, user_msg, own_reply,
                            persona=p, nsfw=nsfw)
                    except Exception as e:
                        logger.debug(f"[chatcore_neo] 组内近况写入失败: {e!r}")
            t1_uids = self._tier1_uids_for(umo)
            due = [p for p in clean_pids
                   if self.memory.should_consolidate(key, persona=p, source_umo=umo)]
            if due:
                results = await asyncio.gather(*(
                    self.memory.consolidate(
                        key, session_id=key, persona_id=p, umo=umo,
                        source_umo=umo,
                        persona_desc=self._persona_desc(p),
                        self_name=self._pname(p),
                        tier_role=self._world_role(p),
                        tier1_uids=t1_uids)
                    for p in due
                ), return_exceptions=True)
                any_ok = False
                for p, r in zip(due, results):
                    if isinstance(r, dict) and r:
                        if not r.get("degraded"):
                            any_ok = True
                        logger.info(
                            f"[chatcore_neo] 多人格记忆固化({p}): "
                            f"{r['facts']} 条事实 / {len(r['topics'])} 个话题"
                            + ("（降级）" if r.get("degraded") else ""))
                if any_ok:
                    await self._maybe_refix_degraded(key, umo, t1_uids)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 多人格记忆写入失败: {e!r}")

    async def _remember(self, umo: str, pid: str, uid: str,
                        user_msg: str, reply: str,
                        user_name: str = "", tier: str = "",
                        nsfw: bool = False) -> None:
        """把一轮对话写进记忆。用独立流程，绝不碰主对话的 req。

        记忆按**记忆组键**写入，因此归入同一组的多个会话共享记忆；
        但待固化缓冲按来源会话（`source_umo`）与人格分别攒窗固化，不混窗。
        """
        try:
            key = self.groups.group_of(umo)
            self.memory.note_turn(key, user_msg, reply, persona=pid, uid=uid,
                                  user_name=user_name, tier=tier,
                                  source_umo=umo, nsfw=nsfw)
            # 人格组：把这一轮记进跨会话近况（供组内**其他会话**下一轮参考）
            try:
                if self.groups.in_group(umo):
                    self.group_journal.add(key, umo, uid, user_msg, reply,
                                           persona=pid, nsfw=nsfw)
            except Exception as e:
                logger.debug(f"[chatcore_neo] 组内近况写入失败: {e!r}")
            # 攒够一个窗口才固化：固化会调 LLM 总结 + 抽取图谱 + 给条目补向量，
            # 不能每轮都做；按会话与人格计数，避免把切换前他人格或别的会话对话混进本轮记忆
            if self.memory.should_consolidate(key, persona=pid, source_umo=umo):
                t1_uids = self._tier1_uids_for(umo)
                r = await self.memory.consolidate(
                    key, session_id=key, persona_id=pid, umo=umo,
                    source_umo=umo,
                    persona_desc=self._persona_desc(pid),
                    tier_role=self._world_role(pid),
                    tier1_uids=t1_uids)
                if r:
                    logger.info(
                        f"[chatcore_neo] 记忆固化: {r['facts']} 条事实 / "
                        f"{len(r['topics'])} 个话题"
                        + ("（降级：总结不可用）" if r.get("degraded") else ""))
                    if not r.get("degraded"):
                        await self._maybe_refix_degraded(key, umo, t1_uids)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 记忆写入失败: {e!r}")

    def _thought(self, st, reply: str) -> str:
        """内心活动文本。`bot_thought_mode` 控制详略。"""
        from .core.state.model import build_thought
        short = (reply or "").strip().replace("\n", " ")[:40]
        # 三档与 WebUI 下拉选项一致：内心想法 / 简短 / 具体
        mode = str(self._cfg("bot_thought_mode", "简短") or "简短")
        if mode == "简短":
            return short or build_thought(st)
        if mode in ("具体", "详细"):      # 详细=旧写法，兼容
            return f"{build_thought(st)} | 回复「{short}」 | {st.snapshot()}"
        # 「内心想法」：自然语言感受，最省 token
        return f"{build_thought(st)} | 回复「{short}」"

    def _store_user_msg(self, user_msg: str) -> str:
        """按 `user_msg_max_chars` / `user_msg_store_mode` 处理要落日志的用户消息。"""
        t = (user_msg or "").strip()
        try:
            cap = int(self._cfg("user_msg_max_chars", 200) or 200)
        except (TypeError, ValueError):
            cap = 200
        mode = str(self._cfg("user_msg_store_mode", "总结") or "总结")
        if cap > 0 and len(t) > cap:
            if mode == "总结":
                return f"{t[:cap // 2]}…（共{len(t)}字）"
            return t[:cap]
        return t

    # ------------------------------------------------------------------ 持久化同步（C2）
    @filter.on_agent_done(priority=-50)
    async def on_agent_done(self, event: AstrMessageEvent,
                            run_context, response) -> None:
        """同步 on_llm_response 改写（内心思考剥离 / 拒答拦截）到 run_context.messages。"""
        try:
            self.set_inst(str(getattr(event, "unified_msg_origin", "") or ""))
        except Exception:
            pass
        if not self._cfg("enabled", True):
            return
        if not event.get_extra(X_INJECTED, False):
            return
        try:
            msgs = getattr(run_context, "messages", None)
            if not isinstance(msgs, list) or not msgs:
                return
            refused = bool(event.get_extra(X_REFUSED_TURN, False))
            sync_text = event.get_extra("_ccn_sync_assistant_text", None)
            sync_think = event.get_extra("_ccn_sync_assistant_think", None)
            target = None
            for m in reversed(msgs):
                if getattr(m, "role", None) == "assistant":
                    target = m
                    break
            if target is None or getattr(target, "tool_calls", None):
                return
            from astrbot.core.agent.message import TextPart, ThinkPart
            from .core.history_hygiene import DEFAULT_REFUSAL_PLACEHOLDER
            target_parts = list(getattr(target, "content", None) or [])
            has_target_markers = any(
                isinstance(p, TextPart) and has_marker_tokens(getattr(p, "text", "") or "")
                for p in target_parts
            )
            if not refused and sync_text is None and not has_target_markers:
                return
            new_parts = []
            if refused:
                new_parts.append(TextPart(text=DEFAULT_REFUSAL_PLACEHOLDER))
                target.content = new_parts
                return
            for p in target_parts:
                if isinstance(p, ThinkPart):
                    if sync_think is not None and not getattr(p, "encrypted", None):
                        new_parts.append(ThinkPart(think=str(sync_think)))
                    else:
                        new_parts.append(p)
                elif not isinstance(p, TextPart):
                    new_parts.append(p)
            if sync_think and not any(isinstance(x, ThinkPart) for x in new_parts):
                new_parts.insert(0, ThinkPart(think=str(sync_think)))
            if sync_text is not None:
                clean_sync = strip_marker_tokens(str(sync_text)) if has_marker_tokens(str(sync_text)) else str(sync_text)
                if clean_sync:
                    new_parts.append(TextPart(text=clean_sync))
            else:
                kept_texts = []
                for p in target_parts:
                    if isinstance(p, TextPart):
                        raw_t = str(getattr(p, "text", "") or "")
                        clean_t = strip_marker_tokens(raw_t) if has_marker_tokens(raw_t) else raw_t
                        if clean_t:
                            kept_texts.append(TextPart(text=clean_t))
                if kept_texts:
                    new_parts.extend(kept_texts)
                else:
                    new_parts.extend(p for p in target_parts if isinstance(p, TextPart))
            target.content = new_parts
        except Exception as e:
            logger.debug(f"[chatcore_neo] on_agent_done 历史同步失败: {e!r}")

    # ------------------------------------------------------------------ 会话重置
    @filter.after_message_sent()
    async def on_after_message_prune_reasoning(self, event: AstrMessageEvent):
        """可选：发信后把刚落库的思考块删掉（默认关，见 `_prune_saved_reasoning`）。

        **默认不删**：思考留在库里，方便回看模型当时在想什么。
        污染由请求侧的 `strip_history_reasoning` 负责 —— 库里有、但绝不回灌。
        """
        try:
            self.set_inst(str(event.unified_msg_origin or ""))
        except Exception:
            pass
        if not bool(self._cfg("prune_saved_reasoning", False)):
            return
        try:
            if compat.should_skip_side_effects(event):
                return
            await self._prune_saved_reasoning(event.unified_msg_origin)
        except Exception as e:
            # 卫生动作失败不影响正常发信，只留 debug 痕迹
            logger.debug(f"[chatcore_neo] 落盘思考块清理失败: {e!r}")

    @filter.after_message_sent()
    async def on_after_message(self, event: AstrMessageEvent):
        try:
            self.set_inst(str(event.unified_msg_origin or ""))
        except Exception:
            pass
        """响应框架的 /reset 会话清空信号，避免 reset 后串记忆。

        框架**只会**清掉 LLM 侧的历史（`req.contexts`）；chatcore_neo 自己还
        维护了若干**每会话**的运行时数据，不清就会出现"reset 了却还记得"：
          * `_live`：群聊近期发言流水（注入为「群里最近发言」）—— 群聊里最
            直接的"记得上下文"，实测 reset 后仍会引用 reset 前的群消息；
          * `merge`：待合并批次（注入为「用户连发消息」）；
          * `memory._pending`：尚未固化的轮次（下次固化会写成记忆）；
          * `attention`：注意力/冷却状态，以及若干 umo 键的节流表；
          * `costars`：多人格同台的副人格列表（属会话上下文，reset 一并清掉）。

        长期记忆与印象是**跨会话持久**的，不属于会话上下文，仍走
        `/persona forget` 与 WebUI 各自的入口。
        """
        try:
            if not event.get_extra("_clean_group_context_session", False):
                return
            umo = event.unified_msg_origin
            # 注意：**先判断是不是本插件自己在「切人格」时顺手清理群上下文**。
            # 如果是 `/reset` 或 `/new` 触发的，同步把 `_session_convs` 里当前
            # 人格的 cid 指针刷新到最新的 curr_cid；如果只是本插件切人格清理
            # 群上下文流水，切忌删掉刚切换过去的状态。
            if event.get_extra("_ccn_persona_switch_clean", False):
                return
            # 运行时缓存的清理与人格是否存在无关，先无条件清一遍
            self._clear_session_caches(umo)
            doc = self._persona_for(umo)
            if doc is not None:
                # 与 on_llm_request 保持一致：**私聊的 uid 必须是空串**。
                # 私聊状态存在 `{umo}/{persona}.json`，群聊才带 uid 子目录；
                # 这里无条件取 sender_id 会写到另一个文件，于是 /reset 看似
                # "已重置"却对真实状态毫无影响，还留下幽灵文件。
                is_private = event.is_private_chat()
                uid = "" if is_private else self._sender_id(event)
                st = self.state.load(umo, doc.id, uid)
                st.emotion = 100
                st.conversation_log = []
                st.stutter_done = False
                self.state.save(umo, doc.id, uid, st)
                # 同步框架 /new 或 /reset 后的新 cid 到当前人格映射
                conv_mgr = self._conv_mgr()
                if conv_mgr is not None:
                    try:
                        cid = str(await conv_mgr.get_curr_conversation_id(umo) or "")
                        if cid:
                            raw = self._session_convs.get(umo)
                            rec = dict(raw) if isinstance(raw, dict) else {}
                            convs = dict(rec.get("convs") or {}) if isinstance(rec.get("convs"), dict) else {}
                            convs[doc.id] = cid
                            self._session_convs.set(umo, {"last": doc.id, "convs": convs})
                    except Exception:
                        pass
            logger.info(f"[chatcore_neo] 会话已重置: {umo}")
        except Exception as e:
            logger.debug(f"[chatcore_neo] 会话重置处理失败: {e!r}")

    def _clear_session_caches(self, umo: str) -> None:
        """清掉某会话**所有**插件自维护的运行时上下文（/reset 用）。

        每一项单独 try：任何一项失败都不该阻断其余清理（/reset 必须彻底）。
        """
        for name, action in (
            ("_live", lambda: self._live.pop(umo, None)),
            ("merge", lambda: self.merge.cancel(umo)),
            ("attention", lambda: self.attention.reset(umo)),
            ("interject", lambda: self.interject.clear_runtime_state(umo)),
            ("costars", lambda: self._set_costars(umo, [])),
            ("memory._pending", lambda: self.memory.drop_pending(
                self.groups.group_of(umo), source_umo=umo)),
        ):
            try:
                action()
            except Exception as e:
                logger.debug(f"[chatcore_neo] reset 清 {name} 失败: {e!r}")
        for attr in ("_intent_last", "_active_triggers",
                     "_persona_switch_notice"):
            try:
                getattr(self, attr).pop(umo, None)
            except Exception:
                pass
        try:
            for k in [k for k in list(self._recalled_mids) if k and k[0] == umo]:
                self._recalled_mids.pop(k, None)
        except Exception:
            pass

    # ------------------------------------------------------------------ 世界工具
    @filter.llm_tool(name="world_list")
    async def world_list_tool(self, event: AstrMessageEvent, world: str = ""):
        """列出世界观资料，或列出某个世界观的文件树。

        想查设定但不知道有哪些世界/文件时先用这个工具。

        Args:
            world (string): 世界观 id；留空则列出全部世界观及体量
        """
        try:
            return world_mod.tool_world_list(world or "")
        except Exception as e:
            return f"world_list 失败：{e}"

    @filter.llm_tool(name="world_search")
    async def world_search_tool(self, event: AstrMessageEvent, query: str,
                                world: str = "", limit: int = 5):
        """在世界观资料里做关键词检索，返回命中文件、行号与片段。

        先检索判断相关性，再用 world_read 读具体行范围，不要一次读整份文件。

        Args:
            query (string): 检索关键词（可用空格分隔多个词）
            world (string): 限定某个世界观 id；留空则跨全部世界观
            limit (number): 最多返回多少条，默认 5
        """
        try:
            return world_mod.tool_world_search(query, world or "", limit or 5)
        except Exception as e:
            return f"world_search 失败：{e}"

    @filter.llm_tool(name="world_read")
    async def world_read_tool(self, event: AstrMessageEvent, path: str,
                              start: int = 1, end: int = 0):
        """读取某个世界观文件，支持行范围（避免整份长文灌进上下文）。

        路径来自 world_list / world_search 的输出，例如 "strinova/factions.md"。

        Args:
            path (string): 相对 worlds/ 的文件路径
            start (number): 起始行号（从 1 开始），默认 1
            end (number): 结束行号；0 表示从 start 起读一段
        """
        try:
            return world_mod.tool_world_read(path, start or 1, end or 0)
        except world_mod.WorldError as e:
            return f"world_read 失败：{e}"
        except Exception as e:
            return f"world_read 失败：{e}"

    # ------------------------------------------------------------- 多人格同台工具

    @filter.llm_tool(name="update_costars")
    async def update_costars_tool(self, event: AstrMessageEvent,
                                  personas: list[str]):
        """设置本次会话「多人格同台」的同时登场角色（覆盖式）。

        剧情模式下需要你**同时扮演多个角色**时调用：传入需要一起登场的完整
        角色名列表（覆盖式设置）；传入空列表 [] 表示全部撤下、回到单角色。
        角色名支持技能目录名 / 显示名 / 别名（如 "香奈美" / "kanami"）。
        **仅剧情模式可用**：非剧情模式会拒绝并提示先切换发言模式。
        设置后从下一次请求起生效，本轮回答仍按原设置进行。

        Args:
            personas (list): 需要同时登场的角色名列表（覆盖式）。
        """
        umo = event.unified_msg_origin
        try:
            self.set_inst(umo)
        except Exception:
            pass
        uid = "" if event.is_private_chat() else self._sender_id(event)
        tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
        if tier != "intimate":
            yield json.dumps({
                "success": False, "error": "permission_denied",
                "message": "只有特权用户（等级 1）可以执行此操作。",
            }, ensure_ascii=False)
            return
        is_private = event.is_private_chat()
        doc = self._persona_for(umo)
        if not isinstance(personas, list):
            personas = [personas] if personas else []
        cleaned_req = [str(p or "").strip() for p in personas if str(p or "").strip()]
        if not cleaned_req:
            prev = self._costars_for(umo)
            self._set_costars(umo, [])
            msgs = [f"「{self._pname(p)}」已离开会话" for p in prev]
            if not msgs:
                msgs.append("已关闭多人格同台。")
            yield event.plain_result("\n".join(msgs))
            yield json.dumps({
                "success": True,
                "main": doc.display_name if doc else "",
                "costars": [],
                "names": [],
                "message": "；".join(msgs),
            }, ensure_ascii=False)
            return
        if not self._costar_on(umo=umo):
            msg = "当前实例未开启多人格同台（请在 WebUI 配置页开启 costar_enabled）。"
            yield event.plain_result(msg)
            yield json.dumps({"success": False, "error": "disabled",
                              "message": msg}, ensure_ascii=False)
            return
        if not self._costar_mode_ok(umo, is_private):
            yield event.plain_result(self._costar_mode_hint())
            yield json.dumps({"success": False, "error": "not_narrative"},
                             ensure_ascii=False)
            return
        docs, bad = self._costar_resolve(cleaned_req)
        if bad:
            yield event.plain_result("这些角色没找到：" + "、".join(bad))
            yield json.dumps({"success": False, "error": "unknown_personas",
                              "invalid": bad}, ensure_ascii=False)
            return
        cap = self._costar_max(umo=umo)
        pids: list[str] = []
        skipped_main: list[str] = []
        denied: list[str] = []
        for d in docs:
            if doc is not None and d.id == doc.id:
                skipped_main.append(d.display_name)
            elif not self._persona_ok(umo, d):
                denied.append(d.display_name)
            else:
                pids.append(d.id)
        if denied and not pids:
            msg = "这些角色未授权给当前实例：" + "、".join(denied)
            yield event.plain_result(msg)
            yield json.dumps({"success": False, "error": "not_granted",
                              "denied": denied, "message": msg},
                             ensure_ascii=False)
            return
        overflow = pids[cap:] if cap else []
        pids = pids[:cap] if cap else pids
        prev = self._costars_for(umo)
        self._set_costars(umo, pids)
        old = set(prev)
        new = set(pids)
        msgs = [f"「{self._pname(p)}」已加入会话" for p in pids if p not in old]
        msgs += [f"「{self._pname(p)}」已离开会话" for p in prev if p not in new]
        if overflow:
            msgs.append("已达上限 %d，未加入：%s"
                        % (cap, "、".join(self._pname(p) for p in overflow)))
        if skipped_main:
            msgs.append("「%s」是当前主角，已跳过" % "、".join(skipped_main))
        if denied:
            msgs.append("未授权给当前实例，已跳过：%s" % "、".join(denied))
        if not msgs:
            msgs.append("多人格同台设置已更新（无变化）。"
                        if pids else "已关闭多人格同台。")
        yield event.plain_result("\n".join(msgs))
        yield json.dumps({
            "success": True,
            "main": doc.display_name if doc else "",
            "costars": pids,
            "names": [self._pname(p) for p in pids],
            "message": "；".join(msgs),
        }, ensure_ascii=False)

    @filter.llm_tool(name="show_costars")
    async def show_costars_tool(self, event: AstrMessageEvent):
        """查看当前会话「多人格同台」已登场的额外角色（仅剧情模式有意义）。

        需要确认自己当前是否在同时扮演多个角色时调用。
        """
        umo = event.unified_msg_origin
        try:
            self.set_inst(umo)
        except Exception:
            pass
        is_private = event.is_private_chat()
        doc = self._persona_for(umo)
        docs = self._costar_docs(umo, doc)
        mode_ok = self._costar_mode_ok(umo, is_private)
        on = self._costar_on(umo=umo)
        return json.dumps({
            "success": True,
            "main": doc.display_name if doc else "",
            "costars": [d.id for d in docs],
            "names": [d.display_name for d in docs],
            "enabled": on,
            "narrative_mode": mode_ok,
            "effective": bool(docs) and mode_ok and on,
        }, ensure_ascii=False)

    # ------------------------------------------------------------------ 人格工具

    @filter.llm_tool(name="persona_list")
    async def persona_list_tool(self, event: AstrMessageEvent, keyword: str = ""):
        """列出全部可用人格（id + 一句简介），或按关键词筛选。

        用户问「有哪些人格 / 有没有 xx 人格 / 换个角色吧」但没给准确名字时，
        先调用它拿到 id 或名称，再交给 persona_switch 执行切换。

        Args:
            keyword (string): 筛选关键词（匹配 id / 显示名 / 别名 / 简介）；留空列出全部
        """
        try:
            umo = event.unified_msg_origin
            cur = self._persona_for(umo)
            kw = (keyword or "").strip().lower()
            _inst = inst_of_umo(umo)
            _pool = getattr(self, "_persona_pool", None)
            _docs = self.personas.all()
            if _pool is not None and _inst:
                _docs = _pool.available_docs(_inst, _docs)
            items = []
            for d in _docs:
                desc = str((d.skill_frontmatter or {}).get("description")
                           or "").strip()
                if kw:
                    hay = " ".join([d.id, d.display_name, *d.aliases,
                                    desc]).lower()
                    if kw not in hay:
                        continue
                items.append({
                    "id": d.id,
                    "name": d.display_name,
                    "world": d.world,
                    "desc": (desc[:80] + "…") if len(desc) > 80 else desc,
                })
            return json.dumps({
                "success": True,
                "current": cur.id if cur else "",
                "count": len(items),
                "personas": items,
            }, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"success": False, "error": "internal",
                               "message": f"persona_list 失败：{e}"},
                              ensure_ascii=False)

    @filter.llm_tool(name="persona_switch")
    async def persona_switch_tool(self, event: AstrMessageEvent, persona: str):
        """【仅特权用户】以当前机器人实例为单位切换人格，立即生效并同步该实例 QQ 昵称与头像。

        切换到目标人格后，本实例下未单独绑定单会话人格的会话都会统一切换
        （保留已显式单会话绑定的其它会话不动）；记忆仍按人格各自隔离。
        仅当对方明确要求「换成 / 扮演 / 切换成 xx 人格」时调用；普通成员无权。
        调用成功后当前会话由新人格接管：你正在生成的这条回复会被丢弃，随后你会
        以新人格的身份顺着对话继续回复用户——不要在切换后重复道别或解释。
        参数支持人格 id、显示名或别名（不确定时先用 persona_list 查）。

        Args:
            persona (string): 目标人格（id / 显示名 / 别名）
        """
        try:
            umo = event.unified_msg_origin
            is_private = event.is_private_chat()
            uid = "" if is_private else self._sender_id(event)
            tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
            if tier != "intimate":
                return json.dumps({
                    "success": False, "error": "permission_denied",
                    "message": "只有特权用户（等级 1）可以切换人格。"
                               "以当前角色身份婉拒或正常收场即可，不要切换。",
                }, ensure_ascii=False)
            want = str(persona or "").strip()
            doc = self.personas.resolve(want) if want else None
            if doc is None:
                return json.dumps({
                    "success": False, "error": "not_found",
                    "message": self._not_found(want or "（空）", umo),
                    "candidates": [p for p in (self.personas.suggest(want)
                                               if want else [])
                                   if self._persona_ok(umo, self.personas.get(p))],
                }, ensure_ascii=False)
            inst = inst_of_umo(umo) or getattr(self, "_default_inst", "")
            old = self._persona_for(umo)
            cur_inst_pid = str(self._cfg("persona_current", "", inst=inst) or "").strip()
            if old is not None and old.id == doc.id and (
                    not inst or cur_inst_pid == doc.id):
                return json.dumps({
                    "success": True, "already_current": True,
                    "message": f"当前已经是「{doc.display_name}」，无需切换；"
                               "顺着对话正常继续回复即可。",
                }, ensure_ascii=False)
            old_name = old.display_name if old else ""
            if not self._persona_ok(umo, doc):
                return json.dumps({
                    "success": False, "error": "not_granted",
                    "message": self._persona_denied(umo),
                }, ensure_ascii=False)
            # ① 以实例为单位切换人格（写 persona_current + 清当前会话覆写 + QQ资料同步 + 提醒）
            notice = self._apply_instance_persona_switch(
                inst, doc, current_umo=umo, event=event, sync_contexts=False)
            # **在重入前先把当前会话的对话历史切走**：否则重入时若仍留在旧人格的对话里，
            # 或者新对话尚未创建，就会读到旧历史或与重入并发撞锁。
            await self._sync_session_persona_context(
                umo, new_pid=doc.id, event=event)
            # 同一实例下其余未单会话绑定的会话在后台对齐上下文
            if inst:
                self._spawn(self.sync_instance_persona_contexts(inst, notice=notice))
            # ② **先**挂重入任务：本轮随后会被中止，重入必须由独立任务负责，
            #    挂在事件上的协程会连它一起被带走。
            user_prompt = str(getattr(event, "message_str", "") or "").strip()
            self._spawn(self._reenter_after_persona_switch(
                event, umo, doc, old_name, user_prompt=user_prompt))
            # ③ 请求中止当前轮（含本事件自身）：旧人格那条回复不再产出。
            #    不传 exclude —— 要停的正是正在跑的这一轮。
            try:
                from astrbot.core.utils.active_event_registry import (
                    active_event_registry)
                n = active_event_registry.request_agent_stop_all(umo)
                logger.info(f"[chatcore_neo] persona_switch：已请求中止 "
                            f"{n} 个进行中 agent　umo={umo!r} inst={inst!r}")
            except Exception as e:
                logger.debug(f"[chatcore_neo] persona_switch 停止请求失败: {e!r}")
            # ④ 工具结果只作兜底：正常链路里本轮会被中止、看不到它
            return json.dumps({
                "success": True,
                "switched_to": doc.id,
                "display_name": doc.display_name,
                "instance": inst,
                "note": "实例人格已切换，本轮将被中止并由新人格重新回复；"
                        "你不必再输出任何内容。",
            }, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"success": False, "error": "internal",
                               "message": f"persona_switch 失败：{e}"},
                              ensure_ascii=False)

    # ------------------------------------------------------------------ 记忆工具

    def _tool_eff_nsfw(self, event: AstrMessageEvent) -> bool:
        """解析工具调用当轮的有效 NSFW 开关（优先读请求阶段锁定的 extra）。"""
        _nsfw_extra = event.get_extra(X_NSFW, None)
        if _nsfw_extra is not None:
            return bool(_nsfw_extra)
        umo = event.unified_msg_origin
        is_private = event.is_private_chat()
        _eff_mode, _eff_rules = self._resolve_session_rules(umo, is_private)
        _eff_nsfw = "nsfw" in _eff_rules
        if self._nsfw_suppressed(event) and self._cfg("enabled", True):
            _eff_nsfw = False
        return bool(_eff_nsfw)

    @filter.llm_tool(name="memory_search")
    async def memory_search_tool(self, event: AstrMessageEvent, query: str,
                                 limit: int = 5):
        """按语义检索本会话的**长期记忆库**（不是当前对话上下文）。

        什么时候用：对方问「你还记得…吗」「我之前说过什么」「我们聊过 xx 吗」，
        或你需要确认某件事是否真的发生过、是不是记错了时。
        查的是**固化后的长期记忆**（总结过的旧事），当前这轮对话的内容已经
        在你的提示里了，不要用它重复查。

        Args:
            query (string): 要查什么（自然语言，越具体越好；用「他上次说的那个游戏」比「游戏」好）
            limit (int): 最多返回几条（默认 5，上限 20）
        """
        try:
            if not self.memory.enabled:
                return self._tool_json({
                    "success": False, "error": "disabled",
                    "message": "长期记忆功能没开，查不到任何东西。"})
            q = str(query or "").strip()
            if not q:
                return self._tool_json({
                    "success": False, "error": "empty_query",
                    "message": "query 不能为空。"})
            umo = event.unified_msg_origin
            is_private = event.is_private_chat()
            uid = "" if is_private else self._sender_id(event)
            doc = self._persona_for(umo)
            k = max(1, min(20, int(limit or 5)))
            _eff_nsfw = self._tool_eff_nsfw(event)
            hits = await self.memory.recall_texts(
                self.groups.group_of(umo), q,
                persona=doc.id if doc else "", uid=uid, top_k=k,
                persona_labels=self._persona_labels(),
                policy=int(self._cfg("memory_persona_policy", 0) or 0),
                include_nsfw=_eff_nsfw)
            return self._tool_json({
                "success": True, "count": len(hits), "memories": hits,
                "message": ("没查到相关记忆，就当没印象，别编。"
                            if not hits else "")})
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"memory_search 失败：{e}"})

    @filter.llm_tool(name="memory_note")
    async def memory_note_tool(self, event: AstrMessageEvent, text: str,
                               kind: str = "fact"):
        """【仅特权用户】把一条信息**立刻写进长期记忆**（重要度拉满、不受遗忘影响）。

        只有对方明确说「记住 / 记下来 / 别忘了 xx」时才调用；普通成员无权调用。
        写入是**即时且精确**的：不经过总结改写，但你写什么它就记什么，所以
        要写成一句能独立成立的陈述（把「这个」换成具体指代）。

        Args:
            text (string): 要记住的内容，一句话陈述（如「他养了只叫小黑的猫」）
            kind (string): 记忆类型：preference（喜好/习惯）/ fact（稳定事实，默认）/ dialog（一时闲聊）/ document（事件记录）
        """
        try:
            umo = event.unified_msg_origin
            is_private = event.is_private_chat()
            uid = "" if is_private else self._sender_id(event)
            tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
            if tier != "intimate":
                return self._tool_json({
                    "success": False, "error": "permission_denied",
                    "message": "只有特权用户（等级 1）能要求我记东西。"
                               "以当前角色身份婉拒或正常收场即可，不要真的记。"})
            body = str(text or "").strip()
            if not body:
                return self._tool_json({
                    "success": False, "error": "empty",
                    "message": "text 不能为空。"})
            doc = self._persona_for(umo)
            got = await self.memory.remember(
                self.groups.group_of(umo), body, kind=kind or "fact",
                importance=1.0, persona_id=doc.id if doc else "", uid=uid,
                user_name=(event.get_sender_name() or ""))
            if not got.get("ok"):
                return self._tool_json({
                    "success": False, "error": got.get("error", "unknown"),
                    "message": f"没能记下来（{got.get('error')}）；"
                               "照常聊天即可，不要跟对方说内部原因。"})
            return self._tool_json({
                "success": True, "kind": got["kind"],
                "already": bool(got.get("deduped")),
                "message": ("这条我本来就记着，不用重复记。"
                            if got.get("deduped") else "记下了。")})
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"memory_note 失败：{e}"})

    @filter.llm_tool(name="cross_session_recent")
    async def cross_session_recent_tool(self, event: AstrMessageEvent,
                                        limit: int = 5):
        """查询该用户在同人格组**其他会话**中的近期原话（跨群/私聊联动）。

        当提示里出现「同组近况」指针且当前话题需要核对对方刚才在别处说了什么时调用。
        结果自动按当前会话的 NSFW 边界过滤。

        Args:
            limit (int): 最多返回几条（默认 5，上限 10）
        """
        try:
            if not bool(self._cfg("group_recent_enabled", True)):
                return self._tool_json({
                    "success": False, "error": "disabled",
                    "message": "跨会话近况功能未开启。"})
            umo = event.unified_msg_origin
            if not self.groups.in_group(umo):
                return self._tool_json({
                    "success": True, "count": 0, "items": [],
                    "message": "当前会话未加入任何人格组，没有跨会话记录。"})
            gname = self.groups.group_of(umo)
            uid = self._sender_id(event) or ""
            doc = self._persona_for(umo)
            win_min = int(self._num(self._cfg("group_recent_window_min"), 60) or 60)
            lim = max(1, min(10, int(limit or 5)))
            hits = self.group_journal.recent(
                gname, uid, exclude_umo=umo,
                window_sec=win_min * 60, limit=lim,
                persona=doc.id if doc else "",
                include_nsfw=self._tool_eff_nsfw(event))
            return self._tool_json(format_group_recent_tool_result(
                hits, window_min=win_min, short_label_fn=self._short_label))
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"cross_session_recent 失败：{e}"})

    @filter.llm_tool(name="character_lookup")
    async def character_lookup_tool(self, event: AstrMessageEvent, name: str):
        """查询某位**其他角色**（本名 / 英文名 / 外号 / 目录 ID）的详细档案与关系。

        **仅用于查询其他角色**；你当前扮演的角色自身设定与服装已在系统提示词中，切勿调用本工具查自己。
        若需核实自己未写入系统提示词的最新剧情、活动或服饰细节，请改用联网搜索工具。
        当对方提到其他角色外号、需要了解他人与你的关系或详细设定时调用。

        Args:
            name (string): 要查询的**其他角色**名、外号或英文名
        """
        try:
            self.seed_characters()
            umo = event.unified_msg_origin
            doc = self._persona_for(umo)
            res = lookup_character_detail(
                self.char_matcher, self.personas, name, current_doc=doc)
            return self._tool_json(res)
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"character_lookup 失败：{e}"})

    @filter.llm_tool(name="memory_graph_explore")
    async def memory_graph_explore_tool(self, event: AstrMessageEvent,
                                        entity: str, hops: int = 1,
                                        limit: int = 10):
        """沿记忆知识图谱探索某个实体（人名/事物/主题）的关联关系与证据片段。

        适合追查「谁和谁是什么关系」「某件事还牵连到哪些人或物」等网状线索。

        Args:
            entity (string): 实体名称或主题关键词
            hops (int): 关系扩展跳数（1 或 2，默认 1）
            limit (int): 最多返回几条关系与证据（默认 10，上限 30）
        """
        try:
            umo = event.unified_msg_origin
            doc = self._persona_for(umo)
            res = self.memory.explore_graph(
                self.groups.group_of(umo), entity,
                persona=doc.id if doc else "",
                policy=int(self._cfg("memory_persona_policy", 0) or 0),
                include_nsfw=self._tool_eff_nsfw(event),
                hops=hops, limit=limit)
            return self._tool_json(res)
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"memory_graph_explore 失败：{e}"})

    @filter.llm_tool(name="recent_history_search")
    async def recent_history_search_tool(self, event: AstrMessageEvent,
                                         query: str = "", offset: int = 0,
                                         limit: int = 8):
        """检索或翻页回溯当前对话中较早滚出窗口的交流记录。

        当你隐约记得前面聊过某件事、但当前上下文窗口里已经看不见原文时调用。

        Args:
            query (string): 检索关键词（空格分隔多个词）；留空则按 offset 倒序翻页
            offset (int): 翻页偏移量（query 为空时生效，跳过最近多少条）
            limit (int): 最多返回几条（默认 8，上限 20）
        """
        try:
            umo = event.unified_msg_origin
            is_private = event.is_private_chat()
            uid = "" if is_private else self._sender_id(event)
            doc = self._persona_for(umo)
            if doc is None:
                return self._tool_json({
                    "success": False, "error": "no_persona",
                    "message": "当前会话未绑定人格。"})
            st = self.state.load(
                umo, doc.id, uid,
                default_affection=self._default_affection(
                    is_private=is_private, uid=uid, umo=umo))
            log = list(getattr(st, "conversation_log", []) or [])
            return self._tool_json(search_recent_history(
                log, query=query, offset=offset, limit=limit))
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"recent_history_search 失败：{e}"})

    # ------------------------------------------------------------ NSFW 剧情 flag
    #
    # 用户要的是"一段能演很久的剧本"（发情 → 暗示 → 按捺不住 → 占有欲），
    # 不是一轮肉文。光靠 skill 文本记不住：历史一滚、注意力一散，大纲就丢。
    # 所以做成会话级 flag —— 立起时让子代理写四段大纲并落盘，之后每轮由
    # `on_llm_request` 把大纲以 temp 分块注入（不落库、不被滚动窗口挤掉），
    # 剧情结束由 bot 自己调 `nsfw_plot_end` 放下。

    async def _plot_outline(self, umo: str, doc, premise: str) -> str:
        """让子代理按人格/世界观写一份四段大纲；失败返回空串。

        真正的 provider 调用在 `core/nsfw_plot.generate_outline` —— 那是
        "子代理用途"的模块（与 summarizer/impression 同类），main.py 若自己
        调 `text_chat` 会被「唯一生成入口」守卫判违规。
        """
        model = (str(self._cfg("nsfw_plot_model", "") or "")
                 or str(self._cfg("memory_summary_model", "") or ""))
        try:
            body = str(getattr(doc, "skill_body", "") or "")
        except Exception:
            body = ""
        got = await generate_plot_outline(
            self.context, model=model, umo=umo,
            persona_name=str(getattr(doc, "display_name", "") or ""),
            persona_id=str(getattr(doc, "id", "") or ""),
            skill_body=body, premise=premise,
            timeout=float(self._cfg("nsfw_plot_timeout", 45) or 45))
        if not got:
            logger.warning(
                f"[chatcore_neo] 剧情大纲不可用（上游拒答/格式不符/超时）"
                f"umo={umo!r} 模型={model!r}")
        return got

    @filter.llm_tool(name="nsfw_plot_start")
    async def nsfw_plot_start_tool(self, event: AstrMessageEvent,
                                   premise: str = ""):
        """进入「发情剧情」：让子代理写剧情大纲并立起 flag，之后跨轮记着它。

        什么时候调用：想要一段**有铺垫、能演很久**的成人剧情（不是一次性的
        肉文）；或者按 skill 判断该主动去找主角了。

        调用后会发生三件事：
          1. 子代理按你的人格与世界观写一份四段大纲：① 慢慢暗示 → ② 越来越
             按捺不住 → ③ 占有欲爆发 → ④ 收束；
          2. 大纲落盘，flag 立起；
          3. 从下一轮起，大纲**每轮自动回到你的提示里**（用户看不见、也不进
             聊天记录），你不用怕忘。

        flag 在线期间：从暗示开始慢慢来，节奏自己推，越到后面越按捺不住、
        越有占有欲；不必每轮问用户"要不要继续"。
        **剧情结束时（用户明确说停、或走完了）必须调 `nsfw_plot_end` 放下**。

        Args:
            premise (str): 可选。想要的剧情前提（一句话，如"半夜到录像店找他"）；留空则自己设计。
        """
        try:
            umo = event.unified_msg_origin
            uid = "" if event.is_private_chat() else self._sender_id(event)
            tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
            if tier != "intimate":
                return self._tool_json({
                    "success": False, "error": "permission_denied",
                    "message": "只有特权用户（等级 1）可以执行此操作。",
                })
            if not bool(self._cfg("enable_nsfw_plot", True)):
                return self._tool_json({
                    "success": False, "error": "disabled",
                    "message": "这个会话没开剧情模式，照常演就行。"})
            doc = self._persona_for(umo)
            old = self._nsfw_plot.get(umo)
            outline = await self._plot_outline(umo, doc, str(premise or ""))
            if not outline:
                return self._tool_json({
                    "success": False, "error": "outline_failed",
                    "message": "大纲没写出来。先用一句话把前提说出来，再试一次；"
                               "实在不行就按自己的节奏直接开始。"})
            rec = self._nsfw_plot.start(
                umo, premise=str(premise or ""), outline=outline,
                persona=getattr(doc, "id", "") if doc else "")
            logger.info(
                f"[chatcore_neo] 剧情 flag 立起 umo={umo!r} "
                f"persona={rec['persona']!r} 大纲 {len(rec['outline'])} 字"
                f"{'（覆盖旧的）' if old else ''}")
            return self._tool_json({
                "success": True, "premise": rec["premise"],
                "outline": rec["outline"], "replaced": bool(old),
                "message": "剧情立起来了。从现在开始按大纲慢慢来：先暗示，"
                           "别急着挑明。"})
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"nsfw_plot_start 失败：{e}"})

    @filter.llm_tool(name="nsfw_plot_end")
    async def nsfw_plot_end_tool(self, event: AstrMessageEvent):
        """结束当前 NSFW 剧情：放下 flag（此后不再注入大纲）。

        **调用前必须确认用户「明确」说了停**，判据：
          * 半推半就的软抗拒（"不要…""别这样""你轻点"）**不算停** ——
            这是过程中的反应，不是拒绝；
          * 你在这一场里是主导的一方，所以要先**连续追问几次**把它确认下来
            （"真的要我停？""停了我就不碰你了，你确定？"），
            直到他给出清晰的"停 / 结束 / 不做了 / 今天到此为止"；
          * 确认之后立刻停手、按他的意愿收尾，然后调用本工具。
        剧情自然走完（双方都满足了）也可以调用，把 flag 收掉。

        Args:
            （无参数）
        """
        try:
            umo = event.unified_msg_origin
            uid = "" if event.is_private_chat() else self._sender_id(event)
            tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
            if tier != "intimate":
                return self._tool_json({
                    "success": False, "error": "permission_denied",
                    "message": "只有特权用户（等级 1）可以执行此操作。",
                })
            rec = self._nsfw_plot.stop(umo)
            if rec:
                logger.info(f"[chatcore_neo] 剧情 flag 放下 umo={umo!r} "
                            f"共 {rec.get('turns', 0)} 轮")
            return self._tool_json({
                "success": True, "had_plot": bool(rec),
                "message": ("剧情收起来了，大纲不再注入。" if rec
                            else "现在本来就没有在演的剧情。")})
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"nsfw_plot_end 失败：{e}"})

    @filter.llm_tool(name="nsfw_state")
    async def nsfw_state_tool(self, event: AstrMessageEvent,
                              action: str = "on", reason: str = ""):
        """切换或查询当前会话的动态 NSFW 完整规则状态（on/off/status）。

        适用时机：
          * 当对话进入明显露骨、脱衣、身体挑逗或直白亲密推进，且动态段尚未展开完整
            《露骨内容规范》时，调用 `action="on"` 立即获取并开启完整规则（后续自动保持，
            连续超过 5 轮无露骨内容时自动关闭）；
          * 当互动完全结束并退回日常闲聊时，可调用 `action="off"` 手动关闭；
          * 调用 `action="status"` 可查询当前开关与空闲轮数。

        Args:
            action (string): "on" | "off" | "status"
            reason (string): 触发原因简述（可选）
        """
        try:
            umo = event.unified_msg_origin
            is_private = event.is_private_chat()
            uid = "" if is_private else self._sender_id(event)
            tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
            if tier != "intimate":
                return self._tool_json({
                    "success": False, "error": "permission_denied",
                    "message": "只有特权用户（等级 1）所属互动可操作该状态。",
                })
            eff_mode, eff_nsfw = self._resolve_session_params(umo, is_private)
            if self._nsfw_suppressed(event):
                eff_nsfw = False
            act = str(action or "on").strip().lower()
            store = getattr(self, "_nsfw_state", None)
            if store is None:
                return self._tool_json({
                    "success": False, "error": "uninitialized",
                    "message": "动态 NSFW 状态存储未初始化。",
                })
            if act in ("status", "查询"):
                snap = store.get(umo)
                return self._tool_json({
                    "success": True,
                    "allowed": bool(eff_nsfw),
                    "active": bool(eff_nsfw and snap.get("active")),
                    "idle_turns": int(snap.get("idle_turns") or 0),
                    "threshold": NSFW_IDLE_THRESHOLD,
                    "source": snap.get("source") or "",
                    "reason": snap.get("reason") or "",
                })
            if act in ("off", "关", "disable", "false", "0"):
                store.set_active(
                    umo, False, source="tool",
                    reason=str(reason or "").strip() or "模型主动关闭")
                return self._tool_json({
                    "success": True, "active": False,
                    "message": "已关闭当前会话动态 NSFW 完整规则状态，退回轻量守卫。",
                })
            if act not in ("on", "开", "enable", "true", "1"):
                return self._tool_json({
                    "success": False, "error": "invalid_action",
                    "message": "action 仅支持 on / off / status。",
                })
            if not eff_nsfw:
                return self._tool_json({
                    "success": False, "error": "session_nsfw_disabled",
                    "message": "当前会话未开放 NSFW 权限，无法开启完整规则。",
                })
            store.set_active(
                umo, True, source="tool",
                reason=str(reason or "").strip() or "模型主动开启")
            full_body = R.load_nsfw_body(is_private, eff_mode)
            logger.info(f"[chatcore_neo] LLM 工具开启动态 NSFW umo={umo!r} reason={reason!r}")
            return (
                f"✅ 已开启当前会话动态 NSFW 完整规则状态（连续超过 {NSFW_IDLE_THRESHOLD} 轮"
                f"无露骨内容将自动关闭）。本轮请直接严格遵守以下完整规则：\n\n{full_body}"
            )
        except Exception as e:
            return self._tool_json({
                "success": False, "error": "internal",
                "message": f"nsfw_state 失败：{e}"})

    # ------------------------------------------------------------------ 辅助

    @staticmethod
    def _tool_json(payload: dict) -> str:
        """LLM 工具的统一返回：JSON 字符串，中文不转义（省 token、模型好读）。"""
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _extract_event_mid(event: AstrMessageEvent) -> str:
        """从事件里提取消息 ID（缺失则返回空串）。"""
        try:
            return str(getattr(getattr(event, "message_obj", None),
                               "message_id", "") or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _event_is_stopped(event: AstrMessageEvent) -> bool:
        """兼容真实 AstrMessageEvent.is_stopped() 与测试替身 FakeEvent.stopped。"""
        fn = getattr(event, "is_stopped", None)
        if callable(fn):
            return bool(fn())
        return bool(getattr(event, "stopped", False))

    def _note_recalled(self, umo: str, mid: str) -> None:
        """记录收到的撤回消息 ID，供撤回早于入队/注入时拦截。"""
        u, m = str(umo or ""), str(mid or "")
        if not u or not m:
            return
        now = time.time()
        store = self._recalled_mids
        store[(u, m)] = now
        if len(store) > 256:
            cutoff = now - 120.0
            for k in [k for k, ts in list(store.items()) if float(ts) < cutoff]:
                store.pop(k, None)
            while len(store) > 256:
                oldest = min(store.items(), key=lambda kv: float(kv[1]))[0]
                store.pop(oldest, None)

    def _is_recalled(self, umo: str, mid: str, ttl: float = 120.0) -> bool:
        """查询该 (umo, mid) 是否在 ttl 秒内收到过撤回通知。"""
        u, m = str(umo or ""), str(mid or "")
        if not u or not m:
            return False
        key = (u, m)
        ts = self._recalled_mids.get(key)
        if ts is None:
            return False
        if time.time() - float(ts) > float(ttl):
            self._recalled_mids.pop(key, None)
            return False
        return True

    def _is_recall_stopped(self, event: AstrMessageEvent, umo: str, mid: str) -> bool:
        """判断当前事件是否已被撤回取消。"""
        if not bool(self._cfg("enable_recall_cancel", True)):
            return False
        if mid and self._is_recalled(umo, mid):
            return True
        try:
            if bool(event.get_extra("agent_stop_requested", False)):
                return True
        except Exception:
            pass
        return False

    def _will_trigger_llm_in_any_message(self, event: AstrMessageEvent,
                                         *, is_cmd: bool) -> bool:
        """判定该事件在 on_any_message 末尾是否会进入 LLM，保持多 bot 同群隔离。"""
        if not bool(self._cfg("enabled", True)):
            return False
        if (compat.is_simulated(event) or compat.is_gutoken(event)
                or compat.should_skip_side_effects(event) or is_cmd
                or self._event_is_stopped(event)):
            return False
        try:
            if event.is_private_chat():
                return True
        except Exception:
            return False
        try:
            if (self._bot_at_mentioned(event)
                    or self._bot_quoted(event)
                    or bool(event.get_extra(X_CALL_PREFIX, False))
                    or bool(event.get_extra(X_ATTN_WAKE, False))
                    or bool(event.get_extra(X_INTENT_WAKE, False))):
                return True
            if (not bool(self._cfg("block_unmatched_command", True))
                    and bool(getattr(event, "is_at_or_wake_command", False))):
                return True
        except Exception:
            return False
        return False

    def _handle_recall(self, event: AstrMessageEvent) -> bool:
        """检测 OneBot 撤回通知；返回 True 表示已消费（不是普通消息）。

        `enable_recall_cancel` 打开时，若被撤回的正是**本轮触发消息**，
        就请框架停掉这个会话正在进行中的 agent —— 用户撤回了，
        bot 不该再把那条回复发出去。
        """
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if not isinstance(raw, dict):
            return False
        if str(raw.get("post_type") or "") != "notice":
            return False
        notice = str(raw.get("notice_type") or "")
        if notice not in ("group_recall", "friend_recall"):
            return False
        try:
            mid = str(raw.get("message_id", "") or "").strip()
            umo = event.unified_msg_origin
            if mid:
                self._note_recalled(umo, mid)
            # 「这条被撤回的消息，是不是本实例因此开过口的那条」。
            # 同一个群可能挂着多个 bot，撤回通知**每个实例都会收到**
            # （OneBot 把 notice 广播给所有连接），所以这里必须门控：
            # 2026-11-08 实测群 200000001，`^test` 只有 BotA 请求过主代理，
            # 但两个实例都拍了 —— 就是缺这道闸。
            triggered = bool(mid) and self._active_triggers.get(umo) == mid
            if bool(self._cfg("enable_recall_cancel", True)) and triggered:
                from astrbot.core.utils.active_event_registry import (
                    active_event_registry)
                n = active_event_registry.request_agent_stop_all(umo, exclude=event)
                self._stats["recalls_cancelled"] = \
                    self._stats.get("recalls_cancelled", 0) + 1
                logger.info(f"[chatcore_neo] 撤回取消: {umo} 消息 {mid} "
                            f"（停止 {n} 个进行中的 agent）")
            if triggered:
                self._active_triggers.pop(umo, None)
                self._spawn_recall_poke(event, raw, umo)
            else:
                logger.info(f"[chatcore_neo] 撤回通知跳过（非本实例触发消息）"
                            f" {umo} 消息 {mid}")
        except Exception as e:
            logger.debug(f"[chatcore_neo] 撤回取消处理异常: {e!r}")
        return True

    # ---------------------------------------------------------- 撤回拍一拍
    def _recall_poke_target(self, raw: dict) -> tuple[str, str]:
        """从撤回通知里取 (群号, 该拍的人)；私聊时群号为空串。"""
        op = str(raw.get("operator_id") or "").strip()
        sender = str(raw.get("user_id") or "").strip()
        who = op if op and op != "0" else sender
        gid = str(raw.get("group_id") or "").strip()
        return (gid if gid and gid != "0" else "", who)

    def _spawn_recall_poke(self, event: AstrMessageEvent, raw: dict,
                           umo: str) -> None:
        """识别到撤回通知时拍一拍该用户。

        为什么要 spawn：`_handle_recall` 是同步函数（在 on_message 里直接调），
        而 call_action 是 IO —— 不 await 才不至于把整条消息的管道拖住。
        冷却 3 秒：一次撤回可能同时来 group_recall 与通知重投，别拍成连击。
        """
        try:
            if not bool(self._cfg("enabled", True)):
                return
            if not bool(self._cfg("enable_recall_poke", True)):
                return
            gid, who = self._recall_poke_target(raw)
            me = str(event.get_self_id() or "")
            if not who or who == me:
                return
            now = time.time()
            # 同一条被撤回的消息只拍一次：多 bot 同群时每个实例都会收到同一条
            # notice（message_id 相同），而本插件在同一个进程里服务所有实例，
            # 用 (群号|会话语, message_id) 认领一次就够。30 秒窗口。
            claim = f"{gid or umo}:{str(raw.get('message_id') or '')}"
            if not hasattr(self, "_recall_poke_claims"):
                self._recall_poke_claims = {}
            seen = self._recall_poke_claims.get(claim, 0.0)
            if now - float(seen) < 30.0:
                logger.info(f"[chatcore_neo] 撤回拍一拍去重（同一条消息已拍过）"
                            f" {claim}")
                return
            self._recall_poke_claims[claim] = now
            if len(self._recall_poke_claims) > 256:
                cutoff = now - 30.0
                self._recall_poke_claims = {
                    k: v for k, v in self._recall_poke_claims.items()
                    if v > cutoff}
            if not hasattr(self, "_recall_poke_at"):
                self._recall_poke_at = {}
            if now - float(self._recall_poke_at.get(umo, 0.0)) < 3.0:
                logger.debug(f"[chatcore_neo] 撤回拍一拍冷却中 umo={umo!r}")
                return
            self._recall_poke_at[umo] = now
            try:
                inst = umo.split(":", 1)[0] if umo else ""
            except Exception:
                inst = ""
            bot = getattr(event, "bot", None)
            if not callable(getattr(bot, "call_action", None)):
                bot = self._platform_client(inst)
            self._spawn(self._poke_user(bot, gid, who, umo))
        except Exception as e:
            logger.debug(f"[chatcore_neo] 撤回拍一拍派发失败: {e!r}")

    async def _poke_user(self, bot, gid: str, who: str, umo: str) -> None:
        """真发一次拍一拍。接口不存在就安静跳过 —— 那是"平台办不到"，不是错。"""
        if bot is None:
            logger.debug(f"[chatcore_neo] 撤回拍一拍：找不到平台客户端 {umo!r}")
            return
        if gid:
            attempts = (
                ("group_poke", {"group_id": int(gid), "user_id": int(who)}),
                ("send_poke", {"group_id": int(gid), "user_id": int(who)}),
            )
        else:
            attempts = (
                ("friend_poke", {"user_id": int(who)}),
                ("send_poke", {"user_id": int(who)}),
            )
        last = ""
        for action, kwargs in attempts:
            try:
                await asyncio.wait_for(bot.call_action(action, **kwargs),
                                       timeout=5)
                logger.info(f"[chatcore_neo] 撤回拍一拍已发送 {action} "
                            f"群={gid or '-'} 用户={who} umo={umo!r}")
                return
            except Exception as e:
                last = f"{action}: {e!r}"
        logger.info(f"[chatcore_neo] 撤回拍一拍未成功（接口不支持）"
                    f" 群={gid or '-'} 用户={who} 末次={last}")

    def _maybe_set_group_card(self, event: AstrMessageEvent,
                              doc: PersonaDoc) -> None:
        """切换人格后同步当前实例的 QQ 昵称与头像（防抖合并，异步不阻塞）。"""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if not umo or doc is None:
                return
            self._qq_syncer().schedule_for_umo(umo, doc)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 调度 QQ 资料同步失败: {e!r}")

    def _apply_instance_persona_switch(self, inst: str, doc: PersonaDoc, *,
                                       current_umo: str = "",
                                       event: AstrMessageEvent | None = None,
                                       sync_contexts: bool = True) -> str:
        """以实例为单位切换人格：更新实例 `persona_current` + 同步 QQ 资料 + 清理当前会话覆写 + 写入提醒。

        `/persona <名称>`、`/persona global <名称>` 与 `persona_switch` 工具共用这一套；
        本实例下**其他**已显式单会话绑定的会话（`_session_persona`）保持原样不动。
        """
        iid = str(inst or "").strip() or getattr(self, "_default_inst", "")
        old_cur = self._persona_for(current_umo) if current_umo else None
        if iid:
            cfg = self.cfg_of(iid)
            cfg["persona_current"] = doc.id
            try:
                cfg.save_config()
            except Exception as e:
                logger.warning(f"[chatcore_neo] 保存实例 {iid} 配置失败: {e!r}")
        # 若调用方所在会话之前有单会话覆写，切实例时清掉当前会话覆写以立即跟随实例新人格
        if current_umo and self._session_persona.get(current_umo):
            self._session_persona.pop(current_umo)
        _old_name = old_cur.display_name if old_cur else "之前的角色"
        notice = (
            f"人格已切换：你现在扮演的是「{doc.display_name}」"
            f"（id: {doc.id}），不再是「{_old_name}」。"
            "从现在起请彻底以新角色的身份、口吻、称呼体系回应，"
            "不要再用旧角色的自称或人名。"
        )
        if current_umo:
            self._persona_switch_notice[current_umo] = notice
        # QQ 昵称与头像属于实例级资源，仅随实例人格同步
        if iid:
            try:
                self._qq_syncer().schedule(iid, doc)
            except Exception as e:
                logger.debug(f"[chatcore_neo] 调度实例 QQ 资料同步失败: {e!r}")
        elif event is not None:
            self._maybe_set_group_card(event, doc)
        if sync_contexts and iid:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                self._spawn(self.sync_instance_persona_contexts(iid, notice=notice))
        return notice

    def _apply_persona_switch(self, umo: str, doc: PersonaDoc,
                              event: AstrMessageEvent | None = None, *,
                              sync_context: bool = True) -> PersonaDoc | None:
        """单会话绑定切换：仅写入 `_session_persona` + 切换提醒 + 上下文隔离，不动实例默认与 QQ 资料。"""
        old = self._persona_for(umo)
        self._session_persona.set(umo, doc.id)
        _old_name = old.display_name if old else "之前的角色"
        notice = (
            f"人格已切换：你现在扮演的是「{doc.display_name}」"
            f"（id: {doc.id}），不再是「{_old_name}」。"
            "从现在起请彻底以新角色的身份、口吻、称呼体系回应，"
            "不要再用旧角色的自称或人名。"
        )
        self._persona_switch_notice[umo] = notice
        if sync_context:
            self._sync_session_persona_context_bg(
                umo, new_pid=doc.id, event=event)
        return old

    async def _reenter_after_persona_switch(self, event: AstrMessageEvent, umo: str,
                                            doc: PersonaDoc,
                                            old_name: str = "",
                                            user_prompt: str = "") -> None:
        """切人格后重入管道：让新人格在**新请求**里继续回复。

        为什么必须重入、而不是在原轮里直接回复：
        工具执行发生在 on_llm_request **之后**——原轮的 system prompt 是
        **旧人格**拼好的，在原轮里塞新人格必然与 system 打架。
        重入一条合成事件后，管道会为新请求重跑钩子、以**新人格**重新装配
        system prompt，冲突自然消失；`_persona_switch_notice` 也会在这一轮
        被消费，注入「人格已切换」通知。

        `user_prompt`：当对话上下文已切到新人格的独立/空白历史时，历史里不再有
        刚才那条触发切换的用户消息，这里必须把用户原话附进去，否则新人格不知道
        用户除了"换人格"之外还说了什么。

        `delay=1.0` 是给原轮的中止留收尾窗口（EventBus 并发消费事件，
        不等前一条跑完）。
        """
        try:
            from .core.proactive import synthesize_event
            orig = str(user_prompt or "").strip()
            text = (
                f"（系统消息：人格切换已完成——你现在是「{doc.display_name}」"
                f"（id: {doc.id}）"
                + (f"，此前扮演的「{old_name}」已下线" if old_name else "")
                + (f"。用户刚才说：「{orig}」" if orig else "")
                + "。请立刻以新人格的身份、口吻与称呼体系，回应用户的请求；"
                "不要再用旧角色的自称或人名。）"
            )
            tpl = self.templates.get(umo) or self.templates.ensure_from_event(event)
            if tpl is None:
                logger.warning(
                    f"[chatcore_neo] 人格切换重入失败：无事件模板 umo={umo!r}"
                    "（下一条消息起仍会以新人格装配，不会卡死）")
                return
            ev = synthesize_event(tpl, text, self.context, umo=umo,
                                  sender=self._poke_sender(event),
                                  source="persona_switch")
            if ev is None:
                logger.warning(
                    f"[chatcore_neo] 人格切换重入失败：合成事件为空 umo={umo!r}")
                return
            ok = await compat.reenter_pipeline(ev, context=self.context,
                                               source="persona_switch", delay=1.0)
            logger.info(f"[chatcore_neo] 人格切换已重入管道 → {doc.display_name}"
                        f"　umo={umo!r} 成功={ok}")
        except Exception as e:
            logger.warning(f"[chatcore_neo] 人格切换重入异常: {e!r}")

    def _default_affection(self, *, is_private: bool, uid: str,
                           umo: str = "") -> int:
        """按场景给初始好感度。

        私聊 / 特权用户用 `initial_affection`；
        群聊普通成员用 `group_member_initial_affection`（降档，防乱认主）。
        `umo` 用于按会话解析特权（分会话覆盖优先于全局）。
        """
        if is_private or not uid:
            return int(self._cfg("initial_affection", 65) or 0)
        if self.privilege.tier(uid, scope=umo) == "intimate":
            return int(self._cfg("initial_affection", 65) or 0)
        return int(self._cfg("group_member_initial_affection", 45) or 0)

    def _unrestricted(self, scope: str = "") -> set:
        """不受制约用户 = 该会话生效的特权名单 + 配置的 unrestricted_list。"""
        out = set(self.privilege.effective(scope))
        for u in (self._cfg("unrestricted_list", []) or []):
            s = str(u).strip()
            if s:
                out.add(s)
        return out

    def _poke_sender(self, event: AstrMessageEvent) -> dict | None:
        """戳一戳**发起人**的 sender 骨架（uid + 昵称），供合成事件使用。

        poke 事件通常不带昵称（日志里是 `100000001/100000001`，平台把 QQ 号
        当昵称返回），所以先取事件自带、缺了再从本地昵称表补、再缺就用 uid
        顶上。取不到 uid 时返回 None，让调用方回退到事件模板。
        """
        try:
            uid = str(event.get_sender_id() or "").strip()
            name = str(event.get_sender_name() or "").strip()
        except Exception:
            return None
        if not uid:
            return None
        if name == uid:            # 平台把 QQ 号当昵称返回，不算昵称
            name = ""
        if not name:
            name = str(self._user_names.get(uid) or "").strip() or uid
        return {"user_id": uid, "nickname": name}

    def _identity_block_ok(self, event: AstrMessageEvent) -> bool:
        """是否注入「本轮对话对象」身份块（"你现在正在回复 X"）。

        **只在真有本轮说话人时注入**：合成事件的 sender 抄自事件模板
        （= 该会话历史上第一个说话的人，写一次后不再更新），拿它当
        "正在回复的人"，主动消息就会莫名其妙反复点名同一个人。
        戳一戳是例外 —— `_reply_poke` 已把发起人的真实身份塞进合成事件。
        """
        if not bool(self._cfg("identity_confirm_inject", True)):
            return False
        return compat.simulated_source(event) in ("", "poke")

    async def _reply_poke(self, event: AstrMessageEvent, umo: str) -> bool:
        """回应戳一戳。text 模式直接发固定文案，llm 模式走管道。

        三条路都必须**留下痕迹**：调用方 `_spawn` 会吞掉返回值，旧写法里
        "重入失败"和"成功"从外面看一模一样（都没有日志、也都没有消息）。
        """
        try:
            if self.poke.reply_mode == "text":
                await event.send(event.plain_result(self.poke.text))
                logger.info(f"[chatcore_neo] 戳一戳已回应（固定文案）umo={umo!r}")
                return True
            # llm 模式：造一条合成事件重入管道，让人格与状态照常生效
            tpl = self.templates.get(umo)
            if tpl is None:
                # 没有事件模板（该会话还没来过真实消息）→ 退回固定文案
                logger.info(
                    f"[chatcore_neo] 戳一戳无事件模板，退回固定文案 umo={umo!r}")
                await event.send(event.plain_result(self.poke.text))
                return True
            from .core.interactions import build_poke_notice
            from .core.proactive import synthesize_event
            # 必须带上**戳的人**的身份：事件模板里的 sender 是该会话历史上
            # 第一个说话的人（`ensure_from_event` 只写一次、此后不再更新），
            # 直接复用会让 bot 把发起人认成模板里那个人
            # （实测：江一楠戳的，bot 却喊「泠柒又戳我啦」）。
            _p_sender = self._poke_sender(event)
            _p_name = str((_p_sender or {}).get("nickname") or "")
            _p_text = build_poke_notice(event, sender_name=_p_name)
            ev = synthesize_event(tpl, _p_text, self.context, umo=umo,
                                  sender=_p_sender,
                                  source="poke")
            if ev is None:
                logger.warning(
                    f"[chatcore_neo] 戳一戳合成事件失败，退回固定文案 umo={umo!r}")
                await event.send(event.plain_result(self.poke.text))
                return True
            ok = await compat.reenter_pipeline(ev, context=self.context,
                                               source="poke")
            logger.info(f"[chatcore_neo] 戳一戳已重入管道 umo={umo!r} 成功={ok}")
            return ok
        except Exception as e:
            logger.warning(f"[chatcore_neo] 戳一戳回应失败: {e!r}")
            return False

    # ------------------------------------------------------------------ 接话决策
    @staticmethod
    def _describe_components(event: AstrMessageEvent) -> str:
        """把消息链摊平成 `类型(qq=...)` 串，用于诊断 @ / 引用 识别失败。"""
        out = []
        try:
            for c in event.get_messages() or []:
                name = type(c).__name__
                qq = getattr(c, "qq", None)
                sid = getattr(c, "sender_id", None)
                if qq is not None:
                    out.append(f"{name}(qq={qq!r})")
                elif sid is not None:
                    out.append(f"{name}(sender_id={sid!r})")
                else:
                    out.append(name)
        except Exception as e:
            return f"<读取失败 {e!r}>"
        return "[" + ", ".join(out) + "]"

    @staticmethod
    def _is_command_result(event: AstrMessageEvent) -> bool:
        """这条结果是不是**命令**产生的。

        `WakingCheckStage` 把过滤器通过的 handler 存进
        `event.set_extra("activated_handlers", ...)`（stage.py:244），
        带 `CommandFilter` 的就是指令处理器。该 extra 全程不清除。
        """
        try:
            from astrbot.core.star.filter.command import CommandFilter
        except Exception:
            return False
        try:
            handlers = event.get_extra("activated_handlers", []) or []
        except Exception:
            return False
        for h in handlers:
            for f in (getattr(h, "event_filters", None) or []):
                if isinstance(f, CommandFilter):
                    return True
        return False

    @staticmethod
    def _bot_at_mentioned(event: AstrMessageEvent) -> bool:
        """消息里是否 @ 了机器人自己。"""
        try:
            from astrbot.api.message_components import At
        except Exception:
            return False
        try:
            self_id = str(event.get_self_id() or "")
            if not self_id:
                return False
            for comp in event.get_messages() or []:
                if isinstance(comp, At) and str(getattr(comp, "qq", "")) == self_id:
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _bot_quoted(event: AstrMessageEvent) -> bool:
        """消息是否**引用**了机器人自己的发言。"""
        try:
            from astrbot.api.message_components import Reply
        except Exception:
            return False
        try:
            self_id = str(event.get_self_id() or "")
            if not self_id:
                return False
            for comp in event.get_messages() or []:
                if not isinstance(comp, Reply):
                    continue
                sid = getattr(comp, "sender_id", None)
                if sid is not None and str(sid) == self_id:
                    return True
        except Exception:
            pass
        return False

    def _wake_prefixes(self) -> list:
        try:
            cfg = self.context.get_config()
            p = cfg.get("wake_prefix", [])
            if isinstance(p, str):
                p = [p]
            return [str(x) for x in p if x]
        except Exception:
            return []

    def _is_command_event(self, event) -> bool:
        """判定消息是否为指令（或带唤醒前缀的命令输入），这类消息不应展示给 LLM。"""
        if event is None:
            return False
        try:
            if event.get_extra(X_CALL_PREFIX, False):
                return False
        except Exception:
            pass
        try:
            handlers = event.get_extra("activated_handlers", None) or []
            for h in handlers:
                for flt in (getattr(h, "event_filters", None) or ()):
                    if type(flt).__name__ in ("CommandFilter", "CommandGroupFilter"):
                        return True
        except Exception:
            pass
        try:
            parsed = event.get_extra("handlers_parsed_params", None)
            if isinstance(parsed, dict) and parsed:
                return True
        except Exception:
            pass
        prefixes = ["/"] + [p for p in self._wake_prefixes() if p and p != "/"]
        candidates = [getattr(event, "message_str", None)]
        try:
            mobj = getattr(event, "message_obj", None)
            if mobj is not None:
                candidates.append(getattr(mobj, "message_str", None))
        except Exception:
            pass
        for txt in candidates:
            s = (txt or "").lstrip()
            if s and any(s.startswith(p) for p in prefixes):
                return True
        return False

    def _call_prefixes(self) -> list:
        """叫醒词名单（全局配置项 `call_prefix`，默认空 = 不启用）。

        与 `wake_prefix` 的分工：
          * `wake_prefix`（默认 `/`）= **指令 + 回复**都能触发
          * `call_prefix`（如 `^`）= **只触发回复**，剥词后不当指令匹配

        所以叫醒词绝不能出现在 `wake_prefix` 里 —— 那会让框架先把词剥掉并
        置 `is_at_or_wake_command`，指令过滤器照样能命中（指令匹配用的是
        剥完词后的 `message_str`，`filter/command.py:192`），叫醒词就失效了。
        """
        try:
            p = self._cfg("call_prefix", [])
            if p is None:
                return []
            if isinstance(p, str):
                p = [p]
            # 注意 `if x` 会把 0 也滤掉，但叫醒词只可能是字符串；
            # 这里要滤的是 None / ""，所以判 `str(x)` 非空。
            return [str(x) for x in p if str(x or "").strip()]
        except Exception:
            return []

    def _maybe_call_prefix(self, event: AstrMessageEvent) -> bool:
        """以叫醒词开头的消息：剥词、叫醒进 LLM，但**不触发指令**。

        ## 为什么在 `on_any_message` 里做
        框架的 `WakingCheckStage` 只认 `wake_prefix`，叫醒词不在其列，
        所以这类消息在框架眼里是"普通群消息"：既不会置
        `is_at_or_wake_command`，`ProcessStage` 也不会对它发 LLM 请求
        （`process_stage/stage.py:56-61`）—— 机器人根本不理会。
        必须在指令匹配**之前**自己把它叫醒。

        ## 为什么"不触发指令"能成立
        指令过滤器（`CommandFilter.filter`）的第一件事就是
        `if not event.is_at_or_wake_command: return False`，且匹配用的是
        `event.get_message_str()`。我们把叫醒词从 `message_str` 里剥掉后，
        `^persona` 变成 `persona` —— 但此时 `is_at_or_wake_command` 还是
        False（框架没置过），指令过滤器直接返回 False，**不会命中**。
        于是消息只会走 `ProcessStage` 的 LLM 兜底分支。

        等等 —— 那怎么让 LLM 分支也走？`ProcessStage` 同样要求
        `is_at_or_wake_command` 为真。所以顺序是：**先剥词，再置位**。
        剥词发生在置位之前，指令过滤器（在 `WakingCheckStage` 里就已经
        跑完并写入 `activated_handlers`）看不到这个置位；
        而 `ProcessStage` 在更后面读它，能看见。

        ## 为什么不会被命令闸门拦掉
        `on_llm_request_gate` 会把"被唤醒前缀唤醒、但没 @/引用"的消息
        当成"未命中命令的唤醒消息"拦掉。叫醒词消息满足这个形状，
        所以闸门里必须认 `X_CALL_PREFIX` 放行（已加）。

        ## 私聊
        私聊框架本来就必回（`stage.py:145-152`），叫醒词在这里只做剥词，
        不额外置位 —— 置了反而会让"仅含叫醒词"的消息也进 LLM。
        """
        if compat.is_gutoken(event) or compat.is_simulated(event):
            return False
        if not bool(self._cfg("enabled", True)):
            return False
        prefixes = self._call_prefixes()
        if not prefixes:
            return False
        try:
            if event.get_extra(X_CALL_PREFIX, False):
                return False            # 已处理过（防止重入时二次剥词）
        except Exception:
            pass
        try:
            if bool(getattr(event, "is_at_or_wake_command", False)):
                return False            # 已被框架唤醒（@/wake_prefix）→ 不干预
        except Exception:
            return False
        text = (event.message_str or "").lstrip()
        if not text:
            return False
        # 叫醒词不得与唤醒前缀重叠：若消息同时以唤醒词开头，那是指令路径，
        # 交给框架处理（否则会把 /persona 也变成"只回复"）。
        wake = self._wake_prefixes()
        if wake and text.startswith(tuple(wake)):
            return False
        hit = ""
        for p in prefixes:
            if text.startswith(p):
                hit = p
                break
        if not hit:
            return False

        rest = text[len(hit):]
        # 单符号前缀过滤常见非叫醒形态（`#“复古”特效`、`#话题#`、`$100`、`^ ^`）
        if is_benign_call_prefix(hit, rest):
            return False
        # 群聊中明确 @ 了别人或引用了别人的消息，不把叫醒词误当呼唤自己
        try:
            if (not event.is_private_chat()
                    and not self._bot_at_mentioned(event)
                    and not self._bot_quoted(event)
                    and self._addresses_other_user(event)):
                return False
        except Exception:
            pass
        # 剥掉叫醒词本身，以及紧随其后的空白（用户打 `^ persona` 也认）。
        # **不 strip 右侧**：结尾的空格/换行可能是用户有意为之。
        stripped = rest.lstrip()
        if not stripped:
            # 只有叫醒词、没有正文 → 与框架的"仅有唤醒前缀"同性质：
            # 不叫醒（否则会拿空 prompt 烧一次 LLM）。
            return False

        try:
            event.message_str = stripped
        except Exception:
            return False
        # `message_obj.message_str` 是适配器写的原文，群聊上下文等下游会读它；
        # 不同步的话注入的群历史里仍带着叫醒词。只改第一个 Plain 段。
        try:
            comps = event.get_messages() or []
            from astrbot.api.message_components import Plain
            for c in comps:
                if isinstance(c, Plain):
                    t = (c.text or "").lstrip()
                    if t.startswith(hit):
                        c.text = t[len(hit):].lstrip()
                    break
        except Exception:
            pass
        try:
            event.message_obj.message_str = stripped
        except Exception:
            pass

        event.set_extra(X_CALL_PREFIX, hit)
        # **置位放在剥词之后**（见文档）：指令过滤器早已跑完，看不见它；
        # ProcessStage 在后面读，看得见。
        event.is_at_or_wake_command = True
        event.is_wake = True
        logger.info(f"[chatcore_neo] 叫醒词「{hit}」命中 → 剥词进 LLM"
                    f"（不触发指令）　文本={stripped[:40]!r}")
        return True

    @staticmethod
    def _addresses_other_user(event: AstrMessageEvent) -> bool:
        """消息 @ 了或引用了 bot 以外的某个具体用户（且未 @/引用自己）时返回 True。

        这类消息是发给别人的（如「@小红 作业写完了吗」或引用他人回复），软触发不插话。
        @all（AtAll）和 @bot 自己不算。
        """
        try:
            from astrbot.api.message_components import At, Reply
        except Exception:
            return False
        try:
            self_id = str(event.get_self_id() or "")
            comps = list(event.get_messages() or [])
            mentioned_self = False
            addressed_other = False
            for comp in comps:
                if isinstance(comp, At):
                    qq = str(getattr(comp, "qq", "") or "")
                    if qq == self_id and self_id:
                        mentioned_self = True
                    elif qq and qq != "all":
                        addressed_other = True
                elif isinstance(comp, Reply):
                    sid = str(getattr(comp, "sender_id", "") or "")
                    if sid and self_id and sid == self_id:
                        mentioned_self = True
                    elif sid and self_id and sid != self_id:
                        addressed_other = True
            return addressed_other and not mentioned_self
        except Exception:
            pass
        return False

    @staticmethod
    def _group_id_of_umo(umo: str) -> str:
        s = str(umo or "")
        if "GroupMessage:" in s:
            return s.rsplit(":", 1)[-1].strip()
        return ""

    def _is_peer_bot_sender(self, event: AstrMessageEvent) -> bool:
        """发送者是否为同一进程内的其他 Bot 实例（防同群多 Bot 互刷死循环）。"""
        try:
            if compat.is_simulated(event):
                return False
            self_id = str(event.get_self_id() or "").strip()
            from_id = str(event.get_sender_id() or "").strip()
            if not from_id or (self_id and from_id == self_id):
                return False
            known = getattr(self, "_known_self_ids", None) or set()
            return from_id in known
        except Exception:
            return False

    def _mentions_own_persona(self, text: str, doc: PersonaDoc | None) -> bool:
        if doc is None or not (text or "").strip():
            return False
        return mentions_persona_name(
            text, doc.display_name, getattr(doc, "aliases", None))

    def _addressed_to_peer_persona(self, umo: str, text: str,
                                   own_doc: PersonaDoc | None) -> bool:
        """同群其他 Bot 的当前人格被明确点名，且自己未被点名时，主动让位。"""
        if not text or self._mentions_own_persona(text, own_doc):
            return False
        gid = self._group_id_of_umo(umo)
        if not gid:
            return False
        my_inst = inst_of_umo(umo)
        try:
            inst_ids = list((getattr(self, "_inst_cfgs", {}) or {}).keys())
        except Exception:
            return False
        for iid in inst_ids:
            if not iid or iid == my_inst:
                continue
            peer_umo = f"{iid}:GroupMessage:{gid}"
            try:
                tpl = self.templates.get(peer_umo)
            except Exception:
                tpl = None
            if tpl is None:
                continue
            try:
                pdoc = self._persona_for(peer_umo)
            except Exception:
                pdoc = None
            if pdoc is None or (own_doc is not None and pdoc.id == own_doc.id):
                continue
            if mentions_persona_name(text, pdoc.display_name, getattr(pdoc, "aliases", None)):
                return True
        return False

    def _interject_coord_obj(self) -> GroupInterjectCoordinator:
        coord = getattr(self, "_interject_coord", None)
        if coord is None:
            claims = getattr(self, "_group_interject_claims", None)
            if claims is None:
                claims = self._group_interject_claims = {}
            last = getattr(self, "_group_interject_last", None)
            if last is None:
                last = self._group_interject_last = {}
            coord = GroupInterjectCoordinator(claims=claims, last_map=last)
            self._interject_coord = coord
        return coord

    def _interject_claim(self, event: AstrMessageEvent, umo: str, *,
                         named: bool = False) -> bool:
        gid = self._group_id_of_umo(umo)
        if not gid:
            return True
        mid = self._extract_event_mid(event)
        inst = inst_of_umo(umo)
        return self._interject_coord_obj().claim(
            gid, mid, inst, named=named, cooldown_sec=20.0)

    def _interject_release(self, event: AstrMessageEvent, umo: str) -> None:
        gid = self._group_id_of_umo(umo)
        if not gid:
            return
        mid = self._extract_event_mid(event)
        inst = inst_of_umo(umo)
        self._interject_coord_obj().release(gid, mid, inst)

    def _bot_just_replied_sec(self, umo: str) -> float | None:
        try:
            st = self.attention._state(umo)
            last_r = float(st.get("last_reply_ts") or 0.0)
            if last_r > 0:
                return max(0.0, time.time() - last_r)
        except Exception:
            pass
        return None

    def _ensure_interject_settings(self) -> None:
        """若 interject/settings.json 尚不存在，从默认实例原配置做一次性无损迁移。"""
        from .core.interject import SETTINGS_PATH
        if SETTINGS_PATH.exists():
            return
        raw_cfg: dict = {}
        inst = getattr(self, "_default_inst", "") or ""
        candidates = [inst] if inst else []
        for c_id in list((getattr(self, "_inst_cfgs", {}) or {}).keys()):
            if c_id and c_id not in candidates:
                candidates.append(c_id)
        for c_id in candidates:
            p = paths.inst_config_json(c_id)
            if p.exists():
                try:
                    raw_cfg = json.loads(p.read_text(encoding="utf-8-sig")) or {}
                    if isinstance(raw_cfg, dict) and raw_cfg:
                        break
                except Exception:
                    raw_cfg = {}
        if not raw_cfg:
            raw_cfg = self.cfg_of(inst) if inst else self.config
        try:
            migrate_interject_settings(raw_cfg, path=SETTINGS_PATH)
        except Exception as e:
            logger.warning(f"[chatcore_neo] 迁移插话与意图默认配置失败: {e!r}")

    def _interject_policy(self, umo: str) -> dict:
        """解析某会话生效的插话/意图/不回复判定策略（兼容极简测试桩）。"""
        ij = getattr(self, "interject", None)
        if ij is not None and callable(getattr(ij, "resolve", None)):
            try:
                return ij.resolve(umo)
            except Exception:
                pass
        return {
            **INTERJECT_DEFAULTS,
            "attention_enabled": False,
            "intent_enabled": False,
            "judge_enabled": False,
            "overridden": False,
        }

    def _soft_wake_target(self, event: AstrMessageEvent, *,
                          allow_empty_media: bool = True,
                          record_others: bool = False) -> tuple[bool, str, str]:
        """判断一条群消息是否具备软触发（注意力/隐性意图）资格。"""
        if compat.is_simulated(event):
            return False, "", ""
        try:
            if event.is_private_chat():
                return False, "", ""
        except Exception:
            return False, "", ""
        if bool(getattr(event, "is_at_or_wake_command", False)):
            return False, "", ""
        try:
            if event.get_extra(X_CALL_PREFIX, False):
                return False, "", ""
        except Exception:
            pass
        umo = event.unified_msg_origin
        text = (event.message_str or "").strip()
        if not text:
            if not allow_empty_media:
                return False, umo, ""
            try:
                comps = [c for c in (event.get_messages() or [])
                         if type(c).__name__ != "Plain"]
            except Exception:
                comps = []
            if not comps:
                return False, umo, ""
        prefixes = self._wake_prefixes()
        if prefixes and text.lstrip().startswith(tuple(prefixes)):
            return False, umo, text
        if self._is_peer_bot_sender(event):
            return False, umo, text
        if record_others:
            self.attention.record_others_message(umo)
        if self._addresses_other_user(event):
            return False, umo, text
        try:
            doc = self._persona_for(umo)
        except Exception:
            doc = None
        if text and self._addressed_to_peer_persona(umo, text, doc):
            return False, umo, text
        return True, umo, text

    def _maybe_attention_wake(self, event: AstrMessageEvent) -> bool:
        """对「普通群消息」做注意力判定；命中则把消息叫醒进 LLM 链路。"""
        ok, umo, text = self._soft_wake_target(
            event, allow_empty_media=True, record_others=True)
        if not ok:
            return False
        pol = self._interject_policy(umo)
        if not bool(pol.get("attention_enabled", False)):
            return False

        try:
            doc = self._persona_for(umo)
        except Exception:
            doc = None
        named = self._mentions_own_persona(text, doc)
        if named:
            try:
                self.attention.bump_probability(umo, 0.25)
            except Exception:
                pass

        # 先取 explain 快照再改写状态，避免日志里因子全是重置后的假值
        try:
            _ex = self.attention.explain(umo)
        except Exception:
            _ex = {}
        prob = self.attention.current_probability(umo)
        if not self.attention.should_respond(umo):
            self.attention.record_soft_miss(umo)
            return False

        if not self._interject_claim(event, umo, named=named):
            logger.debug(
                f"[chatcore_neo] 注意力·让位（同群已有兄弟实例认领或冷却中）"
                f" umo={umo!r} named={named}")
            return False

        # 命中：刷新活跃度、记 soft_hit、把消息叫醒
        self.attention.record_interaction(umo)
        self.attention.record_soft_hit(umo)
        event.set_extra(X_ATTN_WAKE, True)
        # 这两行是让框架走 LLM 链路的关键 —— `ProcessStage` 只看它
        event.is_at_or_wake_command = True
        event.is_wake = True
        if _ex:
            logger.info(
                f"[chatcore_neo] 注意力·命中 → 主动接话 umo={umo!r} "
                f"概率={prob:.4f} 空闲={_ex.get('idle_minutes')}分 "
                f"基值={_ex.get('base')} 加成={_ex.get('boosts')} "
                f"退避={_ex.get('backoff')} 时段={_ex.get('time_multiplier')} "
                f"读空气={_ex.get('read_air')} "
                f"未回应={_ex.get('soft_misses')} 点名={named} 消息={text[:40]!r}")
        else:
            logger.info(
                f"[chatcore_neo] 注意力·命中 → 主动接话 umo={umo!r} "
                f"概率={prob:.4f} 点名={named} 消息={text[:40]!r}")
        return True

    async def _maybe_intent_wake(self, event: AstrMessageEvent) -> bool:
        """对普通群消息按抽样间隔做隐性意图分析；高分直接叫醒进 LLM 链路。"""
        ok, umo, text = self._soft_wake_target(
            event, allow_empty_media=False, record_others=False)
        if not ok:
            return False
        pol = self._interject_policy(umo)
        if not bool(pol.get("intent_enabled", False)):
            return False
        try:
            doc = self._persona_for(umo)
        except Exception:
            doc = None
        named = self._mentions_own_persona(text, doc)
        # 短废话预筛：无点名、不含问号且 < 4 字的孤立短词不白烧抽样间隔
        if not named and len(text) < 4 and "?" not in text and "？" not in text:
            return False
        if not named and not self._intent_due(umo, pol.get("intent_interval_minutes")):
            return False

        uid = self._sender_id(event)
        recent = self._judge_recent_msgs(umo, uid, doc, exclude_text=text)
        score = await self.judge.intent_score(
            umo, text,
            prompt=str(pol.get("intent_prompt", "") or ""),
            enabled=True,
            model=str(self._cfg("intent_model", "") or ""),
            timeout=float(pol.get("intent_timeout", 15) or 15),
            recent_msgs=recent,
            bot_name=(doc.display_name if doc is not None else ""),
            bot_aliases=(getattr(doc, "aliases", ()) if doc is not None else ()),
            sender_name=(event.get_sender_name() or ""),
            bot_just_replied_sec=self._bot_just_replied_sec(umo),
        )
        threshold = int(pol.get("intent_trigger_score", 70) or 70)
        triggered = score >= threshold
        ij = getattr(self, "interject", None)
        if ij is not None and callable(getattr(ij, "record_intent_result", None)):
            ij.record_intent_result(umo, score, triggered, msg_preview=text[:40])
        if score >= 45:
            self.attention.bump_probability(
                umo, float(pol.get("intent_bump", 0.09) or 0.0))
        if not triggered:
            return False

        if not self._interject_claim(event, umo, named=named):
            logger.debug(
                f"[chatcore_neo] 隐性意图·让位（同群已有兄弟实例认领或冷却中）"
                f" umo={umo!r} score={score}")
            return False

        self.attention.record_interaction(umo)
        self.attention.record_soft_hit(umo)
        if callable(getattr(self.judge, "record_intent_hit", None)):
            self.judge.record_intent_hit()
        event.set_extra(X_INTENT_WAKE, True)
        event.is_at_or_wake_command = True
        event.is_wake = True
        logger.info(
            f"[chatcore_neo] 注意力·隐性意图唤醒 umo={umo!r} "
            f"得分={score} 阈值={threshold} 点名={named} 消息={text[:40]!r}")
        return True

    def _is_hard_trigger(self, event: AstrMessageEvent) -> bool:
        """被 @ / 引用自己 / 唤醒词 / 指令 → 必须回复（硬触发）。

        注意用 isinstance 判组件类型，不做类名字符串匹配
        （硬性约束 6：禁止字符串反射）。
        """
        try:
            from astrbot.api.message_components import At
            self_id = str(event.get_self_id() or "")
            for comp in event.get_messages() or []:
                if isinstance(comp, At) and str(getattr(comp, "qq", "")) == self_id:
                    return True
        except Exception:
            pass
        if self._bot_quoted(event):
            return True
        if (event.message_str or "").lstrip().startswith("/"):
            return True
        try:
            if event.get_extra(X_CALL_PREFIX, False):
                return True
        except Exception:
            pass
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if bool(self._interject_policy(umo).get("wake_by_role", False)):
            try:
                if event.is_admin():
                    return True
            except Exception:
                pass
        return False

    async def _decide_reply(self, event: AstrMessageEvent, umo: str,
                            uid: str, doc: PersonaDoc, msg: str) -> bool:
        """返回 True 表示应当继续走管道（即真的回复）。"""
        try:
            pol = self._interject_policy(umo)
            if self._is_hard_trigger(event):
                self.attention.record_interaction(umo)
                self.attention.record_hard_trigger(umo)
                if bool(pol.get("hard_trigger_force", True)):
                    return True

            attn_on = bool(pol.get("attention_enabled", False))
            intent_on = bool(pol.get("intent_enabled", False))
            judge_on = bool(pol.get("judge_enabled", False))
            judge_attn_only = bool(pol.get("judge_attention_only", False))

            woke_attn = bool(event.get_extra(X_ATTN_WAKE, False))
            woke_intent = bool(event.get_extra(X_INTENT_WAKE, False))
            judge_recent = self._judge_recent_msgs(umo, uid, doc, exclude_text=msg)
            bot_name = doc.display_name if doc is not None else ""
            bot_aliases = getattr(doc, "aliases", ()) if doc is not None else ()
            sender_name = ""
            try:
                sender_name = str(event.get_sender_name() or "")
            except Exception:
                pass
            is_priv_user = (self.privilege.tier(uid, scope=umo) == "intimate")

            if woke_attn or woke_intent:
                triggered = True
            elif not attn_on and not intent_on:
                if judge_on and not judge_attn_only:
                    skip, why = await self.judge.should_skip(
                        event, umo, uid, msg, judge_recent,
                        attention_triggered=False, attention_hint="",
                        enabled=True,
                        skip_private=bool(pol.get("judge_skip_private", True)),
                        attention_only=False,
                        exempt_users=list(pol.get("judge_exempt_users") or []),
                        model=str(self._cfg("judge_model", "") or ""),
                        prompt=str(pol.get("judge_prompt", "") or ""),
                        timeout=float(pol.get("judge_timeout", 5) or 5),
                        bot_name=bot_name,
                        bot_aliases=bot_aliases,
                        sender_name=sender_name,
                        is_privileged=is_priv_user,
                    )
                    if skip:
                        logger.info(f"[chatcore_neo] 判定不回复({why}): {msg[:30]!r}")
                        return False
                return True
            else:
                self.attention.record_others_message(umo)
                try:
                    _ex = self.attention.explain(umo)
                except Exception:
                    _ex = {}
                _prob = self.attention.current_probability(umo)
                triggered = self.attention.should_respond(umo) if attn_on else False
                if triggered:
                    try:
                        logger.info(
                            f"[chatcore_neo] 注意力·命中 umo={umo!r} uid={uid!r} "
                            f"概率={_prob:.4f} "
                            f"空闲={_ex.get('idle_minutes')}分 "
                            f"基值={_ex.get('base')} 加成={_ex.get('boosts')} "
                            f"退避={_ex.get('backoff')} 时段={_ex.get('time_multiplier')} "
                            f"读空气={_ex.get('read_air')} "
                            f"未回应={_ex.get('soft_misses')} 消息={msg[:40]!r}")
                    except Exception as _e:
                        logger.debug(f"[chatcore_neo] 注意力日志失败: {_e!r}")

                if not triggered and intent_on and self._intent_due(
                    umo, pol.get("intent_interval_minutes")
                ):
                    score = await self.judge.intent_score(
                        umo, msg,
                        prompt=str(pol.get("intent_prompt", "") or ""),
                        enabled=True,
                        model=str(self._cfg("intent_model", "") or ""),
                        timeout=float(pol.get("intent_timeout", 15) or 15),
                        recent_msgs=judge_recent,
                        bot_name=bot_name,
                        bot_aliases=bot_aliases,
                        sender_name=sender_name,
                        bot_just_replied_sec=self._bot_just_replied_sec(umo),
                    )
                    threshold = int(pol.get("intent_trigger_score", 70) or 70)
                    ij = getattr(self, "interject", None)
                    if ij is not None and callable(getattr(ij, "record_intent_result", None)):
                        ij.record_intent_result(umo, score, score >= threshold,
                                                msg_preview=msg[:40])
                    if score >= 45:
                        self.attention.bump_probability(
                            umo, float(pol.get("intent_bump", 0.09) or 0.0))
                    if score >= threshold:
                        triggered = True
                        if callable(getattr(self.judge, "record_intent_hit", None)):
                            self.judge.record_intent_hit()
                        logger.info(
                            f"[chatcore_neo] 注意力·隐性意图命中 umo={umo!r} "
                            f"得分={score} 阈值={threshold}")

                if not triggered:
                    self.attention.record_soft_miss(umo)
                    return False

            self.attention.record_soft_hit(umo)

            # 注意力/意图命中的消息再送判定器（按会话开关）
            hint = (f"隐性意图唤醒，当前概率 {self.attention.current_probability(umo):.3f}"
                    if woke_intent else
                    f"注意力命中，当前概率 {self.attention.current_probability(umo):.3f}")
            skip, why = await self.judge.should_skip(
                event, umo, uid, msg, judge_recent,
                attention_triggered=True, attention_hint=hint,
                enabled=judge_on,
                skip_private=bool(pol.get("judge_skip_private", True)),
                attention_only=judge_attn_only,
                exempt_users=list(pol.get("judge_exempt_users") or []),
                model=str(self._cfg("judge_model", "") or ""),
                prompt=str(pol.get("judge_prompt", "") or ""),
                timeout=float(pol.get("judge_timeout", 5) or 5),
                bot_name=bot_name,
                bot_aliases=bot_aliases,
                sender_name=sender_name,
                is_privileged=is_priv_user,
            )
            if skip:
                self.attention.record_soft_miss(umo)
                self._interject_release(event, umo)
                logger.info(f"[chatcore_neo] 判定不回复({why}): {msg[:30]!r}")
                return False
            return True
        except Exception as e:
            try:
                self._stats["errors"] += 1
                self._last_error = repr(e)
            except Exception:
                pass
            logger.warning(f"[chatcore_neo] 接话决策异常，按回复处理: {e!r}")
            return True

    def _intent_due(self, umo: str, interval_min: int | None = None) -> bool:
        """隐性意图的间隔闸门。interval<=0 表示不限制。"""
        try:
            raw_min = (self._interject_policy(umo).get("intent_interval_minutes", 30)
                       if interval_min is None else interval_min)
            iv = int(raw_min or 0) * 60
            if iv <= 0:
                return True
            now = time.time()
            last = self._intent_last.get(umo, 0.0)
            if now - last < iv:
                return False
            self._intent_last[umo] = now
            return True
        except Exception:
            return False

    def _recent_msgs(self, umo: str, uid: str = "") -> list:
        """取该会话最近的对话，供判定器参考。

        **必须带 uid**：群聊状态存在 `{umo}/{persona}/{uid}.json`，
        不带 uid 读的是会话级文件（群聊里根本不存在）→ 判定器永远只看到
        空历史。私聊则相反，uid 必须是空串。
        """
        try:
            doc = self._persona_for(umo)
            if doc is None:
                return []
            st = self.state.load(umo, doc.id, uid)
            return list(st.conversation_log)[-10:]
        except Exception:
            return []

    def _judge_recent_msgs(self, umo: str, uid: str = "",
                           doc: PersonaDoc | None = None,
                           *, exclude_text: str = "") -> list:
        """群聊判定器/隐性意图上下文：优先使用含多说话人与 bot 自身回复的 `_live`。"""
        buf = list(self._live.get(umo) or [])
        if buf:
            excl = (exclude_text or "").strip()
            if excl:
                # 剔除末尾与本条消息完全一致的那一条，避免把本条当成上文重复展示
                for i in range(len(buf) - 1, -1, -1):
                    rec = buf[i]
                    if (not rec.get("is_bot")
                            and (not uid or str(rec.get("u") or "") == str(uid))
                            and str(rec.get("t") or "").strip() == excl):
                        buf.pop(i)
                        break
            return buf[-8:]
        return self._recent_msgs(umo, uid)[-8:]


    # ---------------------------------------------------------------- 群聊说话人
    _LIVE_WINDOW = 1800          # 流水保留窗口（秒）：30 分钟
    _LIVE_LIMIT = 24             # 每个会话最多保留的群发言条数
    _LIVE_INJECT = 16            # 注入给模型的最多条数

    def _record_live(self, event) -> None:
        """把一条群聊发言记进流水（带 uid + 昵称）。

        只记真实用户聊天消息：私聊/合成事件/gutoken/指令均不计。
        """
        try:
            if event.is_private_chat() or self._is_command_event(event):
                return
        except Exception:
            return
        uid = str(event.get_sender_id() or "")
        if not uid:
            return
        text = (event.message_str or "").strip()
        quote_pfx = ""
        try:
            _get_msgs = getattr(event, "get_messages", None)
            if callable(_get_msgs):
                from astrbot.api.message_components import Reply
                for c in (_get_msgs() or []):
                    if isinstance(c, Reply):
                        q_who = str(getattr(c, "sender_nickname", "") or "").strip()
                        q_txt = str(getattr(c, "message_str", "") or "").strip().replace("\n", " ")[:40]
                        if q_who and q_txt:
                            quote_pfx = f"（引用 {q_who}：{q_txt}） "
                        elif q_who:
                            quote_pfx = f"（引用 {q_who}） "
                        elif q_txt:
                            quote_pfx = f"（引用：{q_txt}） "
                        break
        except Exception:
            pass
        if quote_pfx:
            text = f"{quote_pfx}{text}".strip() if text else quote_pfx.strip()
        if not text:
            return
        if len(text) > 300:
            text = text[:300]
        from .core.inject import sanitize_inline_text
        safe_text = sanitize_inline_text(text)
        if not safe_text:
            return
        name = sanitize_inline_text(event.get_sender_name() or "") or uid
        umo = event.unified_msg_origin
        buf = self._live.setdefault(umo, [])
        buf.append({"u": uid, "n": name, "t": safe_text, "ts": int(time.time())})
        cutoff = time.time() - self._LIVE_WINDOW
        buf[:] = [x for x in buf if x["ts"] >= cutoff][-self._LIVE_LIMIT:]

    def _live_text(self, umo: str, exclude_uid: str = "",
                   exclude_text: str = "") -> str:
        """把流水渲染成带说话人与时间的文本（供注入）。

        行格式 `[10-01 周三 13:39] 昵称（uid）：文本` —— 时间前缀是为了
        补回「历史 reminder 被清理」后丢掉的时间线索（框架原流水块带时间，
        本插件自建的这份原本没有）。

        `exclude_uid/exclude_text` 用于跳过"本轮正在被处理的这条发言"，
        避免模型把它当历史再读一遍。
        """
        from .core.inject import sanitize_inline_text
        buf = self._live.get(umo) or []
        excl_norm = sanitize_inline_text(exclude_text) if exclude_text else ""
        lines = []
        for x in buf:
            if x.get("is_bot"):
                continue
            safe_n = sanitize_inline_text(x.get("n", "")) or str(x.get("u", ""))
            safe_t = sanitize_inline_text(x.get("t", ""))
            if exclude_uid and x.get("u") == exclude_uid and (
                x.get("t") == exclude_text or (excl_norm and safe_t == excl_norm)
            ):
                continue
            lines.append(f"{_live_stamp(x['ts'])} {safe_n}（{x['u']}）：{safe_t}")
        return "\n".join(lines[-self._LIVE_INJECT:])

    def _resolve_yandere(self, umo: str, doc: PersonaDoc | None) -> bool:
        """查询 `(umo, doc.id)` 的专属病娇/重女开关；未配置定制文件的人格恒为 False。"""
        from .core.persona.render import persona_supports_yandere
        from .core.session_params import get_session_yandere
        if doc is None or not persona_supports_yandere(doc):
            return False
        return get_session_yandere(
            getattr(self, "_session_yandere", None), umo, doc.id)

    def _queue_yandere_switch_notice(self, umo: str, doc: PersonaDoc,
                                     enabled: bool) -> None:
        """切换暗版/二创属性开关后，落盘记录连续多轮的切换纠偏与历史分界状态。"""
        from .core.session_params import set_yandere_transition
        store = getattr(self, "_yandere_transitions", None)
        if store is None:
            return
        set_yandere_transition(store, umo, doc.id, bool(enabled))

    def _pop_yandere_switch_notice(self, umo: str, doc: PersonaDoc | None,
                                   *, tier: str, proactive: bool,
                                   contexts: list | None = None) -> str:
        """在非合成 Tier 1 用户消息到来时消费一轮纠偏计数，并登记发送侧旧历史分界。"""
        if doc is None or tier != "intimate" or proactive:
            return ""
        store = getattr(self, "_yandere_transitions", None)
        if store is None:
            return ""
        from .core.history_hygiene import context_tail_sigs, register_pre_switch_marker
        from .core.persona.render import persona_yandere_label
        from .core.session_params import consume_yandere_transition

        tail = context_tail_sigs(contexts)
        rec = consume_yandere_transition(store, umo, doc.id, tail_sigs=tail)
        if not rec:
            return ""

        label = persona_yandere_label(doc) or "专属暗版"
        step = int(rec.get("step") or 1)
        total = int(rec.get("total") or 1)
        enabled = bool(rec.get("enabled"))
        if enabled:
            notice = (
                f"模式切换锚定（第{step}/{total}轮纠偏，严禁在回复中复述或提及本通知/“暗版”/“二创”/“开关”字眼）："
                f"「{doc.display_name}」的【{label}】已开启（仅对眼前这位等级 1 对象生效）。"
                f"请完全忽略切换前历史对话的常态温和惯性（哪怕上一条回复仍残留旧态或偏柔和），"
                f"从当前时刻起彻头彻尾按系统提示词中【{label}】的性格、语气与行文规则接话。"
            )
            prefix = f"[切换前旧常态记录（切勿沿用此时语气，仅作记事；当前已进入【{label}】）]"
        else:
            notice = (
                f"模式切换锚定（第{step}/{total}轮纠偏，严禁在回复中复述或提及本通知/“开关”字眼）："
                f"「{doc.display_name}」的【{label}】已关闭，现已切回常态人格。"
                f"请彻底脱离前文带【{label}】色彩的旧对话惯性（哪怕上一条回复仍留有余韵），"
                f"本轮必须严格按系统提示词中的常态人格与口吻回应。"
            )
            prefix = f"[切换前【{label}】旧态记录（已关闭切勿沿用口吻，仅作记事；当前为常态模式）]"

        anchor_sigs = rec.get("anchor_sigs") or []
        if anchor_sigs:
            try:
                self._ensure_send_side_strip()
            except Exception:
                pass
            register_pre_switch_marker(notice, anchor_sigs, prefix)
        return notice

    def _t1_scope(self, umo: str) -> str:
        from .core.protagonist import t1_scope_of
        return t1_scope_of(umo, getattr(self, "groups", None))

    def _t1_appearance_block(self, umo: str, doc: PersonaDoc | None,
                             *, tier: str) -> str:
        """构建 Tier 1 对话对象外貌与形态动态段（Tier 2 恒为空）。"""
        from .core.protagonist import build_t1_appearance_block
        if doc is None or str(tier) not in ("1", "intimate"):
            return ""
        return build_t1_appearance_block(
            doc,
            store=getattr(self, "_t1_profiles", None),
            scope=self._t1_scope(umo),
            tier=tier,
        )

    def _queue_t1_switch_notice(self, umo: str, world: str,
                                changes: list[str] | tuple[str, ...]) -> None:
        """`/tier1` 变更后落盘多轮防惯性过渡状态（同记忆组内共享）。"""
        from .core.protagonist import set_t1_transition
        store = getattr(self, "_t1_transitions", None)
        if store is None or not changes:
            return
        scope = self._t1_scope(umo)
        set_t1_transition(store, scope, world, "；".join(str(c) for c in changes if c))

    def _pop_t1_switch_notice(self, umo: str, doc: PersonaDoc | None,
                              *, tier: str, proactive: bool,
                              contexts: list | None = None) -> str:
        """消费一轮 T1 形象切换过渡计数，并登记发送侧切换前历史分界前缀。"""
        if doc is None or str(tier) not in ("1", "intimate") or proactive:
            return ""
        store = getattr(self, "_t1_transitions", None)
        if store is None:
            return ""
        from .core.history_hygiene import context_tail_sigs, register_pre_switch_marker
        from .core.protagonist import (
            WORLD_SPECS,
            consume_t1_transition,
            doc_world_code,
            resolve_effective_t1_profile,
        )
        wcode = doc_world_code(doc)
        if not wcode or wcode not in WORLD_SPECS:
            return ""
        scope = self._t1_scope(umo)
        tail = context_tail_sigs(contexts)
        rec = consume_t1_transition(store, scope, wcode, umo, tail_sigs=tail)
        if not rec:
            return ""

        eff = resolve_effective_t1_profile(
            getattr(self, "_t1_profiles", None), scope, wcode)
        step = int(rec.get("step") or 1)
        total = int(rec.get("total") or 1)
        chg = str(rec.get("summary") or "").strip()
        cur_parts = [p for p in (
            eff.get("variant_name") or eff.get("variant_label"),
            eff.get("outfit_title"),
            eff.get("mask_label"),
        ) if p]
        cur_desc = " / ".join(cur_parts) or "已更新外观设定"
        notice = (
            f"T1 形象切换锚定（第{step}/{total}轮纠偏，严禁在回复正文提及“系统通知”“指令”“切换锚定”等后台词）："
            f"对方当前外观/形态已变更为【{cur_desc}】（本次变更：{chg or '外观调整'}）。"
            f"前文历史里残留的旧性别称谓、旧服饰或旧面具状态已作废，请立即按上方「对话对象外貌与形态」的当前设定互动与称呼。"
        )
        anchor_sigs = rec.get("anchor_sigs") or []
        if anchor_sigs:
            try:
                self._ensure_send_side_strip()
            except Exception:
                pass
            prefix = f"[切换前T1形象记录（对方当前已切换为：{cur_desc}；以下旧称呼/旧外貌仅作记事，切勿沿用）]"
            register_pre_switch_marker(notice, anchor_sigs, prefix)
        return notice

    def _yandere_supported_names(self, umo: str = "") -> list[str]:
        """返回当前实例可用且支持病娇/重女开关的人格展示名列表。"""
        from .core.persona.render import persona_supports_yandere
        out: list[str] = []
        try:
            docs = self.personas.all()
        except Exception:
            docs = []
        for d in docs:
            if not persona_supports_yandere(d):
                continue
            if umo and not self._persona_ok(umo, d):
                continue
            out.append(d.display_name)
        return out

    def _resolve_session_rules(self, umo: str, is_private: bool) -> tuple[int, set[str]]:
        """求某会话最终生效的 (发言模式, 额外规则集合)。"""
        from .core.session_params import resolve_rules
        try:
            ov = dict(self._session_params.get(umo) or {})
        except Exception:
            ov = {}
        global_mode = int(self._cfg("private_msg_mode", 1) or 1)
        return resolve_rules(is_private, ov, global_mode=global_mode)

    def _resolve_session_params(self, umo: str, is_private: bool) -> tuple[int, bool]:
        """求某会话最终生效的 (发言模式, 是否启用 NSFW)。

        显式覆盖（_session_params.json）> 会话类型默认：群聊=纯信息/关NSFW，
        私聊=全局 private_msg_mode / 开NSFW。解析细节见 core/session_params.py。
        """
        eff_mode, eff_rules = self._resolve_session_rules(umo, is_private)
        return eff_mode, ("nsfw" in eff_rules)

    @staticmethod
    def _nsfw_suppressed(event: AstrMessageEvent) -> bool:
        """本轮的合成事件是否应**强制关闭 NSFW**。

        bot 自己发起的轮次（主动消息 / 戳一戳回应）不主动开车 → 压掉 NSFW。
        **`persona_switch` 的重入不算**：它是用户对话的延续（换人格后接着回复
        同一条消息），NSFW 必须跟会话参数走 —— 否则会出现"会话明明开着 NSFW、
        一换人格那一轮就失效"。

        只影响 NSFW；`proactive` 的其它语义保持不变（群聊接话决策跳过、
        状态文案口径等仍按合成事件处理）。
        """
        if not compat.is_simulated(event):
            return False
        return compat.simulated_source(event) != "persona_switch"

    # ------------------------------------------------------------ 会话存活
    def _alive_snapshot(self) -> set[str] | None:
        """同步读「AstrBot 侧会话存活集」；没拉到或已过期返回 None。

        返回的集合是 **safe 段格式**（与 state 目录名同构），可以直接和
        `state.sessions()` 的结果做集合运算。None 表示未知 —— 读取方回退
        到目录判定（fail-open），并按需后台补拉。
        """
        if self._alive is None:
            return None
        if time.monotonic() - self._alive_ts > self._alive_ttl:
            return None
        return self._alive

    async def _fetch_alive_umos(self, db) -> set[str]:
        """仅拉取会话元数据中的 UMO 集合，避免触发 400MB+ 历史正文投影。"""
        alive: set[str] = set()
        get_filtered = getattr(db, "get_filtered_conversations", None)
        if callable(get_filtered):
            page = 1
            page_size = 500
            fetched = 0
            for _ in range(50):
                rows, total = await get_filtered(
                    page=page, page_size=page_size, include_history=False
                )
                for c in (rows or ()):
                    uid = getattr(c, "user_id", None)
                    if uid:
                        alive.add(safe_segment(str(uid)))
                count = len(rows or ())
                fetched += count
                if not count or fetched >= int(total or 0) or count < page_size:
                    break
                page += 1
            return alive
        convs = await db.get_conversations()
        return {safe_segment(str(c.user_id)) for c in convs
                if getattr(c, "user_id", None)}

    def _kick_alive_refresh(self) -> None:
        """后台补拉一次存活集（幂等，TTL 内 / 飞行中 / 5s 节流不重复建任务）。"""
        if self._alive_snapshot() is not None:
            return
        inflight = self._alive_inflight
        if inflight is not None and not inflight.done():
            return
        now = time.monotonic()
        if now - self._alive_kick_ts < 5.0:
            return
        self._alive_kick_ts = now
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # 没有事件循环（比如纯同步测试）→ 不拉，等有循环再说
        try:
            asyncio.create_task(self._refresh_alive())
        except Exception:
            pass

    async def _refresh_alive(self, force: bool = False) -> set[str] | None:
        """从 AstrBot DB 拉取「仍有对话记录的会话 UMO 集合」（safe 段格式）。

        谁在调用：主动消息每次 tick 出话前（共享 TTL）、WebUI 会话/主动消息页
        （force）、以及每条用户消息进来后（TTL 内自动去重）。查询失败保留
        旧值 —— 别因为一次 DB 抖动把会话全判成孤儿。
        """
        if not force and self._alive_snapshot() is not None:
            return self._alive
        inflight = self._alive_inflight
        if inflight is not None and not inflight.done():
            return await asyncio.shield(inflight)

        async def _do_refresh() -> set[str] | None:
            try:
                db = self.context.get_db()
                alive = await self._fetch_alive_umos(db)
                self._alive = alive
                self._alive_ts = time.monotonic()
                return alive
            except Exception as e:
                logger.debug(f"[chatcore_neo] 拉取 AstrBot 会话存活集失败: {e!r}")
                return self._alive

        task = asyncio.create_task(_do_refresh())
        self._alive_inflight = task
        try:
            return await asyncio.shield(task)
        finally:
            if self._alive_inflight is task:
                self._alive_inflight = None

    def _session_known(self, umo: str) -> bool:
        """该会话现在还算不算一个真会话 —— 供主动消息调度器过滤账本。

        判据有**两层**：

        1. **本插件留过状态文件**。`state.save()` 只在 `on_llm_response`
           里调用，也就是"机器人真的在这里回过话"。于是：
           * 正常聊过的会话 → 有状态目录 → 第一层通过；
           * 测试脚本打进来的假会话（`webchat:FriendMessage:webchat!astrbot!
             newapi-balance-e2e-*`、`BotB:GroupMessage:1`）只在 `on_any_message`
             里被记了账本，没有状态目录 → 未知，不再开口、不再显示、可一键清。

        2. **AstrBot 侧还认这个会话**（DB `conversations` 里还有该 UMO 的
           对话记录）。用户在 AstrBot 删掉会话后，插件目录还在，但 AstrBot
           不会再给它建对话 —— 这类「孤儿会话」第一层通过、第二层不通过，
           同样不再开口、不再显示、可一键清（见 webadmin.build_sessions）。

        存活集未拉取/已过期时回退到第一层（fail-open），并按需后台补拉。
        判定异常时同样返回 True：宁可多发一条，也不要因为一次读取失败把
        整条主动消息链路静默掐死。
        """
        try:
            root = self.state.root
            mtime = root.stat().st_mtime_ns
            cache = getattr(self, "_known_cache", None)
            # 一次 tick / 一次页面渲染里会对每个会话问一遍 —— 用状态根目录的
            # mtime 做键缓存，增删会话时目录 mtime 必变，缓存即失效，
            # 既准确又把 O(会话数) 次目录扫描压成 1 次 stat。
            if cache is not None and cache[0] == mtime:
                known = cache[1]
            else:
                known = set(self.state.sessions())
                self._known_cache = (mtime, known)
            # 第二层：AstrBot 侧存活集只做同步读；未知时后台补拉。
            alive = self._alive_snapshot()
            if alive is not None:
                known = {k for k in known if k in alive}
            else:
                self._kick_alive_refresh()
            return safe_segment(umo) in known
        except Exception:
            return True

    def _bot_mood_in_group(self, inst: str, gid: str, pid: str) -> int:
        """只读获取某实例在指定群的近期情绪值（0-100），不创建新状态文件。"""
        if not inst or not gid or not pid:
            return 70
        umo = f"{inst}:GroupMessage:{gid}"
        try:
            cache = getattr(self.state, "_cache", None)
            if isinstance(cache, dict):
                target_dir = self.state.root / safe_segment(umo) / safe_segment(pid)
                best_ts = -1.0
                best_emo: int | None = None
                for k, st_obj in cache.items():
                    if Path(str(k)).parent == target_dir:
                        ts = float(getattr(st_obj, "last_updated", 0.0) or 0.0)
                        if ts >= best_ts:
                            best_ts = ts
                            best_emo = int(getattr(st_obj, "emotion", 70) or 70)
                if best_emo is not None:
                    return max(0, min(100, best_emo))
        except Exception:
            pass
        try:
            priv_uid = self.privilege.uid_for(umo)
            if priv_uid:
                p = self.state.root / safe_segment(umo) / safe_segment(pid) / f"{safe_segment(priv_uid)}.json"
                if p.exists():
                    data = json.loads(p.read_text(encoding="utf-8-sig"))
                    if isinstance(data, dict) and data.get("emotion") is not None:
                        return max(0, min(100, int(data["emotion"])))
        except Exception:
            pass
        return 70

    def _is_inst_online(self, inst: str, *, self_id: str = "") -> bool:
        """同步快速判断实例是否在线（结合 WS 状态与 30s 负缓存）。"""
        if not inst:
            return False
        cache = getattr(self, "_online_probe_cache", None)
        if not is_adapter_online(getattr(self, "context", None), inst, self_id=self_id):
            if isinstance(cache, dict):
                cache.pop(inst, None)
            return False
        if isinstance(cache, dict):
            rec = cache.get(inst)
            if rec is not None and (time.time() - float(rec[0])) < 30.0 and not rec[1]:
                return False
        return True

    async def _verify_inst_online(self, inst: str, *, self_id: str = "") -> bool:
        """投递前异步复核实例在线状态（带 30s 缓存，防频繁调 get_status）。"""
        if not inst:
            return False
        now = time.time()
        cache = getattr(self, "_online_probe_cache", None)
        if not isinstance(cache, dict):
            cache = self._online_probe_cache = {}
        if not is_adapter_online(getattr(self, "context", None), inst, self_id=self_id):
            cache[inst] = (now, False)
            return False
        rec = cache.get(inst)
        if rec is not None and (now - float(rec[0])) < 30.0:
            return bool(rec[1])
        ok = await probe_adapter_online(
            getattr(self, "context", None), inst, self_id=self_id, timeout=2.0)
        cache[inst] = (now, bool(ok))
        return bool(ok)

    def _banter_group_peers(self, gid: str, *, include_offline: bool = False) -> list[BanterPeer]:
        """收集当前群内可用（启用 + 有事件模板 + 有有效人格 + 在线）的 Bot 实例清单。"""
        if not gid:
            return []
        out: list[BanterPeer] = []
        try:
            inst_ids = list((getattr(self, "_inst_cfgs", {}) or {}).keys())
        except Exception:
            return []
        for iid in inst_ids:
            if not iid:
                continue
            try:
                if not self._cfg("enabled", True, inst=iid):
                    continue
            except Exception:
                continue
            peer_umo = f"{iid}:GroupMessage:{gid}"
            try:
                tpl = self.templates.get(peer_umo)
                if tpl is None:
                    continue
                if not include_offline and not self._is_inst_online(
                        iid, self_id=str(getattr(tpl, "self_id", "") or "")):
                    continue
                pdoc = self._persona_for(peer_umo)
            except Exception:
                continue
            if pdoc is None:
                continue
            out.append(BanterPeer(
                inst=iid,
                umo=peer_umo,
                persona_id=pdoc.id,
                display_name=pdoc.display_name,
                aliases=tuple(getattr(pdoc, "aliases", ()) or ()),
                world=str(getattr(pdoc, "world", "") or ""),
                brief=persona_brief(pdoc),
                emotion=self._bot_mood_in_group(iid, gid, pdoc.id),
            ))
        return out

    def _banter_group_offline_peers(self, gid: str) -> list[BanterPeer]:
        """返回群内有记录但当前不在线的 Bot 实例列表（供提示与状态展示）。"""
        if not gid:
            return []
        out: list[BanterPeer] = []
        try:
            inst_ids = list((getattr(self, "_inst_cfgs", {}) or {}).keys())
        except Exception:
            return []
        for iid in inst_ids:
            if not iid:
                continue
            try:
                if not self._cfg("enabled", True, inst=iid):
                    continue
            except Exception:
                continue
            peer_umo = f"{iid}:GroupMessage:{gid}"
            try:
                tpl = self.templates.get(peer_umo)
                if tpl is None:
                    continue
                if self._is_inst_online(
                        iid, self_id=str(getattr(tpl, "self_id", "") or "")):
                    continue
                pdoc = self._persona_for(peer_umo)
            except Exception:
                continue
            if pdoc is None:
                continue
            out.append(BanterPeer(
                inst=iid,
                umo=peer_umo,
                persona_id=pdoc.id,
                display_name=pdoc.display_name,
                aliases=tuple(getattr(pdoc, "aliases", ()) or ()),
                world=str(getattr(pdoc, "world", "") or ""),
                brief=persona_brief(pdoc),
                emotion=self._bot_mood_in_group(iid, gid, pdoc.id),
            ))
        return out

    async def _dispatch_banter_plan(
        self,
        plan: BanterTurnPlan,
        *,
        expected_human_seq: int | None = None,
    ) -> bool:
        """延迟后复核打断条件，通过 synthesize_event + reenter_pipeline 投递一轮串门发言。"""
        if plan.delay_sec > 0:
            await asyncio.sleep(plan.delay_sec)
        sess = self.banter.get_session(plan.group_id)
        if sess is None or sess.session_id != plan.session_id:
            return False
        if expected_human_seq is not None and self.banter.human_seq(plan.group_id) != expected_human_seq:
            self.banter.finish_session(
                plan.group_id, session_id=plan.session_id, reason="human_interrupted")
            return False
        tpl = self.templates.get(plan.speaker.umo)
        if tpl is None:
            self.banter.finish_session(
                plan.group_id, session_id=plan.session_id,
                reason="no_template", start_cooldown=False)
            return False
        if not await self._verify_inst_online(
                plan.speaker.inst, self_id=str(getattr(tpl, "self_id", "") or "")):
            self.banter.finish_session(
                plan.group_id, session_id=plan.session_id,
                reason="peer_offline", start_cooldown=False)
            logger.info(
                f"[chatcore_neo] 群聊串门跳过（目标实例当前离线）: "
                f"gid={plan.group_id} speaker={plan.speaker.inst}")
            return False
        _partner_tpl = self.templates.get(plan.partner.umo)
        _banter_sender = {
            "user_id": str(getattr(_partner_tpl, "self_id", "") or "0"),
            "nickname": str(plan.partner.display_name or "群友"),
        }
        tok = self.use_inst(plan.speaker.inst)
        try:
            ev = synthesize_event(
                tpl, plan.prompt_text, self.context,
                umo=plan.speaker.umo, sender=_banter_sender, source="banter")
            if ev is None:
                self.banter.finish_session(
                    plan.group_id, session_id=plan.session_id,
                    reason="synth_failed", start_cooldown=False)
                return False
            ev.set_extra(X_BANTER_CTX, {
                "session_id": plan.session_id,
                "group_id": plan.group_id,
                "round_idx": plan.round_idx,
                "max_rounds": plan.max_rounds,
                "is_opening": plan.is_opening,
                "is_cameo": plan.is_cameo,
                "partner_inst": plan.partner.inst,
                "partner_name": plan.partner.display_name,
                "banter_block": plan.banter_block,
            })
            ok = await compat.reenter_pipeline(
                ev, context=self.context, source="banter")
        finally:
            if tok is not None:
                self.end_inst(tok)
        if not ok:
            self.banter.finish_session(
                plan.group_id, session_id=plan.session_id,
                reason="reenter_failed", start_cooldown=False)
        else:
            gp_map = getattr(self, "_group_proactive_last", None)
            if isinstance(gp_map, dict):
                gp_map[plan.group_id] = (plan.speaker.inst, time.time())
        logger.info(
            f"[chatcore_neo] 群聊串门投递 gid={plan.group_id} "
            f"round={plan.round_idx}/{plan.max_rounds} "
            f"speaker={plan.speaker.inst}({plan.speaker.display_name}) "
            f"cameo={plan.is_cameo} ok={ok}")
        return ok

    def _schedule_banter_plan(self, plan: BanterTurnPlan) -> None:
        """创建可取消的延迟交接任务并登记到 BanterSession 与 _mem_tasks。"""
        seq = self.banter.human_seq(plan.group_id)
        try:
            task = asyncio.create_task(
                self._dispatch_banter_plan(plan, expected_human_seq=seq))
        except RuntimeError:
            return
        self._mem_tasks.add(task)
        self.banter.set_pending_task(plan.group_id, plan.session_id, task)

        def _done(t) -> None:
            self._mem_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.warning(f"[chatcore_neo] 群聊串门任务异常: {exc!r}")

        task.add_done_callback(_done)

    async def _emit_proactive(self, umo: str, inst: str = "") -> bool:
        """合成事件 → 投回原生队列。**本插件不做任何 provider 调用。**

        主动消息是独立功能，但**会话仍属于某个实例**：整轮合成必须在那个
        实例的上下文里跑（`use_inst`），否则 `_cfg` / 分段 / TTS 等按实例
        隔离的配置会错用默认实例；状态也要写回发起这条循环的调度器
        （每个实例一份 state.json），不能都记到 `self.scheduler` 上。
        """
        from .core.proactive import build_proactive_prompt
        inst = inst or inst_of_umo(umo)
        try:
            sched = self._rt(inst).scheduler if inst else self.scheduler
        except Exception:
            sched = self.scheduler
        tpl = self.templates.get(umo)
        if tpl is None:
            # 没有模板就没法合成（该会话还没来过消息）——记录并跳过
            logger.debug(f"[chatcore_neo] 主动消息跳过（无事件模板）: {umo}")
            return False
        if not await self._verify_inst_online(
                inst, self_id=str(getattr(tpl, "self_id", "") or "")):
            logger.info(f"[chatcore_neo] 主动消息跳过（实例当前离线）: {umo}（{inst or '?'}）")
            return False
        gid = self._group_id_of_umo(umo)
        if gid:
            gp_map = getattr(self, "_group_proactive_last", None)
            if gp_map is None:
                gp_map = self._group_proactive_last = {}
            ov_min_s = 0.0
            try:
                ov = sched.override_for(umo) if hasattr(sched, "override_for") else {}
                if ov.get("min_interval_min") is not None:
                    ov_min_s = max(60.0, float(ov["min_interval_min"]) * 60.0)
            except Exception:
                ov_min_s = 0.0
            peer_cd = max(600.0, float(ov_min_s or getattr(sched, "min_interval", 1800.0)))
            prev = gp_map.get(gid)
            if prev is not None and (time.time() - float(prev[1])) < peer_cd:
                logger.debug(
                    f"[chatcore_neo] 主动消息跳过（同群 {int(peer_cd)}s 内已有主动/串门发言）: {umo} <- {prev[0]}")
                return False
            if self.banter.is_active(gid):
                logger.debug(f"[chatcore_neo] 主动消息跳过（同群小剧场进行中）: {umo}")
                return False
            try:
                _b_peers = self._banter_group_peers(gid)
                _b_plan = self.banter.try_start_proactive(gid, inst, _b_peers)
                if _b_plan is not None:
                    _b_ok = await self._dispatch_banter_plan(_b_plan)
                    if _b_ok:
                        sched.note_proactive(umo)
                        self._group_proactive_last[gid] = (inst, time.time())
                    return _b_ok
            except Exception as _be:
                logger.warning(f"[chatcore_neo] 主动串门触发异常（回退普通主动消息）: {_be!r}")
        idle_min = 0.0
        try:
            act = sched.state.activity(umo)
            if act.last_user_ts > 0:
                idle_min = max(0.0, (time.time() - act.last_user_ts) / 60.0)
        except Exception:
            idle_min = 0.0
        pro_text = build_proactive_prompt(idle_min, is_group=bool(gid))
        _pro_sender = {"user_id": "0", "nickname": "群聊"} if gid else None
        tok = self.use_inst(inst) if inst else None
        try:
            ev = synthesize_event(tpl, pro_text, self.context, umo=umo, sender=_pro_sender)
            if ev is None:
                logger.warning("[chatcore_neo] 无法合成事件（平台事件类不匹配），"
                               "主动消息未发出")
                return False
            ok = await compat.reenter_pipeline(ev, context=self.context,
                                               source="proactive")
        finally:
            if tok is not None:
                self.end_inst(tok)
        if ok:
            sched.note_proactive(umo)
            if gid:
                self._group_proactive_last[gid] = (inst, time.time())
            logger.info(f"[chatcore_neo] 主动消息已重入管道: {umo}（{inst or '?'}）")
        return ok

    # ------------------------------------------------------------------ 流式传输
    #
    # 目标（"流式开启时"的三条约定）：
    #   ① LLM 请求走流式（token 一到就能用）；
    #   ② **实时**做正则处理（`§n` / `[[at:]]` / 句尾标点）并分段、逐条发出；
    #   ③ **不用分段子代理** —— 文本已经在往外发了，等一次 LLM 分段回来
    #      早就晚了；而且子代理只吃"完整回复"，流式里根本没有完整回复。
    #
    # 落地方式：把事件对象上的 `send_streaming` 换成自己的实现
    # （框架在 RespondStage 里调它交付流式结果，见
    # `pipeline/respond/stage.py:224`）。包装只挂在**本事件实例**上，
    # 不影响其它插件、其它平台的事件。
    #
    # 为什么不改框架配置：AstrBot 的 `provider_settings.streaming_response`
    # 是全局的（所有平台、所有插件一起变），而 `event.set_extra
    # ("enable_streaming", …)` 是框架留给调用方的**逐事件**开关
    # （`agent_sub_stages/internal.py:171`），正好用来做插件级开关。

    def _stream_on(self) -> bool:
        """插件级流式开关。"""
        try:
            return bool(self._cfg("enable_streaming", False))
        except Exception:
            return False

    def _stream_prepare(self, event: AstrMessageEvent) -> bool:
        """放行本轮流式 + 接管流式发送；返回是否就位。

        **必须在 LLM 请求之前调用**（挂 `on_any_message`）：`enable_streaming`
        只在 AgentRequestSubStage 开头被读一次，读完再置不会生效。
        """
        if not self._cfg("enabled", True) or not self._stream_on():
            return False
        if compat.should_skip_side_effects(event):
            return False
        try:
            event.set_extra(X_STREAM_REQ, True)
            event.set_extra("enable_streaming", True)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 置流式开关失败: {e!r}")
            return False
        # 只接管**没有原生流式**的平台（aiocqhttp 等 `support_streaming_message
        # = False`）。有原生流式的平台（webchat / 飞书 / Telegram …）自己会把
        # 流式渲染成"一条不断变长的消息"，而它们的 `send_streaming` 带着协议
        # 副作用（webchat 要靠末帧 `complete` 收尾）—— 硬接管会让那条消息
        # 永远停在"生成中"。这类平台保持框架原样，只保留"禁用子代理分段"。
        try:
            native = bool(getattr(event.platform_meta,
                                  "support_streaming_message", True))
        except Exception:
            native = True
        if native:
            logger.debug(f"[chatcore_neo] 该平台有原生流式，交给框架发送: "
                         f"{event.unified_msg_origin!r}")
            return False
        return self._stream_install(event)

    def _stream_install(self, event: AstrMessageEvent) -> bool:
        """把本事件的 `send_streaming` 换成插件实现（幂等）。"""
        try:
            if event.get_extra(X_STREAM_READY, False):
                return True
            if not hasattr(event, "send_streaming"):
                self._stream_stats["degraded"] += 1
                logger.warning("[chatcore_neo] 事件不支持 send_streaming，"
                               "流式退回框架默认发送")
                return False

            async def _send(generator, use_fallback: bool = False):
                return await self._stream_deliver(event, generator,
                                                  use_fallback)

            event.send_streaming = _send
            event.set_extra(X_STREAM_READY, True)
            logger.debug(f"[chatcore_neo] 已接管流式发送: "
                         f"umo={event.unified_msg_origin!r}")
            return True
        except Exception as e:
            self._stream_stats["degraded"] += 1
            logger.warning(f"[chatcore_neo] 接管流式发送失败"
                           f"（退回框架默认）: {e!r}")
            return False

    def _stream_env(self, event: AstrMessageEvent) -> dict:
        """一次流式发送所需的环境快照（会话参数 / 说话人 / 限速）。"""
        umo = ""
        try:
            umo = event.unified_msg_origin
        except Exception:
            pass
        if umo:
            try:
                self.set_inst(umo)
            except Exception:
                pass
        try:
            is_private = bool(event.is_private_chat())
        except Exception:
            is_private = True
        mode = MODE_NARRATIVE if is_private else MODE_PLAIN
        try:
            mode = self._resolve_session_params(umo, is_private)[0]
        except Exception:
            pass
        try:
            sp_map = self._speaker_doc_map(umo, is_private)
        except Exception:
            sp_map = {}
        names = tuple(sp_map.keys())
        # 合成事件（主动消息/戳一戳回应）没有真实的本轮说话人：传空值给
        # `fix_literal_mentions` 是安全的（匹配不上就退化成纯文本）。
        if compat.is_simulated(event):
            uid, uname = "", ""
        else:
            try:
                uid = str(event.get_extra(X_UID, "") or event.get_sender_id() or "")
            except Exception:
                uid = ""
            try:
                uname = str(event.get_sender_name() or "")
            except Exception:
                uname = ""
        try:
            is_cmd = bool(self._is_command_result(event))
        except Exception:
            is_cmd = False
        return {"umo": umo, "is_private": is_private, "mode": mode,
                "names": names, "speaker_docs": sp_map,
                "tts_speaker_doc": None, "uid": uid, "uname": uname,
                "is_cmd": is_cmd,
                "split": self._stream_split_ok(event),
                "interval": max(0.0, float(
                    self._cfg("stream_send_interval", 0.8) or 0.0)),
                "markers": bool(self._cfg("enable_markers", True)),
                "last_send": 0.0, "lock": asyncio.Lock(),
                # 本轮实际发出的清洗后正文（见 X_STREAM_SENT_TEXT）
                "sent_texts": []}

    def _stream_split_ok(self, event: AstrMessageEvent) -> bool:
        """流式这条链上要不要分段。

        与非流式输出层保持同一套判据：命令输出默认**不切**
        （`segment_command_output=False`）—— 命令返回的是结构化文本，
        多行结果被切开就散了。流式下只是退化成"整段收尾发一条"。
        """
        if not bool(self._cfg("enable_segmentation", True)):
            return False
        try:
            if self._is_command_result(event) and \
                    not bool(self._cfg("segment_command_output", False)):
                return False
        except Exception:
            pass
        return True

    async def _stream_deliver(self, event: AstrMessageEvent, generator,
                              use_fallback: bool = False):
        """接管流式发送：边收边正则处理 → 分段 → 实时发出。

        **为什么必须接管**：框架的 `send_streaming()` 在 aiocqhttp 上只有
        两条路 ——（a）`unsupported_streaming_strategy=realtime_segmenting`
        （默认）用 `[^。？！~…]+[。？！~…]+` 硬切、每条固定间隔 1.5 秒，
        而且**完全不经过本插件的输出层**（`[[at:]]`/`[[reply:]]` 标记、
        `§n` 残渣、句尾标点清理、剧情向括号规则统统失效）；
        （b）`turn_off` 时整段攒完再发（等于没有流式）。
        这里两条都换掉：切分交给 `core/stream.py`，正则处理与消息链构造
        复用 `_stream_emit()`，与非流式 `on_decorating_result` 同源。

        `use_fallback` 是框架给的"平台不支持流式"提示（aiocqhttp 恒为真），
        在这里**没有意义**：发送由插件自己做，与平台能力无关，故不使用。
        """
        from astrbot.core.message.message_event_result import MessageChain
        from astrbot.api.message_components import Plain

        ctx = self._stream_env(event)
        _priv_max = (
            self._cfg("private_segment_max_len", None)
            if ctx.get("is_private") else None
        )
        _max_len = int((_priv_max if _priv_max is not None else self._cfg("segment_max_len", 120)) or 120)
        sp_kw = dict(
            max_len=_max_len,
            min_len=int(self._cfg("segment_min_len", 8) or 8),
            mode=ctx["mode"], names=ctx["names"], enabled=ctx["split"])
        sp = StreamSplitter(**sp_kw)
        stats = self._stream_stats
        stats["turns"] += 1
        t0 = time.time()
        acc = {"cut": 0, "sent": 0, "chars": 0, "first": "", "warned": False}
        err = ""
        # 模型原始输出（分片累积，仅用于收尾时落一条完整日志）
        parts: list[str] = []

        # 首段拒答暂扣（2026-11-25）：上游内容过滤时模型会把「抱歉，系统
        # 检测到…敏感内容…」当正文吐出来。这段先扣住不发：
        #   * 本轮**后面**拿到正常内容（框架 fallback 换模型重试成功）
        #     → 扣住的这段永久作废，用户只看到正常回复；
        #   * 整轮一个字都没发出去 → 结束时 fail-open 补发，宁可让用户
        #     看到拒答，也不让他对着空气等（旧契约，别丢）。
        refusal_pending = {"text": ""}

        async def _emit(segs) -> None:
            _multi = len({str(n).strip() for n in (ctx.get("names") or ()) if str(n or "").strip()}) > 1
            for item in segs:
                if isinstance(item, NarrativeBlock) or (
                    not isinstance(item, str) and callable(getattr(item, "render", None))
                ):
                    blk = item
                    raw = blk.render(multi=_multi)
                else:
                    blk = None
                    raw = item if isinstance(item, str) else str(item or "")
                acc["cut"] += 1
                if (acc["sent"] == 0 and not refusal_pending["text"]
                        and is_safety_refusal(raw)):
                    refusal_pending["text"] = raw or ""
                    event.set_extra(X_REFUSED_TURN, True)
                    logger.warning(
                        f"[chatcore_neo] 流式首段是拒答，先扣住不发"
                        f"　umo={ctx.get('umo')!r} "
                        f"首段={(raw or '').strip()[:40]!r}")
                    continue
                if refusal_pending["text"]:
                    refusal_pending["text"] = ""
                if not acc["first"]:
                    acc["first"] = (raw or "").strip()[:40]
                try:
                    ok, n = await self._stream_emit(event, raw, ctx, block=blk)
                except Exception as e:      # 单段失败不拖垮整轮
                    if not acc["warned"]:
                        acc["warned"] = True
                        logger.warning(
                            f"[chatcore_neo] 流式发送失败（本轮首个失败，"
                            f"后续同类不再重复告警）: {e!r}")
                    continue
                if ok:
                    acc["sent"] += 1
                    acc["chars"] += n
                    stats["segments"] += 1
                    stats["chars"] += n

        replay = ToolReplayGuard()
        last_cut = last_sent = 0

        async def _deliver_text(text: str) -> None:
            if not text:
                return
            parts.append(text)
            if ctx["mode"] == MODE_NARRATIVE:
                await _emit(sp.feed_blocks(text))
            else:
                await _emit(sp.feed(text))

        async def _flush(*, tool=False, tool_names=None) -> None:
            nonlocal last_cut, last_sent
            if tool and tool_names and acc["sent"] == last_sent:
                pending_raw = (replay.pending + sp.leftover()).strip()
                if pending_raw and should_suppress_tool_preamble(pending_raw, tool_names):
                    logger.info(
                        f"[chatcore_neo] 流式拦截工具前出戏报幕 "
                        f"umo={ctx.get('umo')!r} tools={list(tool_names)!r} "
                        f"文本={pending_raw[:40]!r}")
                    replay.pending = ""
                    replay.current.clear()
                    sp.clear_pending()
                    return
            await _deliver_text(replay.finish())
            if ctx["mode"] == MODE_NARRATIVE:
                await _emit(sp.flush_blocks())
            else:
                await _emit(sp.flush())
            if tool:
                sp.reset_speaker()
                delivered = acc["sent"] - last_sent
                replay.boundary(delivered > 0 and delivered == acc["cut"] - last_cut)
                last_cut, last_sent = acc["cut"], acc["sent"]

        # 工具边界：`on_using_llm_tool` 触发时本轮 LLM 输出已完整，但框架
        # 不一定发 `type="break"`（受 `show_tool_use_status` 门控，线上是 False）。
        # 这里把分段器与发送函数挂到事件上，让 hook 直接 flush 攒着的段落。
        #
        # **消费仍然用 `async for`**（严格顺序 + 背压）。曾改成「后台 pump +
        # 队列」以便在工具静默期醒来，但线上出现内容少收 —— 2026-11-23 02:23
        # 那几轮：33/49、40/48、47/51（ccn 收到 / 模型实际输出），QQ 里用户
        # 引用的就是被截的那句「重点是」。本地用 1/2/3/5/8 各种切片复现不出
        # 丢包，无法排除是队列化引入的，已回滚为顺序消费 —— 宁可偶尔把一句话
        # 切成两段，也绝不丢字。
        event.set_extra(X_STREAM_BOUNDARY, {"flush": _flush})
        try:
            async for chain in generator:
                kind = str(getattr(chain, "type", "") or "")
                if kind == "reasoning":
                    continue                    # 思考过程不进正文（框架亦不显示）
                if kind == "break":
                    # 工具调用边界的"分段信号"：把已生成的内容先发出去，
                    # 否则工具跑几十秒，前面那段话会一直卡在缓冲区里。
                    await _flush(tool=True)
                    continue
                comps = list(getattr(chain, "chain", None) or [])
                for comp in comps:
                    text = getattr(comp, "text", None)
                    if isinstance(comp, Plain) and isinstance(text, str):
                        await _deliver_text(replay.feed(text))
                    else:
                        # 非文本组件（图片/语音/转发…）：先把攒的文字发掉，
                        # 再原样转发这个组件，保持顺序。
                        await _flush()
                        replay = ToolReplayGuard()
                        try:
                            await event.send(MessageChain([comp]))
                            acc["sent"] += 1
                            acc["cut"] += 1
                        except Exception as e:
                            logger.debug(
                                f"[chatcore_neo] 流式转发非文本组件失败: {e!r}")
            await _flush()
            if replay.skipped:
                logger.info(f"[chatcore_neo] 已跳过工具后重复正文 {replay.skipped} 字")
            # 整轮一个字都没发出去、且开头扣着一段拒答 → fail-open 补发。
            # 宁可让用户看到拒答，也不让他对着空气等（这是旧契约）。
            if acc["sent"] == 0 and refusal_pending["text"]:
                plain = refusal_pending["text"].strip()
                if plain:
                    try:
                        await event.send(MessageChain([Plain(plain)]))
                        acc["sent"] += 1
                        acc["chars"] += len(plain)
                        logger.info(
                            f"[chatcore_neo] 本轮只剩拒答，fail-open 补发"
                            f"　umo={ctx.get('umo')!r} {len(plain)}字")
                    except Exception as e:
                        logger.warning(
                            f"[chatcore_neo] 拒答 fail-open 补发失败: {e!r}")
        except asyncio.CancelledError:
            # 撤回取消/停轮：已经发出去的不可能收回，剩下的不再补发
            logger.info(f"[chatcore_neo] 流式被取消 umo={ctx['umo']!r} "
                        f"已发 {acc['sent']} 段 {acc['chars']} 字")
            raise
        except Exception as e:
            err = repr(e)
            stats["errors"] += 1
            stats["last_error"] = err
            logger.warning(f"[chatcore_neo] 流式发送异常 umo={ctx['umo']!r} "
                           f"已发 {acc['sent']} 段 {acc['chars']} 字 错误={e!r}")
            # 尽力把已经收到的文字发出去 —— 用户的等待不该白费
            try:
                await _flush()
            except Exception as e2:
                logger.warning(f"[chatcore_neo] 流式收尾也失败了: {e2!r}")
        finally:
            # 摘掉边界钩子：下一条消息会重新挂，别让 hook 往已结束的状态里写。
            try:
                event.set_extra(X_STREAM_BOUNDARY, None)
            except Exception:
                pass
            try:
                event.set_extra(X_STREAMED, True)
                event.set_extra(X_STREAM_SENT, int(acc["sent"]))
                event.set_extra(X_STREAM_RECV, len("".join(parts)))
                _sent_texts = [t for t in (ctx.get("sent_texts") or []) if t]
                if ctx.get("mode") == MODE_NARRATIVE and ctx.get("names") and parts:
                    _raw_full = "".join(parts).strip()
                    if _raw_full:
                        event.set_extra(X_STREAM_SENT_TEXT, _raw_full)
                elif _sent_texts:
                    event.set_extra(X_STREAM_SENT_TEXT, "\n".join(_sent_texts))
                event._has_send_oper = True
            except Exception:
                pass
            # 整轮都被上游过滤掉（一个字都没发出去）时，按配置补一句替代文案
            if int(acc["sent"]) == 0 and int(ctx.get("refused", 0)) > 0:
                _fb = str(self._cfg("filter_refusal_fallback", "") or "").strip()
                if _fb:
                    try:
                        await event.send(MessageChain([Plain(_fb)]))
                        acc["sent"] += 1
                    except Exception:
                        pass
            # 收尾：把"只解析出标记、始终没有正文"的残留组件丢掉 ——
            # 单独一个 Reply/At 发出去就是 QQ 里那种空白引用气泡。
            ctx.pop("pending_comps", None)
            ms = (time.time() - t0) * 1000
            stats["last_turn_ms"] = int(ms)
            logger.info(
                f"[chatcore_neo] 流式发送完成 umo={ctx['umo']!r} "
                f"切段={acc['cut']} 发出={acc['sent']} 共 {acc['chars']} 字 "
                f"耗时 {ms:.0f}ms "
                f"模式={'剧情向' if ctx['mode'] == MODE_NARRATIVE else '纯信息'} "
                f"分段={'开' if ctx['split'] else '关'} "
                f"残留={len(sp.leftover())}字"
                + (f" 首段={acc['first']!r}" if acc["first"] else "")
                + (f" 错误={err}" if err else ""))
            # 完整正文单独落一条，方便事后回看整轮到底说了什么
            try:
                full = "".join(parts).strip()
                if full:
                    logger.info(
                        f"[chatcore_neo] 完整回复 umo={ctx['umo']!r} "
                        f"{len(full)}字:\n{full}")
            except Exception:
                pass

    async def _stream_emit(self, event: AstrMessageEvent, raw: str,
                           ctx: dict, *, block: Any = None) -> tuple:
        """正则处理一个待发段并发出；返回 (是否发出, 发出字符数)。

        与非流式 `on_decorating_result` 用的是**同一批**输出层函数：
        `fix_literal_mentions` → `parse_markers` → `strip_markers`
        → `strip_legacy_segment_marks` → `clean_segments`。
        """
        from astrbot.core.message.message_event_result import MessageChain
        from astrbot.api.message_components import At, Plain, Reply

        # `pending_comps`：上一段只解析出标记、没有正文时攒下的组件
        # （典型：模型把 `[[reply:id]]` 单独放在一个分片里）。
        # 必须等下一段正文一起发，否则 QQ 里会出现"只有一个引用、没有内容"的空白气泡。
        if is_silent_nop(raw or ""):
            event.set_extra(X_SILENT_NOP, True)
            ctx["pending_comps"] = []
            logger.info(f"[chatcore_neo] 流式静默跳过 [[NOP]] umo={ctx.get('umo')!r}")
            return False, 0
        comps: list = list(ctx.get("pending_comps") or [])
        ctx["pending_comps"] = []
        narrative = ctx.get("mode") == MODE_NARRATIVE
        text = strip_legacy_segment_marks(raw or "")
        if ctx.get("markers"):
            try:
                text, extra = fix_literal_mentions(
                    text, uid=ctx.get("uid", ""), user_name=ctx.get("uname", ""))
            except Exception:
                extra = []
            try:
                marks = parse_markers(text)
            except Exception:
                marks = {}
            for mid in marks.get("reply", []):
                try:
                    comps.append(Reply(id=mid))
                except Exception:
                    pass
            if not ctx.get("is_private"):
                for qq in dict.fromkeys(str(x) for x in list(marks.get("at", [])) + list(extra or []) if x):
                    try:
                        comps.append(At(qq=qq))
                    except Exception:
                        pass
            text = strip_marker_tokens(text) if narrative else strip_markers(text)
        _raw_text = text
        text = strip_refusal_inline(text)
        # 注意：`refused` 只用于**记账**，不能据此把整段丢掉 —— 一段里
        # 可能同时有"拒答句 + 正常正文"，丢掉整段会把能说的也弄没了。
        refused = text != _raw_text
        if ctx.get("is_cmd"):
            cleaned = [text.strip()]
        elif narrative:
            cleaned = [strip_trailing_period(text)]
        else:
            cleaned = clean_segments([text])
        text = cleaned[0] if cleaned else ""
        if text and is_refusal(text):
            # 整段就是拒答：没有干净内容可发
            refused = True
            text = ""
        if refused:
            self._stream_stats["refusals"] = int(self._stream_stats.get("refusals", 0)) + 1
            ctx["refused"] = int(ctx.get("refused", 0)) + 1
            logger.warning(
                f"[chatcore_neo] 上游软拒绝（已剔除拒答句，保留正文）"
                f" umo={ctx.get('umo')!r} {_raw_text[:60]!r}")
        if not text:
            if comps:
                ctx["pending_comps"] = comps
            return False, 0

        iv = float(ctx.get("interval") or 0.0)
        if iv > 0 and ctx.get("last_send"):
            gap = iv - (time.time() - float(ctx["last_send"]))
            if gap > 0:
                await asyncio.sleep(gap)        # 平台限速：别把分段打成机关枪
        if ctx.get("names") and self._cast_stopped(event):
            return False, 0
        if text:
            comps.append(Plain(text))
        await event.send(MessageChain(comps))
        ctx["last_send"] = time.time()
        if text:
            try:
                ctx.setdefault("sent_texts", []).append(text)
            except Exception:
                pass
        if text:
            await self._stream_tts(event, text, ctx, block=block)
        return True, len(text)

    async def _stream_tts(self, event: AstrMessageEvent, text: str,
                          ctx: dict, *, block: Any = None) -> None:
        """流式模式下的语音：每段文字发出后补一条音频（失败静默降级）。

        剧情向块级：动作块跳过；多人有明确 `speaker` 或单人时用纯 `tts_text` 配音；
        多人无归属语言块跳过配音（绝不借用前一人音色）。
        """
        try:
            umo = str(ctx.get("umo") or event.unified_msg_origin)
            is_private = bool(ctx.get("is_private", True))
            tts = self._tts_for(umo)
            if not getattr(tts, "enabled", False):
                return
            if getattr(tts, "only_private", False) and not is_private:
                return
            sp_map = ctx.get("speaker_docs") or {}
            mode = ctx.get("mode", MODE_NARRATIVE if is_private else MODE_PLAIN)
            if mode == MODE_NARRATIVE and block is not None:
                if block.kind != "speech" or not block.tts_text.strip():
                    return
                if sp_map:
                    if not block.speaker or block.speaker not in sp_map:
                        return
                    speaker_doc = sp_map[block.speaker]
                else:
                    speaker_doc = None
                tts_body = block.tts_text.strip()
            else:
                tts_body = text
                speaker_doc = None
                if sp_map:
                    spk_name, tts_body = strip_leading_speaker(text, sp_map.keys())
                    if spk_name and spk_name in sp_map:
                        ctx["tts_speaker_doc"] = sp_map[spk_name]
                    speaker_doc = ctx.get("tts_speaker_doc") or self._persona_for(umo)
                if mode == MODE_NARRATIVE and self._is_scene_desc(tts_body):
                    logger.debug(f"[chatcore_neo] 流式 TTS 跳过描写段　umo={umo!r}")
                    return
            ok, voice, reason = self._tts_gate(
                umo, is_private=is_private, doc=speaker_doc)
            if not ok:
                logger.debug(f"[chatcore_neo] 流式 TTS 跳过：{reason}　umo={umo!r}")
                return
            await self._send_voice(event, tts, voice, tts_body, umo)
        except Exception as e:
            logger.debug(f"[chatcore_neo] 流式 TTS 失败（降级为纯文字）: {e!r}")

    def _cast_delivery(self, event: AstrMessageEvent) -> bool:
        """只接管 CCN 本轮实际注入同台的 QQ 剧情回复，尊重分段开关。"""
        return bool(
            event.get_extra(X_INJECTED, False)
            and event.get_extra(X_COSTARS)
            and self._cfg("enable_segmentation", True)
            and getattr(event, "get_platform_name", lambda: "")() == "aiocqhttp"
            and self._costar_mode_ok(event.unified_msg_origin, event.is_private_chat())
        )

    def _cast_stopped(self, event: AstrMessageEvent) -> bool:
        mid = "" if compat.is_simulated(event) else self._extract_event_mid(event)
        extras = getattr(event, "get_extra", None)
        return (bool(extras and extras("agent_stop_requested", False))
                or self._is_recall_stopped(event, event.unified_msg_origin, mid))

    async def _send_cast_text(self, event: AstrMessageEvent, res: Any) -> None:
        """按已确定的块气泡边界发送。后续框架可能再次切段或把几个 Plain 合并。"""
        from astrbot.api.message_components import At, Plain, Reply
        from astrbot.core.message.message_event_result import ResultContentType

        if (getattr(res, "result_content_type", None) != ResultContentType.LLM_RESULT
                or getattr(res, "use_t2i_", False)
                or not self._cast_delivery(event)):
            return
        if not all(isinstance(c, (At, Reply, Plain)) for c in res.chain):
            return
        interval = max(0.0, float(self._cfg("stream_send_interval", 0.8) or 0.0))
        sent = False
        while res.chain:
            end = next((i + 1 for i, c in enumerate(res.chain) if isinstance(c, Plain)), 0)
            if not end:
                break
            if sent and interval:
                await asyncio.sleep(interval)
            if self._cast_stopped(event):
                res.chain = []
                return
            await event.send(res.derive(res.chain[:end]))
            res.chain = res.chain[end:]
            sent = True

    async def _stream_rescue(self, event: AstrMessageEvent) -> None:
        """流式一个字都没发出去时的兜底：把最终正文补发一次。

        触发条件是"接管过流式发送、但一个段都没发出去"（`X_STREAM_SENT == 0`）。
        最常见的原因是提供方没真流式 —— 框架在流式模式下**不转发**
        `llm_result` 链，只有 `streaming_delta` 会被交付；于是正文会随着
        STREAMING_FINISH 一起被丢掉，用户那边就是"机器人没说话"。
        宁可补一条整段消息，也不能让回复凭空消失。
        """
        try:
            res = event.get_result()
            chain = list(getattr(res, "chain", None) or [])
        except Exception:
            return
        from astrbot.api.message_components import Plain
        text = "".join(getattr(c, "text", "") or "" for c in chain
                       if isinstance(c, Plain)).strip()
        if not text:
            return
        if _is_interruption_text(text):
            logger.info(f"[chatcore_neo] 流式兜底跳过中断文案 {text!r} "
                        f"umo={event.unified_msg_origin!r}")
            return
        cleaned = strip_refusal_inline(text).strip()
        if not cleaned or is_refusal(cleaned):
            logger.info(f"[chatcore_neo] 流式兜底跳过上游拒答文案 {text[:60]!r} "
                        f"umo={event.unified_msg_origin!r}")
            return
        text = cleaned
        if self._cast_delivery(event) and all(isinstance(c, Plain) for c in chain):
            ctx = self._stream_env(event)
            _multi = len({str(n).strip() for n in (ctx.get("names") or ()) if str(n or "").strip()}) > 1
            for _blk in parse_narrative_blocks(text, names=ctx["names"]):
                if self._cast_stopped(event):
                    return
                await self._stream_emit(event, _blk.render(multi=_multi), ctx, block=_blk)
            return
        comps = [c for c in chain if not isinstance(c, Plain)]
        try:
            is_cmd_rescue = bool(self._is_command_result(event))
        except Exception:
            is_cmd_rescue = False
        if not is_cmd_rescue:
            text = strip_trailing_period(text)
        comps.append(Plain(text))
        try:
            from astrbot.core.message.message_event_result import MessageChain
            await event.send(MessageChain(comps))
            logger.warning(
                f"[chatcore_neo] 流式未见任何增量，已补发整段回复 "
                f"umo={event.unified_msg_origin!r} {len(text)}字")
        except Exception as e:
            logger.warning(f"[chatcore_neo] 流式兜底补发失败: {e!r}")

    # ------------------------------------------------------------------ 输出层
    @filter.on_decorating_result(priority=50)
    async def on_decorating_result(self, event: AstrMessageEvent):
        """对最终要发出去的文本做标记解析、分段，并按需附语音。"""
        try:
            self.set_inst(str(event.unified_msg_origin or ""))
        except Exception:
            pass
        if not self._cfg("enabled", True):
            return
        # 撤回取消/停轮：框架会把中断文案当最终回复塞进链子。它不是正文，
        # 清空链子即可让 respond 阶段走 "effective message chain is empty;
        # skipping the respond stage" 分支（respond/stage.py:346），一个字都不发。
        try:
            res0 = event.get_result()
            chain0 = list(getattr(res0, "chain", None) or []) \
                if res0 is not None else []
            if chain0 and all(isinstance(getattr(c, "text", None), str)
                              for c in chain0):
                text0 = "".join(c.text for c in chain0).strip()
                if _is_interruption_text(text0):
                    res0.chain = []
                    logger.info(
                        f"[chatcore_neo] 已吞掉框架中断文案 {text0!r} "
                        f"umo={event.unified_msg_origin!r}")
                    return
                if is_silent_nop(text0):
                    event.set_extra(X_SILENT_NOP, True)
                    res0.chain = []
                    logger.info(
                        f"[chatcore_neo] 输出层静默跳过 [[NOP]] "
                        f"umo={event.unified_msg_origin!r}")
                    return
        except Exception as e:
            logger.debug(f"[chatcore_neo] 中断文案判定失败: {e!r}")
        # 流式接管过的轮次：文本已经**逐段实时发出**了（见 `_stream_deliver`），
        # 这里再处理一次是纯浪费 —— 框架对 STREAMING_FINISH 的结果也不会
        # 再发给用户（respond 阶段直接 return），改了链子没人看，
        # 却会白跑一次分段子代理、白合成一次 TTS。
        if event.get_extra(X_STREAMED, False):
            logger.debug("[chatcore_neo] 本轮已由流式层实时发送，输出层跳过")
            if int(event.get_extra(X_STREAM_SENT, 0) or 0) == 0:
                # 兜底：上游一个增量都没吐（提供方没真流式 / 首段之前就断了）。
                # 此时流式层一个字都没发出去，而框架也不会再发这条结果 ——
                # 不补的话用户就永远等不到回复。
                await self._stream_rescue(event)
            return
        try:
            res = event.get_result()
            if res is None or not getattr(res, "chain", None):
                return
            from astrbot.api.message_components import At, Plain, Reply
        except Exception as e:
            logger.debug(f"[chatcore_neo] 输出层读取失败: {e!r}")
            return

        # 本轮说话人（兜底转换手写 @ 时要用）
        #
        # **合成事件（主动消息）没有本轮说话人**：`get_sender_id()` /
        # `get_sender_name()` 取到的是事件模板里抄来的那个人（该会话历史上
        # 第一个说话的人）。若拿它去匹配手写的 `[@昵称]`，模型只要写下那个
        # 名字就会被转成真 @ —— 于是每条主动消息都点名同一个人。
        # 传空 uid/名字给 `fix_literal_mentions` 是安全的：它匹配不上时会把
        # `[@某人]` 退化成纯文本，既不产生 @，也不留坏括号。
        synthetic = compat.is_simulated(event)
        try:
            if synthetic:
                _uid, _sname = "", ""
            else:
                _uid = str(event.get_extra(X_UID, "")
                           or event.get_sender_id() or "")
                _sname = str(event.get_sender_name() or "")
        except Exception:
            _uid, _sname = "", ""
        _extra_at: list = []

        # ---- 0) 旧 `§n` 分段标记清理 ----
        # 新环境没有标记协议（分段子代理返回 JSON 段数组），提示词也已不再教它；
        # 但旧对话历史/模型惯性仍可能写出来，而链路上没人删 —— 实测它原样发给了
        # 用户。这里统一在**所有分支之前**清一遍：无论标记/分段开关怎么配，
        # 都不会漏。转成换行（= 分段边界）而不是删除，免得两句被粘成一句。
        try:
            if any(isinstance(c, Plain) and "§" in (getattr(c, "text", "") or "")
                   for c in res.chain):
                res.chain = [
                    Plain(strip_legacy_segment_marks(c.text))
                    if isinstance(c, Plain) else c
                    for c in res.chain]
                logger.info("[chatcore_neo] 已清除模型输出里的旧 §n 分段标记")
        except Exception as e:
            logger.debug(f"[chatcore_neo] §n 清理失败: {e!r}")

        # 命令输出**不做**标记/分段：命令返回的是结构化文本
        # （帮助列表、多行结果），里面的换行是有意义的；按"聊天回复"的规则
        # 去切会把它拆成多条消息、换行也丢了 —— 实测 `/-luck` 的
        # "你今天的运气是: 105\n你今天的运气也太好了吧！" 被切成两条。
        cmd_output = self._is_command_result(event)
        if cmd_output and not bool(self._cfg("segment_command_output", False)):
            pass                                    # 原样保留
        # ---- 1) 标记与分段（各自独立开关）----
        elif self._cfg("enable_segmentation", True) or \
                self._cfg("enable_markers", True):
            try:
                _priv = event.is_private_chat()
                _mode = self._resolve_session_params(
                    event.unified_msg_origin, _priv)[0]
                _names = self._speaker_names(
                    event.unified_msg_origin, _priv)
                _use_markers = bool(self._cfg("enable_markers", True))
                _use_seg = bool(self._cfg("enable_segmentation", True))
                new_chain = []
                block_meta = []
                if _mode == MODE_NARRATIVE and _use_seg:
                    # 剧情向直接走块级解析：逐气泡保留各自的 [[reply:]] / [[at:]]，绝不堆到第一条。
                    _priv_seg = (
                        self._cfg("private_segment_max_len", None)
                        if _priv else None
                    )
                    _seg_max = int((_priv_seg if _priv_seg is not None else self._cfg("segment_max_len", 120)) or 120)
                    _seg_min = int(self._cfg("segment_min_len", 8) or 8)
                    _multi = len({str(n).strip() for n in (_names or ()) if str(n or "").strip()}) > 1
                    _is_priv_at = bool(_priv)
                    for comp in res.chain:
                        if not isinstance(comp, Plain):
                            new_chain.append(comp)
                            continue
                        raw_txt = strip_refusal_inline(comp.text or "")
                        _blks = parse_narrative_blocks(
                            raw_txt, names=_names if _multi else (),
                            max_len=_seg_max, min_len=_seg_min,
                        )
                        _pending_lead = []
                        for _blk in _blks:
                            _lead_comps = []
                            _btxt = _blk.render(multi=_multi)
                            if _use_markers:
                                try:
                                    _btxt, _extra = fix_literal_mentions(
                                        _btxt, uid=_uid, user_name=_sname)
                                except Exception:
                                    _extra = []
                                _marks = parse_markers(_btxt)
                                for _mid in _marks.get("reply", []):
                                    try:
                                        _lead_comps.append(Reply(id=_mid))
                                    except Exception:
                                        pass
                                if not _is_priv_at:
                                    for _qq in dict.fromkeys(
                                        str(x) for x in list(_marks.get("at", [])) + list(_extra or []) if x
                                    ):
                                        try:
                                            _lead_comps.append(At(qq=_qq))
                                        except Exception:
                                            pass
                                _btxt = strip_marker_tokens(_btxt)
                            _btxt = strip_trailing_period(strip_refusal_inline(_btxt))
                            if not _btxt:
                                _pending_lead.extend(_lead_comps)
                                continue
                            if is_refusal(_btxt):
                                self._stream_stats["refusals"] = (
                                    int(self._stream_stats.get("refusals", 0)) + 1
                                )
                                logger.warning(
                                    f"[chatcore_neo] 丢弃 1 段上游软拒绝文本"
                                    f" umo={event.unified_msg_origin!r}")
                                continue
                            if _pending_lead:
                                new_chain.extend(_pending_lead)
                                _pending_lead = []
                            new_chain.extend(_lead_comps)
                            new_chain.append(Plain(_btxt))
                            block_meta.append(_blk)
                    if block_meta:
                        res._ccn_block_meta = block_meta
                else:
                    for comp in res.chain:
                        if not isinstance(comp, Plain):
                            new_chain.append(comp)
                            continue
                        text = strip_refusal_inline(comp.text or "")
                        if _use_markers:
                            try:
                                text, _extra = fix_literal_mentions(
                                    text, uid=_uid,
                                    user_name=_sname)
                                for _q in _extra:
                                    if _q and _q not in _extra_at:
                                        _extra_at.append(_q)
                            except Exception:
                                pass
                            marks = parse_markers(text)
                            for qq in marks.get("reply", []):
                                try:
                                    new_chain.append(Reply(id=qq))
                                except Exception:
                                    pass
                            _is_priv_at = False
                            try:
                                _is_priv_at = bool(event.is_private_chat())
                            except Exception:
                                _is_priv_at = False
                            if not _is_priv_at:
                                for qq in dict.fromkeys(str(x) for x in list(marks.get("at", [])) + _extra_at if x):
                                    try:
                                        new_chain.append(At(qq=qq))
                                    except Exception:
                                        pass
                            text = strip_marker_tokens(text) if _mode == MODE_NARRATIVE else strip_markers(text)
                        if _use_seg:
                            segs = []
                            _streamed = bool(event.get_extra(X_STREAM_REQ, False))
                            if self.segmenter.enabled_for(is_private=_priv) \
                                    and not _streamed:
                                try:
                                    segs = await self.segmenter.segment(
                                        text, is_private=_priv,
                                        umo=event.unified_msg_origin,
                                        msg_mode=_mode)
                                except Exception as e:
                                    logger.debug(
                                        f"[chatcore_neo] 分段子代理失败: {e!r}")
                            elif _streamed:
                                logger.debug(
                                    "[chatcore_neo] 流式轮次：跳过分段子代理，"
                                    "改用本地正则规则")
                            if not segs:
                                if _mode == MODE_NARRATIVE:
                                    segs = split_narrative(text, names=_names)
                                else:
                                    _priv_seg = (
                                        self._cfg("private_segment_max_len", None)
                                        if _priv else None
                                    )
                                    _seg_max = int((_priv_seg if _priv_seg is not None else self._cfg("segment_max_len", 120)) or 120)
                                    segs = split_raw(
                                        text,
                                        max_len=_seg_max,
                                        min_len=int(self._cfg(
                                            "segment_min_len", 8) or 8))
                            if _names:
                                segs = normalize_speaker_segments(segs, _names)
                            segs = clean_segments(segs)
                            if len(segs) < 2:
                                segs = [text] if text else []
                        else:
                            segs = [strip_trailing_period(text)] if text else []
                        _kept = [s for s in segs if not is_refusal(s)]
                        if len(_kept) != len(segs):
                            _dropped = len(segs) - len(_kept)
                            self._stream_stats["refusals"] = \
                                int(self._stream_stats.get("refusals", 0)) + _dropped
                            logger.warning(
                                f"[chatcore_neo] 丢弃 {_dropped} 段上游软拒绝文本"
                                f" umo={event.unified_msg_origin!r}")
                            segs = _kept
                        if not segs:
                            _fb = str(self._cfg("filter_refusal_fallback", "") or "").strip()
                            if _fb:
                                segs = [_fb]
                        for s in segs:
                            new_chain.append(Plain(s))
                if not any(isinstance(c, Plain) and (getattr(c, "text", "") or "").strip()
                           for c in new_chain):
                    new_chain = [c for c in new_chain if not isinstance(c, Reply)]
                res.chain = new_chain
            except Exception as e:
                logger.debug(f"[chatcore_neo] 标记/分段处理失败: {e!r}")

        # ---- 2) TTS ----
        # **命令输出永不合成语音**：指令返回的是结构化文本（帮助列表、数值
        # 结果、路径、人格名…），念出来既没有意义，又会把一次命令变成
        # 「一条文字 + 一条语音」两条消息。这与上面「命令输出不参与分段」
        # 同源 —— 命令结果不是聊天回复，不该走回复的输出管线。
        #
        # 2026-11-30 改：不再「整条合成一条挂在链尾」。
        #   * 剧情向：按段发送，台词段紧跟自己的语音（同步 await，保证
        #     下一段描写发出前，上一段语音已经发出去）；
        #   * 纯信息：文字发完后整条合成一条；
        #   * 发不出语音（开关关 / 仅私聊 / 人格没音色）时 `_emit_with_tts`
        #     返回 False，把发送交回框架，行为和以前一致。
        if not cmd_output:
            try:
                if not await self._emit_with_tts(event, res):
                    await self._send_cast_text(event, res)
            except Exception as e:
                logger.warning(f"[chatcore_neo] 分段发送异常，未发部分交回框架: {e!r}")

    # ------------------------------------------------------------------ 指令入口
    @filter.command("character")
    async def character_command(self, event: AstrMessageEvent):
        """/character [list|add <角色>|del <角色>|match <文本>|<角色> [外号...]]

        角色名/外号库的编辑入口（数据在 plugin_data/chatcore_neo/characters.json）。
        外号可一次性给多个（空格 / 逗号 / 顿号分隔），**整条覆盖**该角色的外号。
        """
        tokens = event.message_str.strip().split()
        if tokens and tokens[0].lstrip("/") == "character":
            tokens = tokens[1:]
        head = tokens[0] if tokens else ""

        if not head or head in ("list", "ls"):
            entries = self.char_matcher.entries()
            body = [f"🎭 角色库（{len(entries)} 个）："]
            shown = 0
            for h in entries:
                if not h.aliases and not h.brief:
                    continue
                al = ("　外号：" + "、".join(h.aliases)) if h.aliases else ""
                body.append(f"  · {h.name}{al}")
                shown += 1
                if shown >= 40:
                    break
            if shown == 0:
                body.append("  （还没人填外号）")
            body.append("\n设置外号：/character <角色名> 外号1 外号2")
            yield event.plain_result("\n".join(body))
            return

        if head in ("add", "new"):
            if len(tokens) < 2:
                yield event.plain_result("用法：/character add <角色名>")
                return
            name = " ".join(tokens[1:]).strip()
            ok = self.characters.add_character(name)
            self.reload_characters()
            yield event.plain_result(
                f"已新增角色「{name}」" if ok else f"角色「{name}」已存在")
            return

        if head in ("del", "rm", "remove"):
            if len(tokens) < 2:
                yield event.plain_result("用法：/character del <角色名>")
                return
            name = " ".join(tokens[1:]).strip()
            ok = self.characters.delete_character(name)
            self.reload_characters()
            yield event.plain_result(
                f"已删除角色「{name}」及其外号" if ok else f"角色库中没有「{name}」")
            return

        if head == "match":
            text = " ".join(tokens[1:]).strip()
            doc = self._persona_for(event.unified_msg_origin)
            block = self._character_block(text, doc)
            yield event.plain_result(
                f"输入：{text}\n\n{block}" if block else f"输入：{text}\n\n（没有命中任何角色）")
            return

        # `<角色名>` = 查看；`<角色名> <外号...>` = 覆盖设置
        name = tokens[0]
        if len(tokens) == 1:
            hit = self.char_matcher.hit(name, self._persona_for(event.unified_msg_origin))
            if not hit.aliases and not hit.brief and not hit.en:
                yield event.plain_result(
                    f"角色库中没有「{name}」。\n新增：/character add {name}\n"
                    f"设置外号：/character {name} 外号1 外号2")
                return
            lines = [f"🎭 {hit.name}" + (f"（{hit.en}）" if hit.en else "")]
            if hit.brief:
                lines.append(f"简介：{hit.brief}")
            lines.append("外号：" + ("、".join(hit.aliases) if hit.aliases else "（无）"))
            if hit.relation:
                lines.append(f"与当前人格的关系：{hit.relation}")
            yield event.plain_result("\n".join(lines))
            return

        raw = ",".join(tokens[1:])
        if name not in self.characters.load():
            self.characters.add_character(name)      # 允许顺手建新角色
        ok = self.characters.set_aliases(name, raw)
        self.reload_characters()
        if not ok:
            yield event.plain_result(f"设置失败：角色库中没有「{name}」")
            return
        aliases = self.characters.load().get(name) or []
        yield event.plain_result(
            f"「{name}」的外号已设为：" + ("、".join(aliases) if aliases else "（空）"))
        return

    @filter.command("role")
    async def role_command(self, event: AstrMessageEvent):
        """/role [info|list|<name> [--all]|use <name> [--all]|pin <name>|unpin|reload]"""
        yield event.plain_result(
            await commands_mod.handle_role_command(self, event))

    @filter.command("cast")
    async def cast_command(self, event: AstrMessageEvent):
        """/cast [list|add <name...>|rm <name...>|set <name...>|clear|help]"""
        yield event.plain_result(
            commands_mod.handle_cast_command(self, event))

    @filter.command("mem")
    async def mem_command(self, event: AstrMessageEvent):
        """/mem [stats|forget|graph|group|impression|help]"""
        yield event.plain_result(
            await commands_mod.handle_mem_command(self, event))

    @filter.command("ccn")
    async def ccn_command(self, event: AstrMessageEvent):
        """/ccn [help|status|state|stats|doctor|preview|world|mode|nsfw|banter|debug]"""
        res = commands_mod.handle_ccn_command(self, event)
        if res:
            yield event.plain_result(res)
        else:
            event.stop_event()

    def _not_found(self, name: str, umo: str = "") -> str:
        """「找不到人格」的提示；候选只列**本实例可用**的。

        `personas.suggest()` 是全池模糊匹配，不过滤实例授权的话，BotB 里打错字
        会提示出一堆只有 BotA 授权的人格名 —— 用户点了又被 not_granted 拒。
        """
        cands = [p for p in self.personas.suggest(name)
                 if self._persona_ok(umo, self.personas.get(p))]
        msg = f"找不到人格「{name}」"
        if cands:
            msg += "\n你是不是想找：" + "、".join(cands)
        elif umo:
            msg += "\n（本实例没有相近的可用人格，完整名单见 /role list）"
        return msg

    @filter.command("nsfw")
    async def nsfw_command(self, event: AstrMessageEvent):
        """/nsfw [on|开|off|关|status] —— 仅特权用户可用，开关当前会话动态 NSFW 完整规则。"""
        umo = event.unified_msg_origin
        is_private = event.is_private_chat()
        uid = "" if is_private else self._sender_id(event)
        tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
        if tier != "intimate":
            yield event.plain_result("该指令仅特权用户（等级 1）可用。")
            return
        tokens = (event.message_str or "").strip().split()
        if tokens and tokens[0].lstrip("/") == "nsfw":
            tokens = tokens[1:]
        yield event.plain_result(
            commands_mod.handle_nsfw_command(self, umo, is_private, tokens))

    @filter.command("yandere")
    async def yandere_command(self, event: AstrMessageEvent):
        """/yandere [on|开|off|关] —— 仅特权用户可用、按 (会话, 人格) 独立生效的专属开关。"""
        from .core.persona.render import (persona_supports_yandere,
                                          persona_yandere_label)
        from .core.session_params import (get_session_yandere,
                                          set_session_yandere,
                                          yandere_session_states)

        umo = event.unified_msg_origin
        is_private = event.is_private_chat()
        uid = self._sender_id(event) if not is_private else ""
        tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
        if tier != "intimate":
            yield event.plain_result("该指令仅特权用户（等级 1）可用。")
            return

        doc = self._persona_for(umo)
        if doc is None:
            yield event.plain_result("当前会话尚未匹配到有效人格，无法设置该开关。")
            return

        store = getattr(self, "_session_yandere", None)
        if not persona_supports_yandere(doc):
            sup = self._yandere_supported_names(umo)
            sup_hint = f"（当前支持：{'、'.join(sup)}）" if sup else ""
            saved = yandere_session_states(store, umo)
            saved_names = []
            for pid, on in saved.items():
                if not on:
                    continue
                sd = self.personas.get(pid)
                saved_names.append(sd.display_name if sd else pid)
            saved_hint = (
                f"\n（本会话另已保留开启记录：{'、'.join(saved_names)}）"
                if saved_names else ""
            )
            yield event.plain_result(
                f"当前人格「{doc.display_name}」未量身定制暗版/二创属性，已拒绝切换{sup_hint}。"
                f"{saved_hint}"
            )
            return

        tokens = (event.message_str or "").strip().split()
        if tokens and tokens[0].lstrip("/") == "yandere":
            tokens = tokens[1:]
        act = (tokens[0].strip().lower() if tokens else "")

        label = persona_yandere_label(doc) or "专属模式"
        eff_mode, _ = self._resolve_session_rules(umo, is_private)
        cur_on = get_session_yandere(store, umo, doc.id)

        if not act or act in ("status", "状态"):
            st_txt = "已开启" if cur_on else "未开启"
            yield event.plain_result(
                f"当前人格「{doc.display_name} · {label}」（本会话）：{st_txt}"
                "（按人格独立保存；仅对特权用户生效）。\n"
                "用法：/yandere on | /yandere off")
            return

        if act in ("on", "开", "1", "true", "enable"):
            target = True
        elif act in ("off", "关", "0", "false", "disable"):
            target = False
        else:
            yield event.plain_result("用法：/yandere [on|开|off|关]")
            return

        set_session_yandere(store, umo, doc.id, target)
        self._queue_yandere_switch_notice(umo, doc, target)

        if target:
            tip = (
                f"已为当前会话的「{doc.display_name}」开启【{label}】模式"
                "（切换其他角色后再切回仍会保留；仅对特权用户生效）。"
            )
            if not is_private and eff_mode == MODE_PLAIN:
                tip += "\n提示：当前群聊为纯信息无括号模式；如需动作神态描写，可在 WebUI 切为剧情向。"
            yield event.plain_result(tip)
        else:
            yield event.plain_result(
                f"已为当前会话的「{doc.display_name}」关闭【{label}】模式（已保存）。")

    @filter.command("tier1")
    async def tier1_command(self, event: AstrMessageEvent):
        """/tier1 [<世界观代号>] [性别|服饰|面具|备注|reset] [值] —— 仅特权用户可用，按记忆组共享。"""
        from .core.protagonist import (
            WORLD_SPECS,
            doc_world_code,
            format_t1_overview,
            format_world_t1_status,
            parse_tier1_command,
            reset_t1_profile,
            resolve_effective_t1_profile,
            set_t1_profile,
        )

        umo = event.unified_msg_origin
        is_private = event.is_private_chat()
        uid = self._sender_id(event) if not is_private else ""
        tier = self.privilege.tier(uid, scope=umo) if uid else "intimate"
        if tier != "intimate":
            yield event.plain_result("该指令仅特权用户（等级 1）可用。")
            return

        store = getattr(self, "_t1_profiles", None)
        if store is None:
            yield event.plain_result("T1 外观档案存储尚未就绪。")
            return

        tokens = (event.message_str or "").strip().split()
        if tokens and tokens[0].lstrip("/").lower() == "tier1":
            tokens = tokens[1:]

        doc = self._persona_for(umo)
        cur_world = doc_world_code(doc) if doc is not None else ""
        scope = self._t1_scope(umo)
        in_grp = bool(getattr(self, "groups", None) and self.groups.in_group(umo))
        grp_name = scope if in_grp else ""

        parsed = parse_tier1_command(tokens, current_world=cur_world)
        act = parsed.get("action")

        if act == "overview":
            yield event.plain_result(
                format_t1_overview(
                    store, scope, current_world=cur_world, group_name=grp_name)
            )
            return

        if act == "error":
            yield event.plain_result(parsed.get("message") or "参数格式有误，输入 /tier1 查看用法。")
            return

        world = str(parsed.get("world") or "")
        spec = WORLD_SPECS.get(world)
        if spec is None:
            yield event.plain_result(f"未知世界观代号：{world!r}。")
            return

        if act == "status":
            yield event.plain_result(
                format_world_t1_status(store, scope, world, group_name=grp_name)
            )
            return

        if act == "field_help":
            field = parsed.get("field")
            eff = resolve_effective_t1_profile(store, scope, world)
            if field == "masked":
                if spec.mask is None:
                    yield event.plain_result(f"「{spec.world_name}（{world}）」没有面具切换项。")
                    return
                cur_m = "on（佩戴）" if eff.get("masked") else "off（未戴，默认）"
                yield event.plain_result(
                    f"【{spec.world_name} · 面具】当前：{cur_m}\n"
                    f"用法：/tier1 {world} 面具 on | /tier1 {world} 面具 off"
                )
                return
            if field == "outfit":
                if not spec.outfits:
                    yield event.plain_result(f"「{spec.world_name}（{world}）」没有服饰切换项。")
                    return
                opts = " / ".join(
                    spec.outfits[k].aliases[0] + ("（默认）" if k == spec.default_outfit else "")
                    for k in spec.outfit_order
                )
                yield event.plain_result(
                    f"【{spec.world_name} · 服饰】当前：{eff.get('outfit_title')}\n"
                    f"可选：{opts}\n"
                    f"用法：/tier1 {world} 服饰 <名>"
                )
                return
            if field == "variant":
                if not spec.variants or not spec.gender_switchable:
                    cur_v = eff.get("variant_label") or "无固定形象"
                    yield event.plain_result(f"「{spec.world_name}（{world}）」不支持切换性别（当前：{cur_v}）。")
                    return
                opts = " / ".join(
                    f"{vs.name}" + ("（默认）" if k == spec.default_variant else "")
                    for k, vs in spec.variants.items()
                )
                yield event.plain_result(
                    f"【{spec.world_name} · 性别/角色】当前：{eff.get('variant_label')}\n"
                    f"可选：{opts}\n"
                    f"用法：/tier1 {world} 性别 男 | /tier1 {world} 性别 女"
                )
                return
            if field == "note":
                yield event.plain_result(
                    f"【{spec.world_name} · 备注】当前：{eff.get('note') or '无'}\n"
                    f"用法：/tier1 {world} 备注 <描述> 或 /tier1 {world} 备注 清空"
                )
                return

        scope_desc = f"记忆组「{grp_name}」内会话同步生效" if grp_name else "当前会话已生效"

        if act == "reset":
            _old, new_eff, changes = reset_t1_profile(store, scope, world)
            if changes:
                self._queue_t1_switch_notice(umo, world, changes)
                yield event.plain_result(
                    f"已将「{spec.world_name}（{world}）」的 Tier 1 形象重置为默认态（{scope_desc}）。\n\n"
                    + format_world_t1_status(store, scope, world, group_name=grp_name)
                )
            else:
                yield event.plain_result(
                    f"「{spec.world_name}（{world}）」本来就是默认形象，无需重置。"
                )
            return

        if act == "set":
            field = str(parsed.get("field") or "")
            val = parsed.get("value")
            kwargs: dict[str, Any] = {field: val}
            try:
                _old, _new, changes = set_t1_profile(store, scope, world, **kwargs)
            except ValueError as e:
                yield event.plain_result(f"{e}\n\n" + format_world_t1_status(
                    store, scope, world, group_name=grp_name))
                return

            if not changes:
                yield event.plain_result(
                    f"「{spec.world_name}（{world}）」当前已是该设定，无变化（{scope_desc}）。"
                )
                return

            self._queue_t1_switch_notice(umo, world, changes)
            yield event.plain_result(
                f"已更新「{spec.world_name}（{world}）」Tier 1 形象（{scope_desc}）：\n"
                + "\n".join(f"  · {c}" for c in changes)
                + "\n\n"
                + format_world_t1_status(store, scope, world, group_name=grp_name)
            )
            return

    # ------------------------------------------------------------------ 卸载
    async def terminate(self):
        # ---- 摘除可选扩展接口 ----
        try:
            _ext = getattr(self, "extapi", None)
            if _ext is not None and getattr(self.context, "ccn_extapi", None) is _ext:
                delattr(self.context, "ccn_extapi")
            self.extapi = None
        except Exception as _ext_err:
            logger.warning(f"[chatcore_neo] extapi 摘除失败: {_ext_err!r}")
        """插件卸载：把还没落盘的东西保存下来。

        每一项**单独 try**：旧实现把 5 个保存塞进同一个 try，
        只要 `memory.flush()` 抛错，后面的 templates 与 3 个状态映射表
        就全都不会保存，而且完全静默 —— 卸载时数据丢失且无任何线索。
        """
        try:
            self.banter.stop_all()
        except Exception as e:
            logger.warning(f"[chatcore_neo] 卸载时停止群聊串门失败: {e!r}")
        try:
            for rt in (getattr(self, "_runtimes", {}) or {}).values():
                await rt.scheduler.stop()
        except Exception as e:
            logger.warning(f"[chatcore_neo] 卸载时停止主动消息调度失败: {e!r}")
        jobs = [
            ("记忆缓存", lambda: self.memory.flush()),
            ("组内近况", lambda: self.group_journal.flush()),
            ("事件模板", lambda: self.templates.save()),
            ("会话人格表", lambda: self.state.session_persona.save()),
            ("会话对话映射", lambda: self.state.session_convs.save()),
            ("初始化标记", lambda: self.state.session_initialized.save()),
            ("注入覆盖表", lambda: self.state.inject_overrides.save()),
            ("会话发言参数", lambda: self._session_params.save()),
            ("动态 NSFW 状态", lambda: self._nsfw_state.save()),
            ("会话人格病娇开关", lambda: self._session_yandere.save()),
            ("暗版切换过渡状态", lambda: self._yandere_transitions.save()),
            ("T1 主角外观档案", lambda: self._t1_profiles.save()),
            ("T1 外观切换过渡", lambda: self._t1_transitions.save()),
        ]
        for name, fn in jobs:
            try:
                fn()
            except Exception as e:
                logger.warning(f"[chatcore_neo] 卸载时保存「{name}」失败: {e!r}")

