# -*- coding: utf-8 -*-
"""从旧备份库里把被误删的思考块补回当前会话历史。

为什么需要它
------------
2026-11-20 ~ 11-25 之间，`strip_history_reasoning` 被实现在
`on_llm_request` 里（改 `req.contexts`）。框架跑完那一轮会拿这份被剥过的
上下文 `_save_to_history()` **全量覆盖**写回 `conversations.history`，
于是每轮都把库里的 think 永久删一次：实测活跃会话从 50 段掉到 1 段。

代码已修（改成 provider 组完 payload 的最后一跳，见
`core.history_hygiene.install_send_side_strip`），但**已经被删的历史**不会
自己回来。这个脚本用备份库（`data_v4.db.bak-*`）按 assistant 正文对齐，
把备份里还在的 think 补回当前库。

对齐规则（保守优先）
--------------------
* 只认 **role=assistant** 且正文（type=text 拼接、strip 后）**完全相同**的消息；
* 当前消息已经有 think 的跳过（不覆盖现存思考）；
* 备份条目按出现顺序消费，一条只补一次；
* 正文为空的消息两边都跳过（避免把空回复配错）。

用法
----
    # 只看能补多少（默认 dry-run，不写库）
    python migrations/restore_reasoning_from_backup.py

    # 指定备份库 / 只看某个会话
    python migrations/restore_reasoning_from_backup.py \\
        --backup "…\\data_v4.db.bak-rollback-20261122-143604" \\
        --umo "Banyan:GroupMessage:313704054" --verbose

    # 真的写库（会先自动备份当前库）
    python migrations/restore_reasoning_from_backup.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.paths import DATA_DIR  # noqa: E402

DB_PATH = DATA_DIR / "data_v4.db"


def _ro(p: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)


def _plain(content) -> str:
    """content 里的正文（type=text 分块拼接），strip 后返回。"""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        buf = []
        for part in content:
            if isinstance(part, dict) and str(part.get("type")) == "text":
                val = part.get("text")
                if isinstance(val, str):
                    buf.append(val)
        return "".join(buf).strip()
    return ""


def _thinks(content) -> list[dict]:
    """content 里 type=think 的分块（原样返回，插入时整块搬）。"""
    if not isinstance(content, list):
        return []
    return [p for p in content
            if isinstance(p, dict) and str(p.get("type")).lower() == "think"]


def _load(con: sqlite3.Connection) -> dict[str, dict]:
    """conversation_id -> {user_id, updated_at, history(list)}"""
    out: dict[str, dict] = {}
    for cid, uid, upd, raw in con.execute(
            "select conversation_id, user_id, updated_at, content from conversations"):
        try:
            hist = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            continue
        if isinstance(hist, list):
            out[cid] = {"user_id": uid, "updated_at": str(upd), "history": hist}
    return out


def _backup_index(history: list[dict]) -> dict[str, list[list[dict]]]:
    """正文 -> think 分块列表（按出现顺序排队；think 为空的条目不入队）。"""
    idx: dict[str, list[list[dict]]] = defaultdict(list)
    for msg in history:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        body = _plain(msg.get("content"))
        thinks = _thinks(msg.get("content"))
        if not body or not thinks:
            continue
        idx[body].append(thinks)
    return idx


def restore_one(history: list[dict], backup_history: list[dict],
                *, verbose: bool = False) -> tuple[int, int]:
    """把 backup 的 think 补进 history（原地改），返回 (补的消息数, 补的字符数)。"""
    queue = _backup_index(backup_history)
    used: dict[str, int] = defaultdict(int)
    msgs = 0
    chars = 0
    for i, msg in enumerate(history):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list) or _thinks(content):
            continue                      # 已有思考 / 非分块结构：不动
        body = _plain(content)
        if not body:
            continue
        slot = queue.get(body) or []
        k = used[body]
        if k >= len(slot):
            continue                      # 备份里没有对应条目（或已用完）
        used[body] = k + 1
        thinks = slot[k]
        msg["content"] = [dict(t) for t in thinks] + list(content)
        msgs += 1
        chars += sum(len(str(t.get("think") or "")) for t in thinks)
        if verbose:
            head = body[:40].replace("\n", " ")
            print(f"    + 消息[{i}] 补 {len(thinks)} 段"
                  f"（{sum(len(str(t.get('think') or '')) for t in thinks)} 字）"
                  f"　正文：{head}…")
    return msgs, chars


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从备份库补回被删的思考块")
    ap.add_argument("--db", default="", help="当前库（默认 data_v4.db）")
    ap.add_argument("--backup", default="",
                    help="备份库路径；留空取 data 目录下最新的 .bak-* ")
    ap.add_argument("--umo", default="", help="只处理这个会话（user_id）")
    ap.add_argument("--apply", action="store_true", help="真的写库（默认 dry-run）")
    ap.add_argument("--verbose", action="store_true", help="逐条打印补了哪条")
    args = ap.parse_args(argv)

    db = Path(args.db) if args.db else DB_PATH
    if not db.is_file():
        print(f"! 找不到当前库：{db}")
        return 2

    if args.backup:
        bak = Path(args.backup)
    else:
        cands = sorted(
            (p for p in DATA_DIR.glob("data_v4.db.bak-*")
             if p.is_file() and not p.name.endswith(("-wal", "-shm"))),
            key=lambda p: p.stat().st_mtime)
        if not cands:
            print("! data 目录下没有 .bak-* 备份")
            return 2
        bak = cands[-1]
    if not bak.is_file():
        print(f"! 找不到备份库：{bak}")
        return 2

    print(f"当前库：{db}")
    print(f"备份库：{bak}（{time.strftime('%Y-%m-%d %H:%M', time.localtime(bak.stat().st_mtime))}）")

    con = _ro(bak)
    try:
        backup = _load(con)
    finally:
        con.close()
    con = _ro(db)
    try:
        current = _load(con)
    finally:
        con.close()

    total_msgs = total_chars = 0
    changed: list[tuple[str, dict]] = []
    for cid, cur in current.items():
        if args.umo and str(cur["user_id"]) != args.umo:
            continue
        old = backup.get(cid)
        if not old:
            continue
        msgs, chars = restore_one(cur["history"], old["history"],
                                  verbose=args.verbose)
        if msgs:
            print(f"  {cid[:8]}  {str(cur['user_id'])[:38]:38s} "
                  f"+{msgs} 条 / +{chars} 字")
            changed.append((cid, cur))
            total_msgs += msgs
            total_chars += chars

    print(f"\n会话数 {len(current)}，备份里能对齐 {len(backup)}；"
          f"可补 {len(changed)} 个会话，共 {total_msgs} 条消息 / {total_chars} 字")
    if not changed:
        print("（没有可补的内容 —— 备份里也没有这些会话的思考）")
        return 0
    if not args.apply:
        print("\n[dry-run] 没有写库。确认无误后加 --apply 执行。")
        return 0

    # 写前先整库备份（复制 -wal/-shm 一起，保证可回滚）
    stamp = time.strftime("%Y%m%d-%H%M%S")
    safety = db.with_name(f"{db.name}.bak-prerestore-{stamp}")
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(db) + suffix)
        if src.is_file():
            dst = Path(str(safety) + suffix)
            dst.write_bytes(src.read_bytes())
    print(f"\n已备份当前库 → {safety.name}(+ -wal/-shm)")

    rw = sqlite3.connect(db, timeout=30)
    try:
        for cid, cur in changed:
            rw.execute("update conversations set content = ? where conversation_id = ?",
                       (json.dumps(cur["history"], ensure_ascii=False), cid))
        rw.commit()
    finally:
        rw.close()
    print(f"已写入 {len(changed)} 个会话：+{total_msgs} 条消息 / +{total_chars} 字")
    print("建议再跑一次 migrations/show_thinking.py 抽查。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
