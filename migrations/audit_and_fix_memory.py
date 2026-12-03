# -*- coding: utf-8 -*-
"""批量质检与修复长期记忆（Stage 1 规则预筛+LLM 质检 → Stage 2 分流重写 → 可选写库）。

设计要点
--------
1. **默认干跑（只读不写库）**：产出 JSON 报告与可读 Markdown 对比预览，
   确认无误后再用 `--apply-from <report.json>` 或 `--apply` 落盘；
2. **Stage 1（质检）**：
   - 先做零成本本地预筛：`is_degraded_atom()` 直接归入 `reconsolidate`，
     其余用正则标出疑似项（非引号内「你」、生硬「对方」、Tier 1 的 QQ 昵称、协议标记）
     作为线索提示给质检模型；
   - 按 batch 送给模型（默认 `强强/deepseek-v4.1-flash`），附带每条记忆的
     `persona_name`、`tier_role`（如「管理员」「开拓者」「法厄同」）、
     `has_tier1` 及该条目中 Tier 1 用过的 QQ 昵称，避免把普通群友误改、也避免漏判；
3. **Stage 2（分流重写）**：
   - `reconsolidate`（降级原文记录）：清洗协议标记并将 Tier 1 发言前缀换成
     `tier_role` 后，按修复后的 `summarizer.SYSTEM` + 角色名 + `tier_role` 完整重总结；
   - `rewrite_style`（称呼/人称写歪但事实完整的记录）：小批（默认 4 条/批）**保真改写**
     `summary` 与 `key_facts`，只修正人称/称呼与标记，不丢失原有细节与 `topics`/`kind`/`importance`；
   - 本地硬校验（检查是否仍残留 `对方` / 非引号 `你` / Tier 1 昵称 / 丢事实），不通过自动单条重试一次；
4. **写库安全**：
   - `--apply` / `--apply-from` 先整库备份 `memory.db` + `graph.db`（含 `-wal`/`-shm`）；
   - 同步重算 `BAAI_embedding` 向量并删旧重建图谱节点/边/条目向量；
   - 写库后请重启 AstrBot 或重载 `astrbot_plugin_chatcore_neo` 插件使内存缓存同步。

用法示例
--------
    # 1. 对 Banyan 实例的 ADOFAI_Banyan 会话做干跑质检 + 生成重写预览
    python migrations/audit_and_fix_memory.py --inst Banyan --umo ADOFAI_Banyan

    # 2. 按预览 JSON 真正写库（会先备份）
    python migrations/audit_and_fix_memory.py --inst Banyan --apply-from _scratch/memory_audit_Banyan.json
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.graph import GraphStore  # noqa: E402
from core.graph.extract import extract_into  # noqa: E402
from core.memory.service import is_degraded_atom  # noqa: E402
from core.memory.store import MemoryStore, to_f32  # noqa: E402
from core.memory.summarizer import (SYSTEM as SUMMARIZER_SYSTEM,  # noqa: E402
                                    clean_chat_markers, parse_consolidation)
from core.paths import DATA_DIR, PERSONAS_DIR  # noqa: E402
from core.persona import PersonaService  # noqa: E402

ROOT = DATA_DIR.parent if DATA_DIR.name == "data" else DATA_DIR
REPO_ROOT = ROOT.parent.parent if ROOT.name == ".new_env" else ROOT
INSTANCES_DIR = DATA_DIR / "plugin_data" / "chatcore_neo" / "instances"
CMD_CONFIG = DATA_DIR / "cmd_config.json"

DEFAULT_MODEL = "强强/deepseek-v4.1-flash"
EMBED_MODEL_ID = "BAAI_embedding"

_QUOTED_RE = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|'[^']*'|\"[^\"]*\"")
_MARKER_RE = re.compile(r"\[\[(?:reply|at):[^\]]*\]\]")
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


# ---------------------------------------------------------------- HTTP / 配置
def load_cmd_config() -> dict:
    return json.loads(CMD_CONFIG.read_text(encoding="utf-8-sig"))


def _chat_endpoint(cfg: dict, model_id: str) -> tuple[str, str, str]:
    prov = next((p for p in (cfg.get("provider") or [])
                 if p.get("id") == model_id), None)
    if prov is None:
        ids = [p.get("id") for p in (cfg.get("provider") or [])]
        raise SystemExit(f"找不到模型 {model_id!r}；可选：{ids}")
    src = next((s for s in (cfg.get("provider_sources") or [])
                if s.get("id") == prov.get("provider_source_id")), None)
    if src is None:
        raise SystemExit(f"找不到源 {prov.get('provider_source_id')!r}")
    return (str(src.get("api_base") or "").rstrip("/"),
            (src.get("key") or [""])[0],
            str(prov.get("model") or ""))


def _embed_endpoint(cfg: dict) -> tuple[str, str, str]:
    prov = next((p for p in (cfg.get("provider") or [])
                 if p.get("id") == EMBED_MODEL_ID), None)
    if prov is None:
        raise SystemExit(f"找不到 embedding provider {EMBED_MODEL_ID!r}")
    return (str(prov.get("embedding_api_base") or "").rstrip("/"),
            str(prov.get("embedding_api_key") or ""),
            str(prov.get("embedding_model") or ""))


def _post(url: str, key: str, body: dict, timeout: int = 120) -> dict:
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.URLError as e:
        if "unknown url type: https" not in str(e):
            raise
        # 沙箱内 Python _ssl 无法加载时，回退系统 curl.exe（走 Windows Schannel）
        with tempfile.NamedTemporaryFile(
                "wb", suffix=".json", delete=False) as tf_body, \
                tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", suffix=".cfg", delete=False) as tf_cfg:
            tf_body.write(payload)
            tf_body_path = tf_body.name
            tf_cfg.write(f'header = "Authorization: Bearer {key}"\n')
            tf_cfg.write('header = "Content-Type: application/json"\n')
            tf_cfg_path = tf_cfg.name
        try:
            cp = subprocess.run(
                ["curl.exe", "-sS", "-f", "--max-time", str(timeout),
                 "-K", tf_cfg_path, "-X", "POST",
                 "--data-binary", f"@{tf_body_path}", url],
                capture_output=True, timeout=timeout + 5)
            if cp.returncode != 0:
                err = cp.stderr.decode("utf-8", "replace")
                raise RuntimeError(f"curl({cp.returncode}): {err}")
            return json.loads(cp.stdout.decode("utf-8", "replace"))
        finally:
            for p in (tf_body_path, tf_cfg_path):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def chat_json(cfg: dict, model_id: str, system: str, user: str,
              *, max_tokens: int = 16384, retries: int = 2,
              reasoning_effort: str = "low") -> tuple[Any, str]:
    base, key, model = _chat_endpoint(cfg, model_id)
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    last_raw = ""
    for attempt in range(retries + 1):
        try:
            data = _post(f"{base}/chat/completions", key, body, timeout=120)
            choice = (data.get("choices") or [{}])[0]
            raw = ((choice.get("message") or {}).get("content") or "").strip()
            last_raw = raw
            parsed = _parse_json_any(raw)
            if parsed is not None:
                return parsed, raw
        except Exception as e:
            last_raw = f"ERR: {e!r}"
        time.sleep(0.8 * (attempt + 1))
    return None, last_raw


def _parse_json_any(raw: str) -> Any:
    txt = (raw or "").strip()
    if not txt:
        return None
    for cand in (txt,):
        try:
            return json.loads(cand)
        except Exception:
            pass
    m = _FENCE_RE.search(txt)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except Exception:
            pass
    # 尝试抽取最外层 {...} 或 [...]
    for open_c, close_c in (("{", "}"), ("[", "]")):
        i, j = txt.find(open_c), txt.rfind(close_c)
        if 0 <= i < j:
            try:
                return json.loads(txt[i:j + 1])
            except Exception:
                pass
    return None


def embed_text(text: str, cfg: dict) -> list[float]:
    vecs = embed_texts([text], cfg)
    return vecs[0] if vecs else []


def embed_texts(texts: list[str], cfg: dict) -> list[list[float]]:
    if not texts:
        return []
    base, key, model = _embed_endpoint(cfg)
    data = _post(f"{base}/embeddings", key,
                 {"model": model, "input": texts}, timeout=60)
    items = sorted((data.get("data") or []), key=lambda x: int(x.get("index", 0)))
    return [[float(v) for v in (it.get("embedding") or [])] for it in items]


# ---------------------------------------------------------------- 人格与预筛
def load_persona_meta() -> dict[str, dict[str, str]]:
    svc = PersonaService(PERSONAS_DIR)
    out: dict[str, dict[str, str]] = {}
    for d in svc.all():
        desc = str((d.skill_frontmatter or {}).get("description") or "").strip()
        out[d.id] = {
            "id": d.id,
            "display_name": d.display_name or d.id,
            "world_role": d.world_role or "",
            "description": desc[:220],
            "skill_excerpt": (d.skill_body or "").strip()[:300],
        }
    return out


def strip_quotes(text: str) -> str:
    return _QUOTED_RE.sub("", text or "")


def collect_tier1_nicks(atoms: list[Any], priv_uid: str) -> set[str]:
    nicks: set[str] = set()
    if not priv_uid:
        return nicks
    for a in atoms:
        md = a.metadata or {}
        for p in (md.get("participant_identities") or []):
            if not isinstance(p, dict):
                continue
            ik = str(p.get("identity_key") or p.get("sender_id") or "").strip()
            dn = str(p.get("display_name") or "").strip()
            if ik == priv_uid and dn:
                nicks.add(dn)
    # 常见短别名兜底
    if any("翼龙" in n for n in nicks):
        nicks.add("翼龙")
    return nicks


def pre_screen(atom: Any, pmeta: dict[str, str], priv_uid: str,
               known_t1_nicks: set[str]) -> dict[str, Any]:
    md = atom.metadata or {}
    summary = str(md.get("summary") or "")
    facts = [str(f) for f in (md.get("key_facts") or []) if str(f).strip()]
    full_text = atom.text or ""

    pids_in_atom = []
    uids = {str(u) for u in (md.get("uids") or []) if str(u).strip()}
    t1_nicks_here: list[str] = []
    raw_names: set[str] = set()
    for p in (md.get("participant_identities") or []):
        if not isinstance(p, dict):
            continue
        ik = str(p.get("identity_key") or p.get("sender_id") or "").strip()
        dn = str(p.get("display_name") or "").strip()
        if ik:
            uids.add(ik)
        if dn:
            raw_names.add(dn)
            pids_in_atom.append(f"{dn}({ik})" if ik else dn)
        if priv_uid and ik == priv_uid and dn and dn not in t1_nicks_here:
            t1_nicks_here.append(dn)
    if not pids_in_atom:
        for x in (md.get("participants") or []):
            if x:
                raw_names.add(str(x).strip())
                pids_in_atom.append(str(x))

    role = pmeta.get("world_role") or ""
    has_tier1 = bool(
        (priv_uid and priv_uid in uids)
        or (raw_names & known_t1_nicks)
        or any(n and len(n) >= 2 and n != role and n in full_text for n in known_t1_nicks)
    )
    # 降级判据：先用 service.is_degraded_atom
    degraded = is_degraded_atom(atom)

    # 非引号内的嫌疑检查
    unquoted = strip_quotes(full_text)
    hints: list[str] = []
    if _MARKER_RE.search(full_text):
        hints.append("含[[reply/at]]协议标记")
    if "对方" in unquoted:
        hints.append("含「对方」")
    if "你" in unquoted:
        hints.append("非引号正文含「你」")
    if has_tier1:
        role = pmeta.get("world_role") or ""
        check_nicks = set(t1_nicks_here) | known_t1_nicks
        hit_nicks = [n for n in sorted(check_nicks, key=len, reverse=True)
                     if n and len(n) >= 2 and n != role and n in full_text]
        if hit_nicks:
            hints.append(f"含Tier1的QQ昵称:{hit_nicks[:3]}")
    if full_text and ("我" not in full_text[:120]):
        hints.append("开头未见第一人称「我」")

    return {
        "id": atom.id,
        "persona": atom.persona or "",
        "persona_name": pmeta.get("display_name") or atom.persona or "",
        "tier_role": pmeta.get("world_role") or "",
        "has_tier1": has_tier1,
        "t1_nicks_here": t1_nicks_here,
        "participants": pids_in_atom,
        "degraded": degraded,
        "hints": hints,
        "summary": summary,
        "key_facts": facts,
        "topics": list(md.get("topics") or []),
        "kind": atom.kind or "document",
        "importance": float(atom.importance or 0.5),
    }


# ---------------------------------------------------------------- Stage 1: 批量质检
AUDIT_SYSTEM = """你是「角色扮演长期记忆质检员」。
你会收到一批待检查的长期记忆条目，每条包含：
- `id`、`persona_name`（角色自己，「我」是谁）、`tier_role`（角色世界观里对 Tier 1 亲密用户的固定称谓，例如「管理员」「开拓者」「法厄同」「引航者」「主人」）
- `has_tier1`（该对话是否包含 Tier 1 用户）、`t1_nicks_here`（该条目里 Tier 1 使用过的 QQ 昵称）、`participants`、`hints`（本地初筛提示）
- `summary`、`key_facts`

