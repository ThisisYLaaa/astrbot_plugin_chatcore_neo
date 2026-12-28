# 更新日志

## v2.5.0 — 2026-12-29

> 本版本汇总了 12 月 4 日至 12 月 29 日的全部架构演进与稳定性修复：覆盖 **KV 前缀缓存稳定化 + 动态预算分配**、**薄索引 + 按需拉取工具体系（`agent_pull`）**、**群聊插话/意图/不回复判定中心（`interject`）**、**同群多 Bot 互怼剧场（`banter`）**、**命令拆组重构（`/role` `/cast` `/mem` `/ccn`）**、**私聊/群聊提示词双轨与动态 `nsfw_state`**、**流式/工具泄漏/空回复重试防线** 以及 **WebUI 管理页整合升级**；仓库仍只发布插件本体与配套 SFW 技能模板（`skills_template/`），不包含测试工具（`tests/`）、人格库与 NSFW 切片。

### 新增

- **KV 前缀缓存稳定化与动态预算分配**（新增 `core/budget.py`；改造 `core/assembler.py`、`core/inject.py`）：
  - 静态规则与查表保持在稳定的前缀区，动态状态、时间、近期对话与召回按预算分层装配，显著提升大上下文场景下的 Prompt Prefix Cache 命中率。
- **混合薄索引 + 按需拉取工具体系**（新增 `core/agent_pull.py`、`core/graph/explore.py`、`core/protagonist.py`；`main.py`）：
  - 新增 5 项按需拉取工具：`cross_session_recent`（跨会话近况）、`character_lookup`（角色名片查询，禁止自查）、`memory_graph_explore`（记忆知识图谱探索）、`recent_history_search`（近期对话检索）与 `nsfw_state`（动态会话 NSFW 开关）；
  - 新增 `core/protagonist.py` 统一管理各世界观主角/特权身份档案，并注册明日方舟（`ak`）世界观与对应 UI 标签。
- **群聊插话、隐性意图与不回复判定中心**（新增 `core/interject.py`、`core/webadmin_interject.py`；`core/judge.py`、`core/attention.py`、`main.py`）：
  - 将注意力接话、隐性意图与不回复判定整合为统一中心，支持按群独立策略、引用回复触发修正、冷启动保护、多 Bot 冲突防线与更干净的判定上下文。
- **同群多 Bot 互怼剧场（Peer Banter）与离线适配器感知**（新增 `core/banter.py`、`core/qq_profile.py`；`core/proactive.py`、`main.py`）：
  - 共享群内多实例支持受控的 Bot 间自然接茬剧场，并同步群冷却时间戳；
  - 主动消息与互怼调度通过 WebSocket / `get_status` 跳过离线适配器，避免对掉线账号空发任务；
  - 群主动消息彻底隔离模板发送者与 Tier 1 视角，并明示「对方尚未发消息、可能仍在休息」的上下文语义。
- **动态会话 NSFW 状态与 NSFW 记忆隔离**（新增 `core/nsfw_state.py`、`core/memory/nsfw.py`；`core/memory/service.py`、`core/memory/store.py`）：
  - 通过关键词、工具或 `/nsfw` 指令触发临时动态 NSFW 注入，闲置超过 5 轮自动关闭；
  - 严格隔离 NSFW 记忆、按 `source_umo` 拆分待固化缓冲并净化 SFW 印象，防止成人向细节串入普通群聊。
- **流式块级气泡、空回复重试与工具泄漏恢复**（新增 `core/narrative_blocks.py`、`core/filter_retry.py`、`core/tool_leak_guard.py`、`core/tool_replay.py`、`core/compat.py`）：
  - 剧情向支持轻量 `【人格名】` 说话人标签与本地按块分段气泡发送，单句台词自动剥离孤立中文句尾句号；
  - `filter_retry` 支持在上游返回空回复 / 仅思考回复或 `content_filter` 截断时自动抢救/单次重试，并修复流式复用 chunk 导致的缓冲污染；
  - `tool_leak_guard` 自动拦截并恢复正文内泄漏的内联工具调用片段，普通聊天轮次剥离 `send_message_to_user` 以防绕过标记与分段管线。
