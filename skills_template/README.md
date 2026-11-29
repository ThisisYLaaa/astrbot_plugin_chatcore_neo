# skills_template —— 配套技能与框架规范（可选模板）

ChatCore Neo 的**人格提示词装配**依赖 AstrBot 的技能树 `<data>/skills/`：

- `_pfm_framework/`：所有人格共用的框架块（纪律、说话风格、格式、场景、状态标注、露骨内容规范）；
- `func_*`：单个人格/场景才会读到的技能（剧情导演、群聊尺度、私信格式…）；
- `_worlds/`：世界观卡（人格按 `world` 取用）。

这些东西**因人格而异**，不是插件代码的一部分，所以没有打进插件本体、也不会在安装时自动启用。
本目录只是把「目录结构 + 可直接用的通用部分」给你，剩下需要你自己写。

## 怎么用

把需要的目录复制到 AstrBot 的技能树（**已存在就先备份，别直接覆盖**）：

```powershell
# 以 Windows 为例，<AstrBot> 换成你的安装目录
$src = "<AstrBot>\data\plugins\astrbot_plugin_chatcore_neo\skills_template"
$dst = "<AstrBot>\data\skills"

Copy-Item "$src\_pfm_framework" $dst -Recurse -Force     # 框架块（必须）
Copy-Item "$src\func_private_msg_format" $dst -Recurse   # 按需
Copy-Item "$src\func_auto_sex" $dst -Recurse             # 按需
Copy-Item "$src\func_sex_in_group" $dst -Recurse         # 按需
```

复制完在管理页「人格诊断」或 `/cc 人格 检查` 里确认框架块已被读到（提示词预览里能看到这些章节）。

## 这份模板里有什么

| 路径 | 状态 | 说明 |
|---|---|---|
| `_pfm_framework/core.md` | ✅ 完整 | 角色纪律：身份识别、防暴露、特权用户 |
| `_pfm_framework/style*.md`、`understand.md` | ✅ 完整 | 说话风格、理解与判定 |
| `_pfm_framework/format/*` | ✅ 完整 | 纯信息 / 剧情向 / 群聊格式，括号怎么写 |
| `_pfm_framework/scene/*` | ✅ 完整 | 私聊、私聊电话、群聊、群聊剧情四种场景 |
| `_pfm_framework/state/common.md` | ✅ 完整 | 【当前状态】块怎么用 |
| `_pfm_framework/nsfw/*.md`（5 个） | ⚠️ **空骨架** | 露骨内容规范，作者原版未随仓库发布，**必须自己写**，否则该段规范缺失 |
| `func_auto_sex/SKILL.md` | ✅ 完整 | 一轮把动作写深的推进策略（补充规范，不替代） |
| `func_sex_in_group/SKILL.md` | ✅ 完整 | 群聊里的色情话题处理策略（收窄尺度） |
| `func_private_msg_format/SKILL.md` | ✅ 完整 | 私信分段格式（`§n`） |
| `func_nsfw_plot/SKILL.md` | ⚠️ **空骨架** | 成人剧情的导演脚本，需要自备内容 |
| `func_token_ad/SKILL.md` | ⚠️ **空骨架** | 中转站广告，属于个人推广，按需自填或删掉 |
| `_worlds/` | ❌ 未提供 | 世界观卡涉及第三方作品设定，请按 `world` 自己准备 |

## 两条注意

1. **`_pfm_framework/` 是硬需求**：`core/persona/render.py` 直接按文件名读它，缺文件等于该章节为空，
   人格表现会明显跑偏。至少要 `core.md` + `style*.md` + `format/` + `scene/` + `state/`。
2. **别改文件名**：`nsfw/` 下 5 个文件的文件名与 `_NSFW_TABLE` 一一对应（括号/非括号 × 私聊/群聊），
   改名会导致装配时读不到。