请逐条严格审查是否违反以下记忆规范（只查规范问题，不挑文采）：
1. **禁止第二人称「你」**：记忆是「我」写给自己的回忆，叙述中不可用「你」指代说话对象（**注意：引号「…」或“…”里直接引用的对话原话中的「你」是正常的，不算违规**，如 `她问「你是不是墨魉」` 正常；但 `你在帝江号上说…` 违规）。
2. **禁止生硬代词「对方」**：叙述中不可把说话对象写成「对方」（如 `对方软绵绵喊我时` 违规）。
3. **禁止用 QQ 昵称替代 Tier 1 称谓**：当 `has_tier1=true` 且 `tier_role` 非空时，文中指代 Tier 1 应该写 `tier_role`（或自然衔接 `他/她`），不能写 `t1_nicks_here` 或其他 QQ 昵称（例如 `★Leaked.翼龙☆`、`希希你的芙`、`Leaked-翼龙`、`翼龙` 等）。**例外**：若 `has_tier1=false`（纯普通群友聊天），保留普通群友的名字是正确的，不能改称 `tier_role`！若角色在吐槽/提到"账号名本身"（极少见），仅当确实在指代人时判违规。
4. **必须包含完整量化结构，不能是原始聊天记录或含协议标记**：若仍是 `谁：…\\nbot：…` 的聊天记录，或含 `[[reply:...]]` / `[[at:...]]`，判为违规。
5. **必须为第一人称「我」的自述视角**：不能把「我」写成第三人称旁白，也不能把角色自己当成 `tier_role`。