- **全局辅助模型集中配置与 Embedding 缓存隔离**（新增 `core/global_models.py`；`core/memory/embedder.py`、`core/webadmin.py`、`pages/admin/index.html`）：
  - 统一管理总结、判定、意图、印象、大纲与分段等辅助模型配置，隔离不同实例的向量嵌入缓存。

### 变更

- **命令体系拆分重构**（新增 `core/commands.py`；`main.py`）：
  - 原 `/persona` / `/chatcore` 拆分为职责更清晰的 `/role`（人格切换/校验/重载）、`/cast`（多人格同台）、`/mem`（记忆查询与维护）、`/ccn`（运行状态/诊断/清理），配合 `/nsfw`、`/yandere`、`/tier1`、`/character` 并引入 Tier 1 权限门控。
- **私聊 / 群聊提示词双轨拆分与护栏精简**（移除 `core/age_guard.py`；更新 `core/assembler.py`、`core/persona/render.py`、`core/inject.py`、`skills_template/_pfm_framework/`）：
  - 拆分私聊与群聊行为规范，新增 SFW 切片 `skills_template/_pfm_framework/core_private.md`（共 16 份）并同步更新 12 份 SFW 切片；
  - 归档移除早期特定模型专用的 `core/age_guard.py` 与冗长负向示例清单，改为正向引导、跨轮反重复与语义自然换行。
- **WebUI 管理页整合升级**（`core/webadmin.py`、`core/webadmin_interject.py`、`pages/admin/index.html`）：
  - 整合为 5 大精简工作区（工作台 / 会话中心 / 人格与角色 / 记忆与图谱 / 配置与维护），支持按实例切换人格与解耦记忆组、常用配置精简视图、全局辅助模型面板、知识图谱自适应视口缩放与手动缩放保留、失败写入保留重试。
- **多人格同台体验打磨**（`core/costars.py`、`core/assembler.py`、`core/output.py`）：
  - 副人格状态数值转感官文本、修复同台状态隔离与 TTS 分声线、补全 `costar_memory_top_k` 配置声明。

### 修复

- **管线边界与热重载稳定性加固**（`core/interject.py`、`core/session_params.py`、`core/filter_retry.py`、`core/stream.py`、`core/proactive.py`、`main.py`）：
  - 修复 `MergeGate` 群聊跨发送者混批、工具调用后重放已发送文本、`NarrativeBlock` 热重载鸭子类型断言、非显式清空覆盖原会话参数、`is_benign_call_prefix` 空白前缀误放行、以及 `ComponentType.Plain` 枚举兼容问题；
  - 修复多处中文引用/艾特别名容错与跨会话召回触发守卫，并完成全仓隐私脱敏清理（真实 QQ/群号、本机绝对路径与个人实例名占位化）。

## v2.4.1 — 2026-12-03

> 本次更新聚焦**提示词精细化装配与按需瘦身**、**重度病娇执念表现调优**、**记忆固化重试与管理页一键补量化**，以及配套 SFW 技能模板同步；仓库仍只发布插件本体与配套 SFW 技能模板（`skills_template/`），不包含测试工具（`tests/`）、广告技能与 NSFW 技能。

### 新增

- **记忆固化自动重试与 WebUI 补量化**（`_conf_schema.json`、`core/memory/summarizer.py`、`core/memory/service.py`、`core/webadmin.py`、`pages/admin/index.html`、`migrations/audit_and_fix_memory.py`）：
  - 新增 `memory_summary_retries`（默认 `2` 次），`memory_summary_timeout` 默认由 `30` 秒调整为 `60` 秒，降低总结超时导致的降级率；
  - 新增 `is_degraded_atom` / `MemoryService.refix_atom` 与 `POST /api/chatcore_neo/memory/refix`，管理页记忆列表展示降级状态徽标，支持单条「重新量化」与整会话「补量化降级」；总结完成后若未降级自动顺带补量化残留降级条目；
  - 新增离线批量审计/修复脚本 `migrations/audit_and_fix_memory.py`（支持先出干跑对照预览 JSON/Markdown 再 `--apply-from` 落盘）。
