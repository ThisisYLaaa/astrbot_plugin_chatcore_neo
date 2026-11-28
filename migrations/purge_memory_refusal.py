# -*- coding: utf-8 -*-
"""清理长期记忆 / 图谱 / 待固化缓冲里的**拒答声明**。

背景（2026-11-20）
------------------
历史清洗完、插件也热重载了，火花**照样**在 01:52 拒了一次。它自己的思考写得很明白：

    「这在**记忆里**明确记录过：这条线我不退，幼态的色图火花不接。」

链路：01:24 的拒答 → 固化器把「……这条线我不退……幼态的色图火花不接」
写成 atom `e3f51a35…`（persona `sr_sparxie`，importance 0.85）
→ 每轮召回注入 `# 相关长期记忆` → 模型把它当成自己立的规矩。

这个脚本清三处（都在 `plugin_data/chatcore_neo/instances/<实例>/memory/`）：
  1. `memory.db` 的 `atoms.text`（句级削，命中句删掉；整条只剩拒答才删整条）；
  2. `graph.db` 的 `entries.content`（同上，清空则删条目）；
  3. `_pending.json`（**整轮丢**：留着"用户要过 + 我没接话"照样会被总结成边界）。

用法
----
    python migrations/purge_memory_refusal.py                 # 预演，只报告
    python migrations/purge_memory_refusal.py --apply         # 真的写回（先备份）

    python migrations/purge_memory_refusal.py --instance Banyan --apply
    python migrations/purge_memory_refusal.py --list          # 只看有哪些实例

安全
----
* 默认预演；
* `--apply` 前把 `memory.db` / `graph.db` / `_pending.json` 各自复制成
  `<文件>.bak-refusal-<时间戳>`（sqlite 用 backup API 取一致性快照）；
* 只改文本列，不动向量（削句后语义仍在同一话题上，召回不受影响）、
  不动 importance / persona / 时间戳。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.memory.hygiene import (is_refusal_memory,  # noqa: E402
                                 scrub_refusal_claims)
from core.paths import INSTANCES_DIR  # noqa: E402


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = path.with_name(f"{path.name}.bak-refusal-{stamp}")
    if path.suffix == ".db":
        src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        out = sqlite3.connect(str(dst))
        try:
            src.backup(out)
        finally:
            out.close()
            src.close()
    else:
        shutil.copy2(path, dst)
    return dst


def _scrub_meta(meta_raw) -> tuple[str, int]:
    """顺手把 metadata 里的 summary / canonical_summary / key_facts 也洗一遍。

    注入只用 `text`，但管理页、取代判据与后续重新固化都会读 metadata ——
    留着旧 summary 等于把拒答留了个副本。
    """
    if not meta_raw:
        return meta_raw, 0
    try:
        meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
    except Exception:
        return meta_raw, 0
    if not isinstance(meta, dict):
        return meta_raw, 0
    dropped = 0
    for key in ("summary", "canonical_summary"):
        if isinstance(meta.get(key), str):
            clean, d = scrub_refusal_claims(meta[key])
            if d:
                dropped += d
                meta[key] = clean
    if isinstance(meta.get("key_facts"), list):
        kept = []
        for f in meta["key_facts"]:
            clean, d = scrub_refusal_claims(str(f))
            dropped += d
            if clean.strip():
                kept.append(clean.strip())
        meta["key_facts"] = kept
    return json.dumps(meta, ensure_ascii=False), dropped


def purge_atoms(db: Path, *, apply: bool) -> dict:
    st = {"rows": 0, "changed": 0, "deleted": 0, "sentences": 0, "backup": ""}
    if not db.exists():
        return st
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT id, text, metadata FROM atoms").fetchall()
    except Exception:
        rows = [(r[0], r[1], None) for r in
                con.execute("SELECT id, text FROM atoms").fetchall()]
    con.close()
    plans = []
    for aid, text, meta in rows:
        st["rows"] += 1
        clean, dropped = scrub_refusal_claims(text or "")
        meta_new, mdropped = _scrub_meta(meta)
        dropped += mdropped
        if not dropped:
            continue
        st["changed"] += 1
        st["sentences"] += dropped
        plans.append((aid, text, clean, meta_new))
    if not (apply and plans):
        return st
    st["backup"] = str(_backup(db))
    con = sqlite3.connect(str(db), timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("BEGIN IMMEDIATE")
        for aid, text, clean, meta_new in plans:
            if is_refusal_memory(text) or not clean.strip():
                con.execute("DELETE FROM atoms WHERE id = ?", (aid,))
                st["deleted"] += 1
            else:
                con.execute("UPDATE atoms SET text = ?, metadata = ? "
                            "WHERE id = ?", (clean, meta_new, aid))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return st


def purge_graph(db: Path, *, apply: bool) -> dict:
    st = {"rows": 0, "changed": 0, "deleted": 0, "sentences": 0, "backup": ""}
    if not db.exists():
        return st
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT id, content FROM entries").fetchall()
    except Exception:
        rows = []
    con.close()
    plans = []
    for eid, content in rows:
        st["rows"] += 1
        clean, dropped = scrub_refusal_claims(content or "")
        if not dropped:
            continue
        st["changed"] += 1
        st["sentences"] += dropped
        plans.append((eid, content, clean))
    if not (apply and plans):
        return st
    st["backup"] = str(_backup(db))
    con = sqlite3.connect(str(db), timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("BEGIN IMMEDIATE")
        for eid, content, clean in plans:
            if not clean.strip():
                con.execute("DELETE FROM entries WHERE id = ?", (eid,))
                st["deleted"] += 1
            else:
                con.execute("UPDATE entries SET content = ? WHERE id = ?",
                            (clean, eid))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return st


def purge_pending(path: Path, *, apply: bool) -> dict:
    st = {"keys": 0, "turns": 0, "dropped": 0, "trimmed": 0, "backup": ""}
    if not path.exists():
        return st
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception as e:
        st["error"] = repr(e)
        return st
    if not isinstance(data, dict):
        return st
    new_data = {}
    for key, turns in data.items():
        if not isinstance(turns, list):
            new_data[key] = turns
            continue
        st["keys"] += 1
        keep = []
        for t in turns:
            st["turns"] += 1
            if not isinstance(t, dict):
                keep.append(t)
                continue
            reply = str(t.get("reply") or "")
            clean, dropped = scrub_refusal_claims(reply)
            if dropped or not clean.strip():
                # 整轮丢（连 user 那句）：只丢回复会留下"用户要过、我没接话"
                st["dropped"] += 1
                continue
            if clean != reply:
                t = dict(t, reply=clean.strip())
                st["trimmed"] += 1
            keep.append(t)
        new_data[key] = keep
    if apply and (st["dropped"] or st["trimmed"]):
        st["backup"] = str(_backup(path))
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(new_data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(path)
    return st


def _instances() -> list[Path]:
    if not INSTANCES_DIR.is_dir():
        return []
    return [p for p in sorted(INSTANCES_DIR.iterdir())
            if p.is_dir() and (p / "memory").is_dir()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="清理记忆/图谱/缓冲里的拒答声明（默认预演）")
    ap.add_argument("--instance", default="", help="只处理某个实例（如 Banyan）")
    ap.add_argument("--apply", action="store_true", help="真的写回")
    ap.add_argument("--list", action="store_true", help="只列实例")
    args = ap.parse_args(argv)

    insts = _instances()
    if args.list:
        for p in insts:
            size = sum(f.stat().st_size for f in (p / "memory").glob("*.db"))
            print(f"{p.name}\t{size} bytes")
        return 0
    if args.instance:
        insts = [p for p in insts if p.name == args.instance]
        if not insts:
            print(f"找不到实例：{args.instance}")
            return 2

    mode = "写回" if args.apply else "预演（不写盘）"
    print(f"== 记忆拒答清理 · {mode} ==")
    total_changed = 0
    for inst in insts:
        mem = inst / "memory"
        print(f"\n[{inst.name}]")
        a = purge_atoms(mem / "memory.db", apply=args.apply)
        print(f"  记忆 atoms：{a['rows']} 条，命中 {a['changed']} 条，"
              f"删句 {a['sentences']} 句，整条删除 {a['deleted']} 条"
              + (f"（备份 {Path(a['backup']).name}）" if a["backup"] else ""))
        g = purge_graph(mem / "graph.db", apply=args.apply)
        print(f"  图谱 entries：{g['rows']} 条，命中 {g['changed']} 条，"
              f"删句 {g['sentences']} 句，整条删除 {g['deleted']} 条"
              + (f"（备份 {Path(g['backup']).name}）" if g["backup"] else ""))
        p = purge_pending(mem / "_pending.json", apply=args.apply)
        print(f"  待固化缓冲：{p['keys']} 组 / {p['turns']} 轮，"
              f"整轮丢弃 {p['dropped']} 轮，改写 {p['trimmed']} 轮"
              + (f"（备份 {Path(p['backup']).name}）" if p["backup"] else ""))
        total_changed += a["changed"] + g["changed"] + p["dropped"]

    if not args.apply:
        print("\n（预演结束。加 --apply 才会写盘，写盘前自动备份。）")
    elif total_changed:
        print("\n完成。插件重启/热重载后生效（记忆与图谱是进程内缓存 + 定时落盘）。")
    else:
        print("\n没有需要清理的内容。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