输出严格 JSON（不要代码块和多余解释）：
{
  "results": [
    {
      "id": "条目id",
      "fix": true或false,
      "mode": "none" 或 "rewrite_style" 或 "reconsolidate",
      "reason": "简短原因；合规时写空串"
    }
  ]
}
说明：只有原本仍是未总结的原始聊天记录或结构严重损坏时才用 `reconsolidate`；其余人称/称呼/协议标记问题一律用 `rewrite_style`（保真改写，不丢细节）。"""


def audit_batch(cfg: dict, model_id: str, items: list[dict]) -> dict[str, dict]:
    payload = [
        {
            "id": x["id"],
            "persona_name": x["persona_name"],
            "tier_role": x["tier_role"],
            "has_tier1": x["has_tier1"],
            "t1_nicks_here": x["t1_nicks_here"],
            "participants": x["participants"],
            "hints": x["hints"],
            "summary": x["summary"],
            "key_facts": x["key_facts"],
        }
        for x in items
    ]
    user = ("请审查以下记忆条目，按规定输出 JSON（务必覆盖每一条 id，不要遗漏）：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2))
    parsed, raw = chat_json(cfg, model_id, AUDIT_SYSTEM, user,
                          max_tokens=16384, reasoning_effort="low")
    out: dict[str, dict] = {}
    rows = []
    if isinstance(parsed, dict):
        rows = parsed.get("results") or []
    elif isinstance(parsed, list):
        rows = parsed
    for r in rows:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "").strip()
        if not rid:
            continue
        fix = bool(r.get("fix"))
        mode = str(r.get("mode") or ("rewrite_style" if fix else "none")).strip()
        if mode not in ("none", "rewrite_style", "reconsolidate"):
            mode = "rewrite_style" if fix else "none"
        if not fix:
            mode = "none"
        out[rid] = {
            "fix": fix,
            "mode": mode,
            "reason": str(r.get("reason") or "").strip(),
        }
    return out


# ---------------------------------------------------------------- Stage 2: 分流重写
REWRITE_STYLE_SYSTEM = """你是「角色扮演记忆保真校对器」。
给定若干条已有长期记忆（每条已包含完整事件、情绪与事实细节），它们存在称呼、人称或标记瑕疵。
你的任务是**保真改写**每条记忆的 `summary` 和 `key_facts`：