- **NSFW 按语境按需展开与结构化静态表剥离**（`core/persona/render.py`、`core/assembler.py`、`main.py`）：
  - 新增 `main._is_nsfw_context` 与 `AssemblerInput.nsfw_detail`，日常开启 NSFW 时只注入轻量守卫（`load_nsfw_gate`），进入露骨/亲密语境自动展开全量规范；私聊剧情向全量展开时自动剥离 `format/narrative.md` 中重叠的示例表（`compact_narrative_format`）；
  - 当运行时已注入当前【情绪 / 时段 / 好感】单行状态时，纯逻辑裁剪人格正文及关系段中的静态多行查表（`prune_tier_affection_section` 等），降低每轮稳定段体积。

### 变更

- **病娇执念模式与共享折射滤镜调优**（`core/assembler.py`、`core/persona/render.py`、`core/inject.py`、`skills_template/_pfm_framework/yandere.md`）：
  - `load_yandere_tier_body` 改为返回 `(body, custom_yandere_tier)`；`yandere.md` 共享滤镜移至 `stable` 段末尾（`lore` 之后）压过上文克制/退让表述（存在定制 `tier.yandere.md` 时不再重复拼接）；
  - 强化重度病娇双面反差、Tier 1 抗命收紧逻辑及好感度状态注入描述。
- **记忆总结称呼规范化**（`core/memory/summarizer.py`、`main.py`）：
  - 固化总结显式传入世界观固定称谓 `tier_role` 与 Tier 1 用过的 QQ 昵称清单 `tier1_names`，避免摘要里混入「你 / 对方」或 QQ 昵称。
- **工具调用垫话约束与私聊 `@` 收紧**（`skills_template/_pfm_framework/{core.md, format/common.md}`、`main.py`）：
  - 明确查记忆/设定等幕后工具调用时正文留空，同步更新 `skills_template` 中的 3 份 SFW 切片（`core.md`、`format/common.md`、`yandere.md`）；
  - 私聊自动关闭 `[[at:uid]]` 标记引导。

### 修复

- **指令事件不再误入连发合并或群聊流水**（`main.py`：`_is_command_event`）：
  - `/yandere on` 等指令跳过 `MergeGate` 与群聊发言流水记录，防止指令文本在连发窗口漏给下一轮 LLM。

## v2.4.0 — 2026-12-02

> 本版本对比 `v2.3.0`（含 11 月 29 日仓库整理）合入了多会话分线、人格音色与分段 TTS、病娇执念模式、多人格沙箱隔离、管理页 Fluent UI 改版以及 QQ 自动回复闸门等全部最新能力；仓库仍只发布插件本体与配套 SFW 技能模板（不提供人格库、测试工具与 NSFW 技能）。

### 新增

- **QQ「请勿打扰」自动回复无条件闸门**（`main.py`：`_is_auto_reply_text` / `_block_auto_reply`，同时挂在 `on_any_message` 与 `on_llm_request_gate`）：
  对方 QQ 状态为「请勿打扰」且启用了自动回复时，协议端回传的消息以 `[自动回复]` 开头。现在在进入流式准备、连发合并、注意力唤醒、主动空闲计时与群流水记录之前无条件拦截并 `stop_event()`（不设配置开关、不放行私聊、也不受 `block_unmatched_command` 影响），彻底避免双方互相触发回复的死循环与上下文污染。
- **人格独立音色与剧情向分段语音**（新增 `core/persona_voices.py`：`PersonaVoiceStore`；`core/tts.py`：`TTSService._with_voice`；`main.py`：`voice_of` / `_tts_gate` / `_emit_with_tts`；`core/webadmin.py`：`set_persona_voice`）：
  - 支持在管理页「人格与角色」为每个人格单独绑定 TTS `voice_id`（存 `state/_persona_voices.json`），**未填写音色的人格不发语音**（不用其他音色兜底）；
  - 通过浅拷贝 provider 实例覆盖 `voice_setting`，避免多会话并发串音；
  - 剧情向回复按「描写 / 台词」分段发送，台词段语音在下一段描写之前同步发出。
