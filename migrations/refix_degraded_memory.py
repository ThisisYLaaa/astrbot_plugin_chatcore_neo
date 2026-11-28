# -*- coding: utf-8 -*-
"""把「降级固化」的记忆重新固化一遍（用指定模型，默认 `强强/cnbseek-flash`）。

问题
----
`core/memory/summarizer.py` 的固化链路一旦调不动模型（**上游 content filter
拒答**是最常见的一种：窗口里是露骨内容，总结模型直接回一句"我不能"），
`fallback_consolidation()` 会把**原文前 300 字当 summary**、把前几行原文
当 key_facts、topics 留空、kind 固定 `document`、importance 固定 0.4。
结果这类记忆：

* 召回时只能按"原文片段"相似度命中，没有主题/事实可走图路；
* 图谱里长出来的是 `Fact: ★某某：…\n bot：…` 这种**整段原文**的节点；
* 半衰期按 `document` 算，也不会进 preference/fact 那两类。

它们就是 WebUI 里看着"像一条没整理过的原文"的那批。

这个脚本做什么
--------------
对每条降级记忆，把它的正文重新交给总结模型跑一遍完整的固化提示词
（`summarizer.SYSTEM`，与线上同一条），拿到
`{summary, topics, key_facts, kind, importance}` 之后：

1. 重算向量（`BAAI/bge-m3`，与线上同模型同维度）；
2. 原地更新这条 atom（text / kind / importance / metadata，并写
   `degraded: false` + `refixed_at` / `refixed_model` 留痕）；
3. 删掉它旧的图谱条目（`forget_memory`），按新元数据重新投影一遍，
   新条目顺带补向量。

**不新增记忆、不删记忆、不动其它字段**（ts/hits/last_hit/uids/
participants/session_id/source_window 全部保留）。

怎么认出"降级"
--------------
三个条件同时成立（见 `is_degraded()`）：
  * `metadata.topics` 为空；
  * `metadata.key_facts` 非空，且几乎每条都以说话人前缀开头
    （`★xxx：` / `bot：` / `名字：`）—— 正常固化的 facts 是带感情的事实句；
  * `metadata.summary` 与 `key_facts[0]` 是同一段原文（降级时 summary 就是
    原文前 300 字）。
另外 `metadata.degraded` 为 true 的（新版本会显式记）也算。

用法
----
    # 干跑：只打印会改哪些、新摘要长什么样（默认全部，可用 --limit 限量）
    python migrations/refix_degraded_memory.py --limit 3

    # 真写库（先自动整库备份，再逐条写）
    python migrations/refix_degraded_memory.py --apply

    # 指定实例 / 指定条目 / 换模型
    python migrations/refix_degraded_memory.py --inst Banyan --apply
    python migrations/refix_degraded_memory.py --ids <id1>,<id2> --apply
    python migrations/refix_degraded_memory.py --model "强强/deepseek-v4.1-flash"

    # 只重建 atom、不动图谱（排障用）
    python migrations/refix_degraded_memory.py --apply --skip-graph
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.memory.store import MemoryStore, to_f32  # noqa: E402
from core.memory.summarizer import SYSTEM, parse_consolidation  # noqa: E402
from core.graph import GraphStore  # noqa: E402
from core.graph.extract import extract_into  # noqa: E402
from core.paths import DATA_DIR  # noqa: E402

ROOT = DATA_DIR.parent if DATA_DIR.name == "data" else DATA_DIR
INSTANCES_DIR = DATA_DIR / "plugin_data" / "chatcore_neo" / "instances"
CMD_CONFIG = DATA_DIR / "cmd_config.json"

DEFAULT_MODEL = "强强/cnbseek-flash"
EMBED_MODEL_ID = "BAAI_embedding"     # 与线上 provider id 一致
MAX_INPUT = 4000
SLEEP = 0.4

# 说话人前缀：`★Leaked.翼龙☆：` / `bot：` / `桃子：`
_SPEAKER = re.compile(r"^(★[^：\n]{1,20}☆|bot|Bot|BOT|[^\s：:]{1,12})\s*[：:]")


# ---------------------------------------------------------------- 配置
def load_cmd_config() -> dict:
    return json.loads(CMD_CONFIG.read_text(encoding="utf-8-sig"))


def _chat_endpoint(cfg: dict, model_id: str) -> tuple[str, str, str]:
    """(api_base, key, model)。model_id 形如 `强强/cnbseek-flash`。"""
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
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def embed_text(text: str, cfg: dict) -> list[float]:
    base, key, model = _embed_endpoint(cfg)
    data = _post(f"{base}/embeddings", key,
                 {"model": model, "input": text}, timeout=60)
    items = data.get("data") or []
    if not items:
        return []
    vec = items[0].get("embedding") or []
    return [float(x) for x in vec]


# ---------------------------------------------------------------- 判定
def _speakerish(facts: list) -> int:
    n = 0
    for f in facts:
        s = str(f or "").strip()
        if s and _SPEAKER.match(s):
            n += 1
    return n


def is_degraded(meta: dict) -> bool:
    """见模块文档：topics 空 + facts 全是原文行 + summary 与首条 fact 同源。"""
    if not isinstance(meta, dict):
        return False
    if meta.get("degraded") is True:
        return True
    topics = meta.get("topics") or []
    facts = [str(f or "").strip() for f in (meta.get("key_facts") or [])
             if str(f or "").strip()]
    summary = str(meta.get("summary") or "").strip()
    if topics or not facts or not summary:
        return False
    if _speakerish(facts) < max(1, len(facts) - 1):
        return False
    head = facts[0].replace("\n", " ").strip()
    s_head = summary.replace("\n", " ").strip()
    # 降级时 summary 就是 facts[0] 的开头一段（300 字截断）
    return bool(head) and (s_head.startswith(head[:40])
                           or head.startswith(s_head[:40]))


# ---------------------------------------------------------------- 重固化
def refix_once(text: str, cfg: dict, model_id: str, persona_id: str,
               *, retries: int = 2) -> dict:
    """跑一次固化，返回 {ok, got, raw, error, finish_reason}。"""
    base, key, model = _chat_endpoint(cfg, model_id)
    user = ""
    if persona_id:
        user += f"你扮演的角色是「{persona_id}」。\n\n"
    user += (f"【对话记录】\n{text[:MAX_INPUT]}\n\n请输出 JSON 对象：")
    body = {"model": model,
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": user}],
            "temperature": 0, "max_tokens": 1500}
    last = {"ok": False, "got": None, "raw": "", "error": ""}
    for attempt in range(retries + 1):
        try:
            data = _post(f"{base}/chat/completions", key, body, timeout=180)
        except Exception as e:
            last = {"ok": False, "got": None, "raw": "",
                    "error": f"http: {e!r}"[:300]}
            time.sleep(1.5 * (attempt + 1))
            continue
        choice = (data.get("choices") or [{}])[0]
        out = ((choice.get("message") or {}).get("content") or "")
        fr = choice.get("finish_reason")
        got = parse_consolidation(out)
        if got:
            return {"ok": True, "got": got, "raw": out[:400],
                    "error": "", "finish_reason": fr}
        last = {"ok": False, "got": None, "raw": out[:400],
                "error": f"parse: finish_reason={fr}", "finish_reason": fr}
        time.sleep(1.0)
    return last


def build_meta(atom, got: dict, model_id: str) -> dict:
    """在**保留原字段**的基础上，换成新固化结果。"""
    md = dict(atom.metadata or {})
    summary = str(got.get("summary") or "").strip()
    facts = [str(f).strip() for f in (got.get("key_facts") or []) if str(f).strip()]
    topics = [str(t).strip() for t in (got.get("topics") or []) if str(t).strip()]
    md["summary"] = summary
    md["canonical_summary"] = summary
    md["topics"] = topics[:6]
    md["key_facts"] = facts[:8]
    md["kind"] = str(got.get("kind") or "document")
    md["importance"] = float(got.get("importance") or 0.4)
    md["degraded"] = False
    md["refixed_at"] = time.time()
    md["refixed_model"] = model_id
    md["last_access_time"] = md.get("last_access_time") or time.time()
    return md


def doc_of(meta: dict) -> str:
    """与 `MemoryService.consolidate()` 同口径的文档正文。"""
    summary = str(meta.get("summary") or "")
    facts = [str(f) for f in (meta.get("key_facts") or []) if str(f).strip()]
    return summary + ("\n" + "\n".join(f"- {f}" for f in facts) if facts else "")


# ---------------------------------------------------------------- 主流程
def instances(argv_inst: str) -> list[str]:
    if argv_inst:
        return [argv_inst]
    if not INSTANCES_DIR.is_dir():
        return []
    return sorted(p.name for p in INSTANCES_DIR.iterdir()
                  if (p / "memory" / "memory.db").is_file())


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
                d = Path(str(src.with_name(f"{name}.bak-refix-{stamp}")) + suffix)
                shutil.copy2(s, d)
                out.append(d)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="重新固化降级记忆")
    ap.add_argument("--inst", default="", help="只处理某个实例（默认全部）")
    ap.add_argument("--ids", default="", help="只处理这些 atom id（逗号分隔）")
    ap.add_argument("--force", action="store_true",
                    help="忽略「降级」判定，按 --ids / --limit 强制重固化（换模型重跑用）")
    ap.add_argument("--model", default="", help=f"固化模型（默认实例配置，回退 {DEFAULT_MODEL}）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理几条（0=全部）")
    ap.add_argument("--apply", action="store_true", help="真的写库（默认干跑）")
    ap.add_argument("--skip-graph", action="store_true", help="不重建图谱")
    ap.add_argument("--no-graph-vectors", action="store_true",
                    help="图条目不补向量（省 embedding 额度）")
    ap.add_argument("--out", default="", help="把逐条结果写成 JSON 文件")
    args = ap.parse_args(argv)

    cfg = load_cmd_config()
    only_ids = {x.strip() for x in args.ids.split(",") if x.strip()}
    report: list[dict] = []
    grand = {"seen": 0, "degraded": 0, "ok": 0, "failed": 0, "skipped": 0,
             "graph_dropped": 0, "graph_new": 0}

    for inst in instances(args.inst):
        mem_dir = INSTANCES_DIR / inst / "memory"
        db = mem_dir / "memory.db"
        if not db.is_file():
            continue
        inst_cfg_path = INSTANCES_DIR / inst / "config.json"
        inst_cfg = {}
        if inst_cfg_path.is_file():
            try:
                inst_cfg = json.loads(inst_cfg_path.read_text(encoding="utf-8-sig"))
            except Exception:
                inst_cfg = {}
        model_id = args.model or str(inst_cfg.get("memory_summary_model")
                                     or DEFAULT_MODEL)

        print(f"\n=== 实例 {inst}　模型 {model_id}　库 {db}")
        store = MemoryStore(root=mem_dir)
        graph = GraphStore(mem_dir / "graph.db")

        # 收集降级条目
        targets = []
        umos = [r[0] for r in sqlite3.connect(str(db)).execute(
            "SELECT DISTINCT umo FROM atoms").fetchall()]
        for umo in umos:
            for atom in store.load(umo):
                grand["seen"] += 1
                if only_ids and atom.id not in only_ids:
                    continue
                if not args.force and not is_degraded(atom.metadata or {}):
                    continue
                targets.append((umo, atom))
        grand["degraded"] += len(targets)
        print(f"  记忆 {grand['seen']} 条里，降级 {len(targets)} 条"
              + (f"（本轮只做前 {args.limit} 条）" if args.limit else ""))
        if args.limit:
            targets = targets[:args.limit]
        if not targets:
            continue

        backups = []
        if args.apply:
            backups = _backup(mem_dir)
            print("  已备份：" + ", ".join(p.name for p in backups[:3])
                  + (f" 等 {len(backups)} 个文件" if len(backups) > 3 else ""))

        for n, (umo, atom) in enumerate(targets, 1):
            md = atom.metadata or {}
            pid = str(md.get("persona_id") or "")
            head = str(md.get("summary") or atom.text or "")[:60].replace("\n", " ")
            print(f"  [{n}/{len(targets)}] {atom.id} {umo}")
            print(f"      旧：{head}…")
            r = refix_once(atom.text, cfg, model_id, pid)
            item = {"inst": inst, "id": atom.id, "umo": umo, "ok": r["ok"],
                    "model": model_id, "error": r.get("error") or "",
                    "old": head}
            if not r["ok"]:
                grand["failed"] += 1
                print(f"      ✗ 失败：{item['error']}　原始输出：{r.get('raw','')[:80]!r}")
                report.append(item)
                time.sleep(SLEEP)
                continue

            meta = build_meta(atom, r["got"], model_id)
            doc = doc_of(meta)
            item.update({"new": str(meta.get("summary"))[:120],
                         "topics": meta.get("topics"),
                         "kind": meta.get("kind"),
                         "importance": meta.get("importance"),
                         "facts": len(meta.get("key_facts") or [])})
            print(f"      新：{item['new']}…")
            print(f"      topics={item['topics']} kind={item['kind']} "
                  f"imp={item['importance']} facts={item['facts']}")

            if args.apply:
                try:
                    vec = embed_text(doc, cfg)
                except Exception as e:
                    vec = []
                    item["embed_error"] = repr(e)[:200]
                if not vec:
                    grand["failed"] += 1
                    item["ok"] = False
                    item["error"] = "embedding 失败（不写库，避免正文与向量不一致）"
                    print("      ✗ " + item["error"])
                    report.append(item)
                    continue
                if len(vec) != len(atom.vec or []):
                    item["dim_change"] = f"{len(atom.vec or [])}→{len(vec)}"

                atom.text = doc
                atom.vec = to_f32(vec)
                atom.kind = str(meta.get("kind") or "document")
                atom.importance = float(meta.get("importance") or 0.4)
                atom.metadata = meta
                store.touch(umo, atom)
                store.save(umo)

                if not args.skip_graph:
                    mid = meta.get("source_memory_id")
                    if mid:
                        try:
                            grand["graph_dropped"] += int(
                                graph.forget_memory(int(mid)) or 0)
                        except Exception:
                            pass
                        try:
                            g = extract_into(graph, int(mid), doc, meta, inst_cfg)
                            grand["graph_new"] += len(g.entries)
                            if not args.no_graph_vectors and g.entries:
                                cap = int(inst_cfg.get("graph_max_embed_per_memory", 12) or 12)
                                vectored = []
                                for entry in g.entries[:cap]:
                                    try:
                                        ev = embed_text(entry.content, cfg)
                                    except Exception:
                                        ev = []
                                    if ev:
                                        entry.vec = ev
                                        vectored.append(entry)
                                    time.sleep(0.15)
                                if vectored:
                                    graph.save_entries(vectored)
                        except Exception as e:
                            item["graph_error"] = repr(e)[:200]
                        graph.save()
                print("      ✓ 已写入")
            grand["ok"] += 1
            report.append(item)
            time.sleep(SLEEP)

        store.save_all()
        graph.save()

    print("\n================ 汇总 ================")
    print(f"  扫描 {grand['seen']} 条 / 降级 {grand['degraded']} 条 / "
          f"成功 {grand['ok']} / 失败 {grand['failed']}")
    if args.apply:
        print(f"  图谱：删旧条目 {grand['graph_dropped']}，新建 {grand['graph_new']}")
        print("  提示：重启插件（或等它下次 flush）后 WebUI 里的记忆列表即为新内容。")
    else:
        print("  [干跑] 没有写库。确认无误后加 --apply。")

    if args.out:
        Path(args.out).write_text(
            json.dumps({"summary": grand, "items": report},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  报告已写：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
