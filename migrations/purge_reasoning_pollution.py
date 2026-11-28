# -*- coding: utf-8 -*-
"""一次性清理：把「模型思考 + 安全拒答」从会话历史里清出去。

为什么需要它
------------
`core.history_hygiene.strip_reasoning()` / `quarantine_refusals()` 已经把
这两个污染源挡在**每次请求**之外（见 `main.on_llm_request` 的 ②.6 / ②.7），
所以这个脚本**不是**必需品 —— 它是给下面三件事用的：

  1. **缩体积**：思考块在 `data_v4.db` 里是死重量（请求时剥掉，但落库还在）。
     实测 `Banyan:FriendMessage:179778575` 一条会话 2.0 MB，其中思考占大头；
  2. **落盘级净化**：以后关掉插件开关、或换用别的插件读这份历史时，
     库里也是干净的；
  3. **状态日志**：插件自己的 `state/<umo>/<persona>.json` 里的
     `conversation_log`（「近期内心活动」的来源）清掉拒答条目 ——
     `StateStore.load()` 醒来已经会清，这里顺手把磁盘也抹平。

用法
----
    # 只看报告，不写盘（默认）
    python migrations/purge_reasoning_pollution.py

    # 只处理一个会话
    python migrations/purge_reasoning_pollution.py --umo "Banyan:FriendMessage:179778575"

    # 真的写回（先自动备份 db 与状态文件）
    python migrations/purge_reasoning_pollution.py --umo "Banyan:FriendMessage:179778575" --apply

    # 只清状态文件 / 只清数据库
    python migrations/purge_reasoning_pollution.py --apply --state-only
    python migrations/purge_reasoning_pollution.py --apply --db-only

安全约束
--------
* 默认 dry-run；写盘前把 `data_v4.db` 用 sqlite backup API 复制成
  `data_v4.db.bak-reasoning-<时间戳>`，状态文件同样先备份到同目录 `.bak-*`；
* 只改 `content` 字段里的思考分块与 assistant 拒答正文，**不动** user 原文、
  不动 `tool_calls` / `tool_call_id` 的配对、不改任何其他列；
* 全程 `BEGIN IMMEDIATE` + `busy_timeout`，不会与运行中的 AstrBot 抢写。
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

from core.history_hygiene import (DEFAULT_REFUSAL_PLACEHOLDER,  # noqa: E402
                                  quarantine_refusals, reasoning_report,
                                  strip_reasoning)
from core.paths import DATA_DIR, STATE_DIR  # noqa: E402
from core.state.store import safe_segment  # noqa: E402

DB_PATH = DATA_DIR / "data_v4.db"


# ---------------------------------------------------------------- 数据库

def _open_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True,
                          timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def _open_rw(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def _backup_db(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = path.with_name(f"{path.name}.bak-reasoning-{stamp}")
    src = _open_ro(path)
    out = sqlite3.connect(str(dst))
    try:
        src.backup(out)          # 一致性快照，比直接 copy（还有 WAL）安全
    finally:
        out.close()
        src.close()
    return dst


def _row_plan(content_raw, *, placeholder: str) -> dict:
    """算出一行的清理结果（不写库）。"""
    try:
        data = json.loads(content_raw) if isinstance(content_raw, str) \
            else content_raw
    except Exception:
        return {"ok": False, "reason": "content 不是合法 JSON"}
    if not isinstance(data, list):
        return {"ok": False, "reason": f"content 顶层不是 list（{type(data)}）"}
    before = len(json.dumps(data, ensure_ascii=False))
    msgs_before = len(data)
    rep = reasoning_report(data)
    new, stripped_chars = strip_reasoning(data)
    new, quarantined = quarantine_refusals(new, placeholder=placeholder)
    after = len(json.dumps(new, ensure_ascii=False))
    return {"ok": True, "messages": (msgs_before, len(new)), "before": before,
            "after": after, "stripped_chars": stripped_chars,
            "quarantined": quarantined, "reasoning_msgs": rep["messages"],
            "changed": after != before or len(new) != msgs_before,
            "payload": json.dumps(new, ensure_ascii=False)}


def purge_db(*, umo: str | None, apply: bool, placeholder: str,
             verbose: bool = True) -> dict:
    if not DB_PATH.exists():
        return {"error": f"找不到数据库：{DB_PATH}"}
    con = _open_ro(DB_PATH)
    try:
        sql = ("SELECT conversation_id, user_id, platform_id, content "
               "FROM conversations")
        args: tuple = ()
        if umo:
            sql += " WHERE user_id = ?"
            args = (umo,)
        rows = con.execute(sql, args).fetchall()
    finally:
        con.close()

    stats = {"conversations": 0, "changed": 0, "db_before": 0,
             "db_after": 0, "stripped_chars": 0, "quarantined": 0,
             "reasoning_msgs": 0, "skipped": []}
    plans = []
    for cid, user_id, platform_id, raw in rows:
        plan = _row_plan(raw, placeholder=placeholder)
        stats["conversations"] += 1
        if not plan.get("ok"):
            stats["skipped"].append((cid, user_id, plan.get("reason")))
            continue
        stats["db_before"] += plan["before"]
        stats["db_after"] += plan["after"]
        stats["stripped_chars"] += plan["stripped_chars"]
        stats["quarantined"] += plan["quarantined"]
        stats["reasoning_msgs"] += plan["reasoning_msgs"]
        if plan["changed"]:
            stats["changed"] += 1
            plans.append((cid, user_id, plan))
            if verbose:
                print(f"  · {user_id} [{cid[:8]}] 消息 "
                      f"{plan['messages'][0]}→{plan['messages'][1]} 条，"
                      f"字符 {plan['before']}→{plan['after']}，"
                      f"剥思考 {plan['stripped_chars']} 字 / "
                      f"{plan['reasoning_msgs']} 条消息，"
                      f"隔离拒答 {plan['quarantined']} 条")

    stats["backup"] = ""
    if apply and plans:
        bak = _backup_db(DB_PATH)
        stats["backup"] = str(bak)
        con = _open_rw(DB_PATH)
        try:
            con.execute("BEGIN IMMEDIATE")
            for cid, _uid, plan in plans:
                con.execute("UPDATE conversations SET content = ? "
                            "WHERE conversation_id = ?",
                            (plan["payload"], cid))
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
    return stats


# ---------------------------------------------------------------- 状态文件

def _purge_state_file(path: Path, *, apply: bool) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception as e:
        return {"ok": False, "reason": repr(e)}
    if not isinstance(data, dict):
        return {"ok": False, "reason": "顶层不是 dict"}
    log = data.get("conversation_log")
    if not isinstance(log, list) or not log:
        return {"ok": True, "dropped": 0, "kept": 0}
    from core.output import is_safety_refusal
    kept, dropped = [], 0
    for e in log:
        if isinstance(e, dict):
            text = " ".join(str(e.get(k) or "")
                            for k in ("content", "lili_thought",
                                      "state_snapshot"))
            if is_safety_refusal(text):
                dropped += 1
                continue
        kept.append(e)
    if dropped and apply:
        bak = path.with_name(f"{path.name}.bak-reasoning-"
                             f"{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, bak)
        data["conversation_log"] = kept
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(path)
    return {"ok": True, "dropped": dropped, "kept": len(kept)}


def purge_state(*, umo: str | None, apply: bool) -> dict:
    stats = {"files": 0, "changed": 0, "dropped": 0, "errors": []}
    if not STATE_DIR.is_dir():
        return stats
    roots = ([STATE_DIR / safe_segment(umo)] if umo
             else [d for d in STATE_DIR.iterdir()
                   if d.is_dir() and not d.name.startswith("_")])
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*.json"):
            stats["files"] += 1
            res = _purge_state_file(path, apply=apply)
            if not res.get("ok"):
                stats["errors"].append((str(path), res.get("reason")))
                continue
            if res["dropped"]:
                stats["changed"] += 1
                stats["dropped"] += res["dropped"]
                print(f"  · {path.relative_to(STATE_DIR)} 清掉 "
                      f"{res['dropped']} 条拒答日志（剩 {res['kept']} 条）")
    return stats


# ---------------------------------------------------------------- 入口

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="清理会话历史里的模型思考块与安全拒答（默认 dry-run）")
    ap.add_argument("--umo", default="",
                    help="只处理某个会话（如 Banyan:FriendMessage:179778575）；"
                         "留空 = 所有会话")
    ap.add_argument("--apply", action="store_true", help="真的写回（默认只报告）")
    ap.add_argument("--db-only", action="store_true", help="只清数据库")
    ap.add_argument("--state-only", action="store_true", help="只清状态日志")
    ap.add_argument("--placeholder", default=DEFAULT_REFUSAL_PLACEHOLDER,
                    help="拒答被替换成的过场文本")
    ap.add_argument("--db", default="", help="自定义数据库路径")
    args = ap.parse_args(argv)

    global DB_PATH
    if args.db:
        DB_PATH = Path(args.db)

    umo = args.umo.strip() or None
    mode = "写回" if args.apply else "预演（不写盘）"
    print(f"== 思考/拒答污染清理 · {mode} ==")
    print(f"数据库：{DB_PATH}")
    print(f"范围　：{umo or '全部会话'}\n")

    if not args.state_only:
        print("[1/2] 会话历史")
        s = purge_db(umo=umo, apply=args.apply, placeholder=args.placeholder)
        if s.get("error"):
            print(f"  ! {s['error']}")
        else:
            print(f"  会话 {s['conversations']} 个，需要清理 {s['changed']} 个")
            print(f"  总体积 {s['db_before']} → {s['db_after']} 字符"
                  f"（省 {s['db_before'] - s['db_after']}）")
            print(f"  剥掉思考 {s['stripped_chars']} 字符 / "
                  f"{s['reasoning_msgs']} 条消息；隔离拒答 {s['quarantined']} 条")
            if s.get("backup"):
                print(f"  备份：{s['backup']}")
            for cid, uid, why in s.get("skipped", []):
                print(f"  ! 跳过 {uid} [{cid[:8]}]：{why}")

    if not args.db_only:
        print("\n[2/2] 状态日志（近期内心活动）")
        t = purge_state(umo=umo, apply=args.apply)
        print(f"  状态文件 {t['files']} 个，需要清理 {t['changed']} 个，"
              f"共 {t['dropped']} 条拒答日志")
        for p, why in t["errors"]:
            print(f"  ! {p}：{why}")

    if not args.apply:
        print("\n（预演结束。加 --apply 才会写盘，写盘前自动备份。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