- **病娇执念模式（`/yandere`）**（`core/persona/render.py`：`prune_intimate_for_yandere` / `load_yandere_body` / `load_yandere_tier_body`；`core/session_params.py`：`RULE_IDS` / `resolve_rules`；`core/assembler.py` / `core/inject.py`；`main.py`：`yandere_command`；配套 SFW 切片 `skills_template/_pfm_framework/yandere.md`）：
  - 仅对特权用户（Tier 1）生效，普通群友（Tier 2）物理隔离；
  - 支持 `/yandere [on|开|off|关]` 指令与 WebUI 会话设置开关；开启后自动剪除 `tier.intimate.md` 中的刹车章节，并加载 `yandere.md` 折射滤镜（或优先读取可选的 `tier.yandere.md`）。
- **多人格同台 `<role>` 沙箱隔离与分角色记忆**（`core/costars.py`、`core/assembler.py`、`core/output.py`：`split_reply_by_speaker` / `format_speaker_transcript`；`core/memory/service.py` / `core/memory/summarizer.py`；`main.py`：`_remember_multi`）：
  - 主角与副人格分别封装在独立的 `<role>` 沙箱内，各自携带自己的印象与记忆召回，避免单脑同台时记忆串台；
  - 按 `【角色名】` 拆分同台台词并生成现场记录，各自按第一人称固化进对应 `persona_id` 的长期记忆。
- **内心独白自动归位**（`core/history_hygiene.py`：`split_inner_thoughts` / `reroute_inner_thoughts`；`main.py`）：
  将历史消息 `assistant` 正文中夹带的 `（心想：…）` / `（心里想：…）` 等第一人称独白搬入无签名的 `think` 分块（保留第三人称括号描写与带签名思考块），避免内心独白在后续轮次被回灌成台词或既成事实。
- **人格目录 mtime 增量同步**（`core/persona/service.py`：`sync_one` / `sync_if_stale`；`core/webadmin.py`）：
  管理页查看或分配人格时按文件 `mtime` 增量检测新增与变更，无需每次全量重载。

### 变更

- **记忆组改为「按人格分线 + 支持跨实例归组」**（`core/groups.py`：`home_instance` / `instances_of` / `memory_instance_of`；`main.py`：`mem_inst_of` / `apply_group_to_session` / `_persona_for`；`core/webadmin.py`）：
  - 组人格从「强制覆盖」降级为「新成员默认值」，会话自己的 `/persona` 选择优先（新增 `/persona group` 才显式同步全组），副人格降为会话级配置；
  - `instance` 字段改为「记忆落点（主实例）」，放开跨实例归组与跨实例合并，组内不同实例的会话共用主实例的 `memory.db`。
- **用户印象改为按「人格 × 用户」隔离存储**（`core/state/store.py`：`impression_keys` / `impression_all_keys`；`core/webadmin.py`）：
  读取时按三段键 / `人格__用户` / 旧纯 `uid` 依次回落兼容历史数据；管理页人工覆写时同步写回该用户的各份印象文件。
- **流式传输与 TTS 互斥**（`_conf_schema.json`、`main.py`）：
  开启 `enable_streaming` 后配置面板自动隐藏 TTS 项，并在保存时确保互斥；普通群友默认好感度 `group_member_initial_affection` 由 `30` 调整为 `45`，同步优化等级 2（普通群友）的友好相处描述（`skills_template/_pfm_framework/core.md`、`core/inject.py`）。
- **WebUI 管理页升级为 Windows 11 Fluent 风格**（`pages/admin/index.html`）：
  整合为 7 大工作区（工作台 / 会话中心 / 人格与角色 / 记忆与图谱 / 交互与护栏 / 实例与配置 / 维护与诊断），补齐人格音色编辑、会话 `yandere` 规则开关、跨实例记忆组视图与离线预览支持。
- **配套技能模板同步**（`skills_template/_pfm_framework/`）：
  同步更新 `core.md` 并新增 SFW 滤镜 `yandere.md`（共 15 份 SFW 框架块；仍不包含任何人格、测试脚本与 NSFW 技能）。

### 修复

- **连续标点中间断句**（`core/output.py`：`_sentences`；`core/stream.py`：`_positions` / `_eat_punct_run`）：
  `……`、`！！！！`、`♪♪` 等连续句末标点串不再被逐字符拆开，避免出现只含单个省略号或全标点的碎片消息。
