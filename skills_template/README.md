# skills_template —— 配套技能（SFW 部分）

ChatCore Neo 的人格提示词装配依赖 AstrBot 的技能树 `<data>/skills/`：框架块 `_pfm_framework/`、
各 `func_*` 技能、以及 `_worlds/` 世界观卡。这些**因人格而异**，不是插件代码的一部分，
所以没有打进插件本体、也不会在安装时自动启用。

本目录只提供**日常（SFW）聊天能直接用的那部分**：框架块（含通用行为、风格、格式、场景、状态与病娇执念滤镜）。
**NSFW 相关的规范与技能一律不提供，由使用者自己写**（见文末清单）。

## 怎么用

复制到 AstrBot 的技能树（**已存在就先备份，别直接覆盖**）：

```powershell
# 以 Windows 为例，<AstrBot> 换成你的安装目录
$src = "<AstrBot>\data\plugins\astrbot_plugin_chatcore_neo\skills_template"
$dst = "<AstrBot>\data\skills"

Copy-Item "$src\_pfm_framework" $dst -Recurse -Force      # 框架块（必须）
```

复制完在管理页「人格诊断」或 `/cc 人格 检查` 里确认框架块已被读到（提示词预览里能看到这些章节）。

## 这份模板里有什么

| 路径 | 内容 |
|---|---|
| `_pfm_framework/core.md` | 群聊角色纪律：身份识别、防暴露、特权用户 |
| `_pfm_framework/core_private.md` | 私聊角色纪律：相处底线、工具与核实 |
| `_pfm_framework/style.md`、`style_common.md`、`style_narrative.md` | 说话风格（聊天 / 剧情 / 共用） |
| `_pfm_framework/understand.md` | 输入理解与判定 |
| `_pfm_framework/format/plain.md` | 日常纯信息格式（不换行、不用括号） |
| `_pfm_framework/format/narrative.md`、`narrative_group.md`、`common.md` | 剧情向格式：括号怎么写、群聊剧情、共用 |
| `_pfm_framework/scene/private.md`、`private_phone.md`、`group.md`、`group_narrative.md` | 私聊 / 私聊电话 / 群聊 / 群聊剧情四种场景 |
| `_pfm_framework/state/common.md` | 【当前状态】块怎么用 |
| `_pfm_framework/yandere.md` | 病娇执念模式（`/yandere`）共享折射滤镜（仅对特权用户 Tier 1 生效） |

> 分段由插件自己负责（`core/stream.py` / `core/output.py` 按标点与长度切），**不需要任何分段标记，
> 也不需要额外的「私信格式」技能**。私信想输出长一点，直接在人格或 `scene/private.md` 里写就行。

## 没有提供、需要你自己写的

要跑成人向内容，下面这些需要自建（**文件名/目录名必须一致**，插件按名字读取）：

| 需要自建 | 说明 |
|---|---|
| `_pfm_framework/nsfw/gate.md` | 日常对话下的轻量 NSFW 守卫（可选；缺失时自动回退全量规范） |
| `_pfm_framework/nsfw/core_private.md` | 括号版核心规范（私聊） |
| `_pfm_framework/nsfw/core_nobracket.md` | 非括号版核心规范 |
| `_pfm_framework/nsfw/policy_private.md` | 私聊策略补充 |
| `_pfm_framework/nsfw/policy_nobracket.md` | 非括号版策略补充 |
| `_pfm_framework/nsfw/policy_group.md` | 群聊尺度收窄 |
| `func_nsfw_plot/SKILL.md` | 成人剧情的导演脚本（配合插件工具 `nsfw_plot_start`） |
| `func_auto_sex/SKILL.md` | 场景推进策略（可选） |
| `func_sex_in_group/SKILL.md` | 群聊里的色情话题处理策略（可选） |
| `_worlds/<world>/` | 世界观卡，按人格的 `world` 取用 |

`_NSFW_TABLE`（`core/persona/render.py`）按 括号/非括号 × 私聊/群聊 决定加载哪两个文件，
**缺文件就等于该段规范为空**：SFW 场景不受影响，成人向场景会明显跑偏。

> 自己写的时候：用「必须 / 不要」的祈使句比形容词遵守率高；和 `format/`、`scene/` 的分工要明确，
> 重复的内容两处都得改。写完在人格诊断里看一遍装配出来的提示词。
