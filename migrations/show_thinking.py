# -*- coding: utf-8 -*-
"""看模型当时在想什么（读 `data_v4.db` 里落盘的 think 分块）。

为什么要这个工具
----------------
2026-11-20 的决定：**思考照样落盘**（方便回看），只是不回灌给模型。
2026-11-25 修正了剥离位置：从「请求前改 req.contexts」搬到「provider 组完
payload 的最后一跳」（`core.history_hygiene.install_send_side_strip`）——
老位置会被 `_save_to_history()` 的全量覆盖反噬，把库里历史的 think 删光
（实测活跃会话从 50 段掉到 1 段）。所以「想看思考」永远不用改运行时开关，
直接查库就行 —— 这个脚本把它做成一条命令。

用法
----
    # 最近一个会话，最后 5 段思考
    python migrations/show_thinking.py

    # 指定会话 / 段数 / 全文
    python migrations/show_thinking.py --umo "Banyan:FriendMessage:179778575" --last 10 --full

    # 看备份库（比如清理前的旧历史）
    python migrations/show_thinking.py --db "…\\data_v4.db.bak-reasoning-20261120-014443" --last 3

    # 机器可读
    python migrations/show_thinking.py --json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.paths import DATA_DIR  # noqa: E402

DB_PATH = DATA_DIR / "data_v4.db"
MAX_CHARS = 1600


def _plain(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text") or "") for p in content
                        if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _thinks(content) -> list[str]:
    if not isinstance(content, list):
        return []
    out = []
    for part in content:
        if isinstance(part, dict) and str(part.get("type")) == "think":
            t = (part.get("think") or "").strip()
            if t:
                out.append(t)
    return out


def collect(db: Path, *, umo: str, last: int) -> dict:
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT conversation_id, user_id, updated_at, content "
            "FROM conversations WHERE user_id = ? "
            "ORDER BY updated_at DESC LIMIT 1", (umo,)).fetchone()
        if not row:
            return {"error": f"找不到会话：{umo}"}
        cid, user_id, updated, raw = row
        msgs = json.loads(raw)
    finally:
        con.close()
    items = []
    for i, m in enumerate(msgs):
        if m.get("role") != "assistant":
            continue
        for t in _thinks(m.get("content")):
            items.append({"index": i, "think": t,
                          "reply": _plain(m.get("content")).strip()[:200]})
    picked = items[-last:] if last > 0 else items
    return {"conversation_id": cid, "umo": user_id, "updated_at": updated,
            "messages": len(msgs), "think_count": len(items), "items": picked}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="打印会话历史里落盘的模型思考")
    ap.add_argument("--umo", default="", help="会话 umo；留空取最近更新的那个")
    ap.add_argument("--last", type=int, default=5, help="最后 N 段，0=全部")
    ap.add_argument("--full", action="store_true", help="不截断（默认 1600 字）")
    ap.add_argument("--json", action="store_true", help="输出原始 JSON")
    ap.add_argument("--db", default="", help="自定义数据库路径（可指向备份库）")
    args = ap.parse_args(argv)

    db = Path(args.db) if args.db else DB_PATH
    umo = args.umo
    if not umo:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        row = con.execute("SELECT user_id FROM conversations "
                          "ORDER BY updated_at DESC LIMIT 1").fetchone()
        con.close()
        if not row:
            print("库里没有任何会话。")
            return 2
        umo = row[0]

    data = collect(db, umo=umo, last=args.last)
    if data.get("error"):
        print(f"! {data['error']}")
        return 2
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    print(f"会话：{data['umo']}  [{str(data['conversation_id'])[:8]}]")
    print(f"历史 {data['messages']} 条消息，其中 {data['think_count']} 段思考；"
          f"下面是最后 {len(data['items'])} 段\n")
    if not data["items"]:
        print("（这段历史里没有落盘的思考 —— 可能还没说过话，或者被 "
              "prune_saved_reasoning 删过。）")
        return 0
    for n, it in enumerate(data["items"], 1):
        body = it["think"]
        if not args.full and len(body) > MAX_CHARS:
            body = body[:MAX_CHARS] + f"\n…（截断，共 {len(it['think'])} 字，"
            body += "加 --full 看全文）"
        print(f"── #{n}  消息[{it['index']}] " + "─" * 40)
        print(body)
        if it["reply"]:
            print(f"\n  ↳ 当时回的是：{it['reply']}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