- **多人格同台记忆缓冲清理误伤**：`MemoryService._consume_pending` 只消费本轮已完成固化的 `persona_id`，不误删同组其他人格的待固化轮次。

## v2.3.0 — 2026-11-29

> 这一轮的主线是「让 NSFW 这条链路的规则真的落到行为上」，外加一个把模型注意力钉住
> 跨轮剧情的机制。括号里仍是函数名 / 配置项，可在代码中对照。

### 新增

- **NSFW 剧情 flag（跨轮大纲）**（`core/nsfw_plot.py`：`PlotStore` / `build_block` /
  `generate_outline`；工具 `nsfw_plot_start` / `nsfw_plot_end`；配置 `enable_nsfw_plot` /
  `nsfw_plot_model` / `nsfw_plot_timeout`）：角色调 `nsfw_plot_start` 时先派子代理按
  **自身人格与世界观**写一份四段大纲（暗示 → 按捺不住 → 占有欲 → 收束），连同前提落盘到
  `state/_nsfw_plot.json`；flag 在线期间每轮把大纲以 `extra_user_content_parts` +
  `mark_as_temp()` 注入 —— **不落库、不进聊天记录、不被滚动窗口挤掉**，轮数逐轮递增；
  剧情结束由角色调 `nsfw_plot_end` 放下。大纲输出必须带 `①②③④` 四段标记，拿不到就
  当没写成（避免把"我无法创作"当大纲每轮注入）。配套技能 `data/skills/func_nsfw_plot`。
- **发送侧剥离思考块**（`core/history_hygiene.install_send_side_strip` /
  `blank_payload_reasoning` / `set_send_side_strip_enabled`；`main._ensure_send_side_strip`）：
  钩子装在 `ProviderOpenAIOfficial._finally_convert_payload` 上，**只清发出去的 think 正文**，
  `req.contexts` 与落库历史一个字节不动。装不上自动退回请求侧剥离并告警。
- **NSFW 规范升级**（`skills/_pfm_framework/nsfw/{core_private,core_nobracket,policy_private,
  policy_nobracket}.md`）：新增「台词里概率性漏音」「身体反应自己判」「他的动作归他（将要 ≠ 已发生）」
  「跨轮反重复」「部位名词表」「至少两个括号块」六条硬约束，以及「默认纯爱、明确要求才跟」的底线节。
- **非 NSFW 会话的技能清单剥离**（`core/inject.strip_nsfw_skills`）：框架的
  `build_skills_prompt()` 不分会话，普通群聊也会带上「NSFW 场景的推进策略…」；现在
  `eff_nsfw` 为假时把这几条整条摘掉（含规则段里拿它当示例的路径），一条不剩时整段
  `## Skills` 一起删。
- **管理页 `select_provider` 字段渲染成下拉**（`webadmin.build_config` 增加 `providers`、
  `judge.list_chat_provider_ids`、`pages/admin`）：数据源只收能当子代理的 chat provider；
  当前值不在列表里会补一个 option，拿不到列表则退回文本框。
- **风格库**（`core/style_bank.py`：`card` / `lexicon` / `exemplars`；配置 `style_bank_enabled` /
  `style_bank_model_keywords`；管理页「风格」页签）：把写作口径当数据喂进去——硬规则卡、替换表与禁句、
  按场景挑 2 条样例；只在装配了露骨内容规范的会话生效，且只对指定模型注入。
- **年龄口径守卫**（`core/age_guard.py`；配置 `age_guard_*`）：把外部 grok-shield 的活搬进插件。
  上游 grok 系有硬年龄闸，它做两件事——用户句里有年龄线索/缺成年锚点就**改写用户句**，
  被上游拒了就按成年口径**重问一次**（只一次、不带 tools、失败就原拒答照发）。
- **外部扩展接口**（`core/extapi.py`）：供其它插件读会话状态 / 上交上下文行；
  **没有注册者时零行为**，不 import 任何外部插件。
- **记忆卫生**（`core/memory/hygiene.py`）与人格切换上下文对账（`_sync_session_persona_context`）：
  把「拒答声明」从长期记忆与图谱里清出去；人格切换时按人格对齐会话，不再串台。