必须修正的问题：
1. 把记忆叙述里的第二人称「你」或生硬的「对方」改成该条目对应的正确对象称呼（`has_tier1=true` 时指代 Tier 1 用 `tier_role` 如「管理员」「开拓者」「法厄同」等，上下文明确后可自然用「他/她」；普通群友用其具体名字）。**引号「…」/“…”里的原话引语保持原样，不要瞎改**。
2. 把叙述中把 Tier 1 叫成 QQ 昵称（如 `★Leaked.翼龙☆`、`希希你的芙`、`Leaked-翼龙`、`翼龙` 等）的地方改成 `tier_role`（仅当指代 Tier 1 且 `has_tier1=true` 时；普通群友保留其名字）。
3. 若出现 `[[reply:...]]` / `[[at:...]]` 标记，直接剔除。
4. 保证通篇站在「我」（`persona_name` 本人）的第一人称回忆口吻；若原句把角色自己误写成了 `tier_role`，一并纠回「我」。

**保真硬要求（极其重要）**：
- **严禁删减或概括丢失原有剧情细节、情绪、时间地点与关键事实**！
- `key_facts` 尽量与输入保持逐条一一对应（条数一致，每条只修人称/称呼/标记与语句顺畅度）。
- `topics`、`kind`、`importance` 保持不变（如原样保留或只去掉明显错别词），不要编造记录外的信息。