- **迁移脚本**：`migrations/refix_degraded_memory.py`（用指定模型重固化被上游拒答而降级的记忆：
  重写 summary/topics/key_facts/kind/importance + 重算向量 + 重建图谱条目，默认干跑、写前整库备份）、
  `restore_reasoning_from_backup.py`（从 `data_v4.db.bak-*` 按正文对齐补回被误删的 think）、
  `rollback_last_turns.py`（回滚最近 N 轮会话）、`show_thinking.py`（查库看落盘思考）、
  `purge_memory_refusal.py` / `purge_reasoning_pollution.py`（清洗被拒答/思考污染的旧记忆）。

### 变更

- `_conf_schema.json` 新增 `enable_nsfw_plot` / `nsfw_plot_model` / `nsfw_plot_timeout`；
  `strip_history_reasoning` 与 `prune_saved_reasoning` 的说明改为「发送时清空正文、库原样保留」。
- `core/history_hygiene.DEFAULT_TOOL_NAMES` 收录 `nsfw_plot_start` / `nsfw_plot_end`，
  它们的结果（含大纲全文）按既有规则在旧轮次被替换成占位符。
- `core/inject.build_inject_text`：非 NSFW 会话只说一句「禁止色情内容」；对特权用户改为
  「没有开启露骨内容，尺度自己把握，不必展开、不用给写法」——**动态段不再携带任何写法指引**。
- `webadmin` 的装配预览接口改从查询串读 `nsfw`（此前只写形参，页面点"关"也不生效），
  并在带 `umo` 时跟随该会话的实际开关。

### 修复

- **历史里的思考块被逐轮删光**：旧实现把 `req.contexts = strip_reasoning(req.contexts)` 放在
  `on_llm_request`，而框架会用同一份 contexts 建 `run_context.messages`、跑完
  `internal._save_to_history()` **全量覆盖**写回 `conversations.history` —— 每轮剥一次、库里就永久少一次
  （实测活跃会话从 50 段掉到 1 段）。改到 provider 组完 payload 的最后一跳后，库原样保留。
- **非 NSFW 会话的提示词污染**：技能清单里的 NSFW 条目 + 写法词不再出现在不允许的会话里。
- **装配预览与实况不一致**：预览的 `nsfw` 开关如今真的生效。

### 测试

- 51 个测试模块，`python tests/run_tests.py` **987 通过 / 0 失败 / 1 跳过**（含新增
  `test_nsfw_plot.py`、`test_nsfw_gate.py`、`test_reasoning_hygiene.py`）。
## v2.2.0 — 2026-11-09

> 这一段的代码此前只存在于线上运行目录，本轮整理按「以运行版本为准」把它同步进仓库，
> 并顺延版本号为 **v2.2.0**（`metadata.yaml` 同步）。
> 每条都能在代码里找到对应实现：括号里是函数名或配置项。

### 新增

- **撤回拍一拍**（`enable_recall_poke`，`_spawn_recall_poke` / `_recall_poke_target` / `_poke_user`）：
  识别 `group_recall` / `friend_recall` 后拍一拍被撤回的人，群聊发 `group_poke`、私聊发 `friend_poke`；
  平台不支持就静默跳过；同一会话 3 秒只拍一次，另有 claim 去重（一次撤回可能同时来通知与重投）；
  拍一拍异步发出，不阻塞消息管道。
- **已移除实例的盘点与清理**（`InstanceStore.live_ids` / `orphan_ids`、`webadmin.build_orphans` /
  `_orphan_detail` / `purge_orphan_instance`）：区分「AstrBot 里还在的实例」与「磁盘上残留的实例」，
  能列出每个残留实例还占着什么（会话目录、记忆组、磁盘体积），支持归档或彻底删除；
  插件自己的 `default` 兜底目录不算残留。
- **主动消息参数独立成「功能级默认」一层**（`proactive.load_settings` / `save_settings` /
  `webadmin.set_proactive_defaults`）：不再混在实例配置里，读写走原子替换，损坏文件回落内置默认。
- **主动消息按实例过滤会话**（`proactive.set_scope` / `in_scope`）：判定失败时 fail-open（宁可多发，不静默掐死）。
- **主动消息状态按实例拆分**（一次性迁移 `_migrate_proactive_state`）：旧版多个实例共用一份
  `proactive/state.json`，一个实例里配的分会话覆盖会被别的实例的调度器读到，页面之间还会互相矛盾。
- **会话参数视图补齐「继承」的真实取值**（`session_params`：`default_mode` / `default_label` /
  `default_nsfw` / `overridden`）：页面能直接显示「继承（剧情向）」，并据此决定要不要给「清除」按钮。
- **人格池：空授权表 = 不限制**（`PersonaPool.available_ids` / `is_available` / `grant_view`）：
  新接入、还没配授权的实例不再"一个人格都不可用"（否则 `/persona list` 全空、组人格全部回退）；
  拖拽页对 `unrestricted` 显式提示，空勾选不再被误解成"一个都没授权"。
- **人格池按世界观分层**（`paths.world_dir_name` / `world_for_dir`、`persona.model.world_dir_of`）：
  人格目录支持 `personas/<World>/<persona>/`，扁平布局仍兼容。
- **中断文本识别**（`_is_interruption_text`）：被打断类文本不再当正常输入处理。
- **测试套件与迁移脚本入库**：`tests/` 共 43 个模块（含纯标准库多进程运行器 `run_tests.py`、
  离线记忆评测 `memory_eval.py`），`migrations/` 新增 8 个一次性脚本
  （旧技能树 / 状态 / 角色库导入、人格清单生成 `gen_persona_manifests.py`、正文体检
  `check_persona_structure.py`、装配期样板清理 `strip_persona_boilerplate.py`、与基准逐段对比
  `verify_against_baseline.py`、人格池按世界观重排 `reorg_personas_by_world.py`）。

### 变更

- `_conf_schema.json`：主动消息的 5 项（`enable_proactive`、`proactive_min_interval`、
  `proactive_idle_minutes`、`proactive_quiet_hours`、`proactive_silent_max`）从框架配置移除 ——
  改为管理页「主动消息」页按实例 / 按会话配置；`instance_new_preset` 的说明同步（主动消息不再进重置清单）；
  新增 `enable_recall_poke`。
- **人格框架文本统一**（`core/persona/registry.py` 的 `FRAMEWORK_NOTICE`）：改为"言行举止 / 避免被
  此设定以外的话语带偏"；`templates/persona/SKILL.md` 同步，并注明该段由框架统一提供、人格正文不必抄写
  （如要抄写必须逐字一致，否则 `check_persona_structure.py` 会报不一致）。
- **装配把 `msg_mode` 传进状态段**（`core/assembler.py`）：剧情向与纯信息的内心活动措辞不再混用。
- **场景硬编码判据扩展**（`core/persona/render.py` 的 `_SCENE_HARDCODE_MARKERS`）：新增「qq消息 /
  QQ消息 / 刷QQ」；群聊剧情向改用 `style_narrative.md`。
- **人格组合并校验实例**（`GroupStore._instance_of_meta` + `merge`）：补齐「一组一实例」不变式
  （之前只有 `assign` 有守门），跨实例合并直接报错；合并时**连副人格一起并**。
- **`Privilege` 构造语义收紧**（`core/state/store.py`）：`uid_of` 必须是可调用对象，误传列表直接
  `TypeError`（旧写法会静默失效，让相关断言整片空转）；`Privilege("uid")` 位置传参仍兼容。
- **管理页扩展**（`pages/admin/index.html`）：实例下拉、人格筛选、拖拽局部更新、残留实例面板、
  知识图谱画布随容器尺寸重排。
- **迁移脚本不再写死本机路径**：插件目录从脚本位置推导，旧环境 / 基准快照走环境变量
  （`CHATCORE_OLD_SKILLS`、`CHATCORE_OLD_STATE`、`CHATCORE_OLD_DATA`、`CHATCORE_BASELINE`、
  `CHATCORE_PREFERRED_QIDS`）。

### 修复