输出严格 JSON（不要代码块和多余解释）：
{
  "items": [
    {
      "id": "原条目id",
      "summary": "改写后的summary",
      "key_facts": ["改写后的fact1", "改写后的fact2"]
    }
  ]
}"""


def rewrite_style_batch(cfg: dict, model_id: str,
                        items: list[dict]) -> dict[str, dict]:
    payload = [
        {
            "id": x["id"],
            "persona_name": x["persona_name"],
            "tier_role": x["tier_role"],
            "has_tier1": x["has_tier1"],
            "t1_nicks_here": x["t1_nicks_here"],
            "participants": x["participants"],
            "issue_reason": x.get("reason") or ", ".join(x.get("hints") or []),
            "summary": x["summary"],
            "key_facts": x["key_facts"],
        }
        for x in items
    ]
    user = ("请按规范保真改写以下记忆条目（输出 JSON，必须覆盖每个 id）：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2))
    parsed, _ = chat_json(cfg, model_id, REWRITE_STYLE_SYSTEM, user,
                          max_tokens=16384, reasoning_effort="low")
    out: dict[str, dict] = {}
    rows = []
    if isinstance(parsed, dict):
        rows = parsed.get("items") or parsed.get("results") or []
    elif isinstance(parsed, list):
        rows = parsed
    for r in rows:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "").strip()
        summary = str(r.get("summary") or "").strip()
        facts = [str(f).strip() for f in (r.get("key_facts") or [])
                 if str(f).strip()]
        if rid and summary:
            out[rid] = {"summary": summary, "key_facts": facts}
    return out


def validate_rewritten(item: dict, new_sum: str, new_facts: list[str],
                       known_t1_nicks: set[str]) -> list[str]:
    """本地硬校验重写产物是否仍违反规范。"""
    problems: list[str] = []
    combined = new_sum + "\n" + "\n".join(new_facts)
    unquoted = strip_quotes(combined)
    if _MARKER_RE.search(combined):
        problems.append("仍含协议标记")
    if "对方" in unquoted:
        problems.append("仍含「对方」")
    if "你" in unquoted:
        problems.append("非引号正文仍含「你」")
    if item.get("has_tier1") and item.get("tier_role"):
        role = item["tier_role"]
        check_nicks = set(item.get("t1_nicks_here") or ()) | known_t1_nicks
        for n in sorted(check_nicks, key=len, reverse=True):
            if n and len(n) >= 2 and n != role and n in combined:
                problems.append(f"仍含Tier1昵称「{n}」")
                break
    old_n = len(item.get("key_facts") or [])
    if old_n >= 3 and len(new_facts) < max(1, old_n - 1):
        problems.append(f"facts数量骤减({old_n}->{len(new_facts)})")
    return problems


def reconsolidate_one(cfg: dict, model_id: str, atom: Any,
                      item: dict, pmeta: dict[str, str],
                      known_t1_nicks: set[str]) -> dict | None:
    md = atom.metadata or {}
    src = str(md.get("degraded_source") or atom.text or "").strip()
    src = clean_chat_markers(src)
    if not src:
        return None
    role = item.get("tier_role") or ""
    if item.get("has_tier1") and role:
        for n in sorted(set(item.get("t1_nicks_here") or ()) | known_t1_nicks,
                        key=len, reverse=True):
            if n and n != role:
                src = re.sub(rf"(?m)^(?P<pfx>(?:-\s+)?){re.escape(n)}\s*[：:]",
                             rf"\g<pfx>{role}：", src)

    pname = pmeta.get("display_name") or item.get("persona_name") or ""
    parts = [f"你扮演的角色是「{pname}」"]
    if pmeta.get("description"):
        parts.append(f"角色定位：{pmeta['description']}")
    if pmeta.get("skill_excerpt"):
        parts.append("角色人设摘录（帮助把握口吻）：\n" + pmeta["skill_excerpt"])
    user = "\n".join(parts) + "\n\n"
    if role:
        user += (
            f"对话对象称呼约定：「{role}」是你在当前世界观中对这位核心对话对象（特权用户）的固定称呼"
            f"（注意：「{role}」是对方的称谓，不是你自己的身份，也不是群管理职位）。\n"
            f"记录中标为「{role}：」的发言来自他/她；在 summary 与 key_facts 中提到他/她时"
            f"必须直接称呼「{role}」（同一句或上下文指代已明确后可用「他/她」），"
            "严禁写成第二人称「你」、生硬的「对方」或 QQ 昵称。\n\n"
        )
    user += f"【对话记录】\n{src[:10000]}\n\n请输出 JSON 对象："
    _, raw = chat_json(cfg, model_id, SUMMARIZER_SYSTEM, user,
                       max_tokens=8192, reasoning_effort="low")
    got = parse_consolidation(raw)
    return got


# ---------------------------------------------------------------- 写库
def _backup(mem_dir: Path) -> list[Path]:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = []
    for name in ("memory.db", "graph.db"):
        src = mem_dir / name
        if not src.is_file():
            continue
        for suffix in ("", "-wal", "-shm"):
            s = Path(str(src) + suffix)
            if s.is_file():
                d = Path(str(src.with_name(f"{name}.bak-audit-{stamp}")) + suffix)
                shutil.copy2(s, d)
                out.append(d)
    return out


def apply_changes(inst: str, changes: list[dict], cfg: dict,
                  *, skip_graph: bool = False) -> dict:
    mem_dir = INSTANCES_DIR / inst / "memory"
    inst_cfg_path = INSTANCES_DIR / inst / "config.json"
    inst_cfg = {}
    if inst_cfg_path.is_file():
        inst_cfg = json.loads(inst_cfg_path.read_text(encoding="utf-8-sig"))

    backups = _backup(mem_dir)
    print("已备份：", ", ".join(p.name for p in backups))

    store = MemoryStore(root=mem_dir)
    graph = GraphStore(mem_dir / "graph.db")
    ok = failed = g_drop = g_new = 0

    by_umo: dict[str, list[dict]] = {}
    for ch in changes:
        by_umo.setdefault(ch["umo"], []).append(ch)

    for umo, chs in by_umo.items():
        atom_map = {a.id: a for a in store.load(umo)}
        for ch in chs:
            atom = atom_map.get(ch["id"])
            if atom is None:
                failed += 1
                print(f"  ✗ 找不到 atom {ch['id']}")
                continue
            new_sum = ch["new_summary"].strip()
            new_facts = [f.strip() for f in (ch.get("new_key_facts") or []) if f.strip()]
            doc = new_sum + ("\n" + "\n".join(f"- {f}" for f in new_facts) if new_facts else "")
            try:
                vec = embed_text(doc, cfg)
            except Exception as e:
                print(f"  ✗ embed 异常 {atom.id}: {e!r}")
                failed += 1
                continue
            if not vec:
                print(f"  ✗ embed 返回空 {atom.id}")
                failed += 1
                continue

            md = dict(atom.metadata or {})
            md["summary"] = new_sum
            md["canonical_summary"] = new_sum
            md["key_facts"] = new_facts
            if ch.get("new_topics") is not None:
                md["topics"] = list(ch["new_topics"])[:6]
            if ch.get("new_kind"):
                atom.kind = ch["new_kind"]
                md["kind"] = ch["new_kind"]
            if ch.get("new_importance") is not None:
                atom.importance = float(ch["new_importance"])
                md["importance"] = float(ch["new_importance"])
            md["degraded"] = False
            md.pop("degraded_source", None)
            md["audited_at"] = time.time()
            md["audit_mode"] = ch["mode"]

            atom.text = doc
            atom.vec = to_f32(vec)
            atom.metadata = md
            store.touch(umo, atom)
            store.save(umo)

            if not skip_graph:
                mid = md.get("source_memory_id")
                if mid:
                    try:
                        g_drop += int(graph.forget_memory(int(mid)) or 0)
                    except Exception:
                        pass
                    try:
                        g = extract_into(graph, int(mid), doc, md, inst_cfg)
                        g_new += len(g.entries)
                        cap = int(inst_cfg.get("graph_max_embed_per_memory", 12) or 12)
                        targets_g = g.entries[:cap]
                        vectored = []
                        if targets_g:
                            try:
                                vecs = embed_texts([en.content for en in targets_g], cfg)
                            except Exception:
                                vecs = []
                            for entry, ev in zip(targets_g, vecs):
                                if ev:
                                    entry.vec = ev
                                    vectored.append(entry)
                        if vectored:
                            graph.save_entries(vectored)
                    except Exception as e:
                        print(f"  ⚠ 图谱重建失败 {atom.id}: {e!r}")
                    graph.save()
            ok += 1
            print(f"  ✓ [{ok}/{len(changes)}] {atom.id} ({ch['mode']})")
    store.save_all()
    graph.save()
    return {"ok": ok, "failed": failed, "graph_dropped": g_drop, "graph_new": g_new}


# ---------------------------------------------------------------- 主流程
def write_preview_md(path: Path, inst: str, umo: str, total: int,
                     changes: list[dict], audit_rows: list[dict]) -> None:
    lines = [
        f"# 记忆质检与重写预览（{inst} / {umo or '全部会话'}）",
        "",
        f"- 扫描总数：{total}",
        f"- 检出需修改：{len(changes)}（其中 `reconsolidate` {sum(1 for c in changes if c['mode']=='reconsolidate')} 条，`rewrite_style` {sum(1 for c in changes if c['mode']=='rewrite_style')} 条）",
        "",
        "---",
        "",
    ]
    for i, c in enumerate(changes, 1):
        lines.extend([
            f"## {i}. `#{c['id']}` · `{c['persona']}` ({c['persona_name']} / 称谓:{c['tier_role']}) · `{c['mode']}`",
            f"**问题**：{c['reason']}",
            "",
            "**改前**：",
            "```text",
            c["old_text"],
            "```",
            "",
            "**改后**：",
            "```text",
            c["new_text"],
            "```",
            "",
        ])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="分批质检并修复长期记忆")
    ap.add_argument("--inst", default="Banyan", help="实例名（默认 Banyan）")
    ap.add_argument("--umo", default="ADOFAI_Banyan", help="指定 UMO（空=该实例全部）")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"模型 id（默认 {DEFAULT_MODEL}）")
    ap.add_argument("--audit-batch", type=int, default=8, help="质检每批条数")
    ap.add_argument("--rewrite-batch", type=int, default=4, help="重写每批条数")
    ap.add_argument("--workers", type=int, default=4, help="并发线程数")
    ap.add_argument("--out", default="", help="输出报告 JSON 路径")
    ap.add_argument("--preview", default="", help="输出对比预览 Markdown 路径")
    ap.add_argument("--apply", action="store_true", help="干跑后直接写库")
    ap.add_argument("--apply-from", default="", help="直接读取已有报告 JSON 写库")
    ap.add_argument("--skip-graph", action="store_true", help="写库时不重建图谱")
    args = ap.parse_args(argv)

    cfg = load_cmd_config()

    if args.apply_from:
        rep = json.loads(Path(args.apply_from).read_text(encoding="utf-8"))
        changes = rep.get("changes") or []
        print(f"从 {args.apply_from} 读取 {len(changes)} 条修改，准备写库…")
        res = apply_changes(rep["inst"], changes, cfg, skip_graph=args.skip_graph)
        print("写库完成：", res)
        return 0

    mem_dir = INSTANCES_DIR / args.inst / "memory"
    db = mem_dir / "memory.db"
    if not db.is_file():
        raise SystemExit(f"找不到记忆库：{db}")
    inst_cfg_path = INSTANCES_DIR / args.inst / "config.json"
    inst_cfg = json.loads(inst_cfg_path.read_text(encoding="utf-8-sig")) if inst_cfg_path.is_file() else {}
    priv_uid = str(inst_cfg.get("privilege_uid") or "").strip()

    pmetas = load_persona_meta()
    store = MemoryStore(root=mem_dir)
    if args.umo:
        umos = [args.umo]
    else:
        umos = [r[0] for r in sqlite3.connect(str(db)).execute(
            "SELECT DISTINCT umo FROM atoms").fetchall()]

    all_records: list[tuple[str, Any]] = []
    for u in umos:
        for a in store.load(u):
            all_records.append((u, a))
    print(f"实例={args.inst}  会话={args.umo or 'ALL'}  共 {len(all_records)} 条记忆  特权UID={priv_uid}")

    known_t1_nicks = collect_tier1_nicks([a for _, a in all_records], priv_uid)
    known_t1_nicks.discard(args.inst)
    print(f"识别到 Tier 1 历史昵称：{sorted(known_t1_nicks)}")

    items: list[dict] = []
    atom_by_id: dict[str, tuple[str, Any]] = {}
    for u, a in all_records:
        pm = pmetas.get(a.persona or "", {"display_name": a.persona or "", "world_role": ""})
        it = pre_screen(a, pm, priv_uid, known_t1_nicks)
        it["umo"] = u
        items.append(it)
        atom_by_id[a.id] = (u, a)

    # Stage 1: 降级条目直接进入 reconsolidate，其余并发分批喂模型质检
    recon_items = [x for x in items if x["degraded"]]
    for x in recon_items:
        x["fix"] = True
        x["mode"] = "reconsolidate"
        x["reason"] = "降级未量化（原始聊天记录）"
    to_audit = [x for x in items if not x["degraded"]]

    workers = max(1, int(args.workers or 4))
    audit_chunks = [to_audit[i:i + args.audit_batch]
                    for i in range(0, len(to_audit), args.audit_batch)]
    print(f"\n[Stage 1] 降级直通 {len(recon_items)} 条；送模型质检 {len(to_audit)} 条（{len(audit_chunks)} 批，并发 {workers}）…")
    audit_map: dict[str, dict] = {}

    def _run_audit(bidx: int, chunk: list[dict]) -> tuple[int, list[dict], dict[str, dict]]:
        got = audit_batch(cfg, args.model, chunk)
        missing = [c for c in chunk if c["id"] not in got]
        if missing:
            got.update(audit_batch(cfg, args.model, missing))
        missing2 = [c for c in chunk if c["id"] not in got]
        for m in missing2:
            got.update(audit_batch(cfg, args.model, [m]))
        return bidx, chunk, got

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_run_audit, i + 1, ch) for i, ch in enumerate(audit_chunks)]
        for fut in as_completed(futs):
            bidx, chunk, got = fut.result()
            audit_map.update(got)
            flagged = sum(1 for c in chunk if (got.get(c["id"]) or {}).get("fix"))
            print(f"  质检批次 {bidx}/{len(audit_chunks)}: 检出 {flagged}/{len(chunk)}")

    rewrite_items: list[dict] = []
    for x in to_audit:
        res = audit_map.get(x["id"]) or {"fix": False, "mode": "none", "reason": "质检漏返"}
        if not res["fix"] and any(
            h in ("含「对方」", "含[[reply/at]]协议标记")
            or h.startswith("含Tier1的QQ昵称:")
            for h in x["hints"]
        ):
            res = {"fix": True, "mode": "rewrite_style", "reason": "本地硬规则命中(" + ",".join(x["hints"]) + ")"}
        x["fix"] = res["fix"]
        x["mode"] = res["mode"]
        x["reason"] = res["reason"]
        if res["fix"]:
            if res["mode"] == "reconsolidate":
                recon_items.append(x)
            else:
                rewrite_items.append(x)

    print(f"\n[Stage 1 完成] 需重构(reconsolidate)={len(recon_items)} 条，需保真改写(rewrite_style)={len(rewrite_items)} 条，合规={len(items) - len(recon_items) - len(rewrite_items)} 条")

    # Stage 2: 并发分流重写
    changes_by_id: dict[str, dict] = {}

    if recon_items:
        print(f"\n[Stage 2A] 完整重总结 {len(recon_items)} 条…")

        def _run_recon(x: dict) -> tuple[dict, dict | None]:
            umo, atom = atom_by_id[x["id"]]
            pm = pmetas.get(x["persona"], {"display_name": x["persona_name"], "world_role": x["tier_role"]})
            return x, reconsolidate_one(cfg, args.model, atom, x, pm, known_t1_nicks)

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for fut in as_completed([ex.submit(_run_recon, x) for x in recon_items]):
                x, got = fut.result()
                umo, atom = atom_by_id[x["id"]]
                if not got:
                    print(f"  ✗ 重总结失败 {x['id']}")
                    continue
                new_sum = got["summary"]
                new_facts = got["key_facts"]
                new_text = new_sum + ("\n" + "\n".join(f"- {f}" for f in new_facts) if new_facts else "")
                changes_by_id[x["id"]] = {
                    "id": x["id"],
                    "umo": umo,
                    "persona": x["persona"],
                    "persona_name": x["persona_name"],
                    "tier_role": x["tier_role"],
                    "mode": "reconsolidate",
                    "reason": x["reason"],
                    "old_text": atom.text,
                    "new_summary": new_sum,
                    "new_key_facts": new_facts,
                    "new_topics": got["topics"],
                    "new_kind": got["kind"],
                    "new_importance": got["importance"],
                    "new_text": new_text,
                }
                print(f"  ✓ 重总结 {x['id']} -> topics={got['topics']}")

    if rewrite_items:
        rw_chunks = [rewrite_items[i:i + args.rewrite_batch]
                     for i in range(0, len(rewrite_items), args.rewrite_batch)]
        print(f"\n[Stage 2B] 保真改写 {len(rewrite_items)} 条（{len(rw_chunks)} 批，每批 {args.rewrite_batch} 条，并发 {workers}）…")

        def _run_rw(bidx: int, chunk: list[dict]) -> tuple[int, list[dict]]:
            got_map = rewrite_style_batch(cfg, args.model, chunk)
            out_rows: list[dict] = []
            for x in chunk:
                umo, atom = atom_by_id[x["id"]]
                r = got_map.get(x["id"])
                probs = validate_rewritten(x, r["summary"], r["key_facts"], known_t1_nicks) if r else ["未返回"]
                if probs:
                    x_retry = dict(x)
                    x_retry["reason"] = f"{x['reason']}；上次改写仍不合格({','.join(probs)})，请务必逐条修正且保留全部key_facts"
                    r2 = rewrite_style_batch(cfg, args.model, [x_retry]).get(x["id"])
                    if r2:
                        probs2 = validate_rewritten(x, r2["summary"], r2["key_facts"], known_t1_nicks)
                        if len(probs2) <= len(probs):
                            r, probs = r2, probs2
                if not r:
                    print(f"  ✗ 改写失败 {x['id']}")
                    continue
                new_sum = r["summary"]
                new_facts = r["key_facts"]
                new_text = new_sum + ("\n" + "\n".join(f"- {f}" for f in new_facts) if new_facts else "")
                out_rows.append({
                    "id": x["id"],
                    "umo": umo,
                    "persona": x["persona"],
                    "persona_name": x["persona_name"],
                    "tier_role": x["tier_role"],
                    "mode": "rewrite_style",
                    "reason": x["reason"] + (f" [校验提示:{','.join(probs)}]" if probs else ""),
                    "old_text": atom.text,
                    "new_summary": new_sum,
                    "new_key_facts": new_facts,
                    "new_topics": None,
                    "new_kind": None,
                    "new_importance": None,
                    "new_text": new_text,
                })
            return bidx, out_rows

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_run_rw, i + 1, ch) for i, ch in enumerate(rw_chunks)]
            for fut in as_completed(futs):
                bidx, rows = fut.result()
                for row in rows:
                    changes_by_id[row["id"]] = row
                print(f"  改写批次 {bidx}/{len(rw_chunks)} 完成（{len(rows)} 条）")

    # 按原始顺序排列 changes
    changes = [changes_by_id[x["id"]] for x in items if x["id"] in changes_by_id]

    out_path = Path(args.out) if args.out else (REPO_ROOT / "_scratch" / f"memory_audit_{args.inst}.json")
    prev_path = Path(args.preview) if args.preview else (REPO_ROOT / "_scratch" / f"memory_audit_{args.inst}_preview.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report_obj = {
        "inst": args.inst,
        "umo": args.umo,
        "model": args.model,
        "total": len(items),
        "flagged": len(recon_items) + len(rewrite_items),
        "changes": changes,
        "audit": [{"id": x["id"], "persona": x["persona"], "fix": x["fix"],
                   "mode": x["mode"], "reason": x["reason"], "hints": x["hints"]}
                  for x in items],
    }
    out_path.write_text(json.dumps(report_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    write_preview_md(prev_path, args.inst, args.umo, len(items), changes, items)
    print(f"\n报告已写入：{out_path}")
    print(f"对比预览已写入：{prev_path}")

    if args.apply and changes:
        print("\n开始写库（--apply）…")
        res = apply_changes(args.inst, changes, cfg, skip_graph=args.skip_graph)
        print("写库完成：", res)
    elif not args.apply:
        print(f"\n[干跑完成] 未改数据库。检查预览后可执行：\n  python migrations/audit_and_fix_memory.py --apply-from \"{out_path}\"")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