- 一次撤回被拍成连击（重复通知 / 重投）→ 3 秒冷却 + claim 去重。
- 人格组合并时源组的副人格被静默丢弃。
- 「空授权表」被当成"一律不可用"，导致新实例人格列表全空、组人格全部回退。
- `Privilege(["uid"])` 静默失效（测试全绿但什么都没验）。
- 主动消息跨实例串台（共用 `state.json`）。
- 会话参数的「继承」显示与实际取值不符（私聊那行写着「继承（全局设置）」，实际是剧情向）。
- `_recall_poke_at` / `_recall_poke_claims` 原先只在首次触发时 `hasattr` 懒初始化，
  `tests/test_plugin_wiring.py` 的接线静态检查会判定「属性没构造」；改为在 `__init__` 显式构造
  （测试替身 `FakePlugin` 同步补齐），测试从 711 passed / 46 failed 变为 713 passed / 44 failed
  （裸克隆口径，剩余失败均因缺人格库数据）。

## 仓库整理 — 2026-11-09

### 变更

- 以线上运行版本为准同步 `main.py`、`core/`、`pages/`、`_conf_schema.json`、`templates/`、
  `migrations/`、`tests/`、`metadata.yaml`；仓库独有文件（`README.md`、`LICENSE`、`CHANGELOG.md`、
  `.gitignore`）保留。
- `tests/` 首次公开：新增 `tests/_env.py`（从插件位置推导 AstrBot 安装路径，环境变量可覆盖）、
  `tests/conftest.py`（让 pytest 把用例自带的「环境不满足」识别成 skip）；离线评测集
  `tests/data/memory_eval.json` 换成**合成样例**，真实向量快照不入库。
- 隐私脱敏：真实 QQ / 群号 / message_id 统一换成占位（`100000001` / `200000001` / `300000001` 系列），
  测试与迁移脚本里的本机绝对路径改为变量 / 环境变量；`no_reply_judge_exempt_users` 的默认值保持空列表。
- `.gitignore` 补充：`*.bak2-*`、迁移报告、`tests/data/memory_eval_vecs.json`、缓存目录。
- README 重写：定位、核心能力、安装与依赖、按 `_conf_schema.json` 分组的配置说明、WebUI 入口、
  目录结构、数据目录、测试跑法、迁移说明。

## v2.1.0 — 2026-10-26

### 新增

- **人格组 v2**：一个实例可建多个组，每组绑定一个人格 + 任意多会话；组内记忆召回共享、人格与副人格同步、入组即刻对齐（人格 + 副人格 + 群名片 + 切换提醒）；跨实例归组直接拒绝。
- **组内近况注入**：把同一用户在同组**其他会话**、时间窗内的「原话 + bot 回复」注入本轮提示词，配置项 `group_recent_enabled` / `group_recent_window_min` / `group_recent_limit` / `group_recent_max_chars`。
- **每实例单特权用户**：`privilege_uid` 取代旧的全局名单 + 前缀覆盖，实例之间互不串号。
- **按实例的运行时**：注意力、判定、分段、戳一戳、合并、TTS、印象、角色名、调度器全部按实例各一套，配置热同步（`sync_config()`）。
- 管理页「记忆组」重做：组卡片编辑、会话表批量入组 / 移出、一键同步群名片。
- 管理页「人格分配」改为容器级事件委托 + 局部更新，拖拽不再整页重绘。
- 知识图谱页新增**人格筛选**。

### 变更

- 总览 / 记忆 / 注意力 / 交互 / 主动消息 / 知识图谱 / 角色接口全部支持 `?inst=`，默认实例回退读、写操作抛错。
- 群名片对齐批量执行，启动后 20s / 45s / 90s 三次重试（平台适配器晚连）。
- 流式收尾额外输出一条完整回复日志，便于排查分段问题。
- 清理残留支持**归组会话**：清自身状态并从组里摘掉，但不动共享记忆。

### 修复

- `_conf_schema.json` 里 `no_reply_judge_exempt_users` 默认值不再是作者本人的号。
- 屏蔽框架 `pre-send event hook` 在流式下的无害告警（不改框架源码）。
- `.gitignore` 不再误排除 `core/memory/`、`core/state/`。

## v2.0.0 — 2026-10-25

- 首次公开：人格 × 记忆 × 多实例内核（人格目录、SQLite 记忆 + 知识图谱、注意力判定、主动消息、流式分段、角色名识别、印象系统）。
- 按平台实例隔离配置与记忆库，人格池 × 实例授权矩阵，管理页 17 个页签。