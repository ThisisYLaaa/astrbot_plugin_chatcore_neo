# -*- coding: utf-8 -*-
"""把某个 AstrBot 会话的历史**回滚到最近一条用户消息之前**。

用途：模型刚说了一句不想留的话（拒答 / 破功 / 串戏），
把「用户那句 + 它那句」整对从会话历史里抹掉，下一轮就像那轮没发生过。

为什么不直接删到最后一条 assistant：
会话历史是严格 user/assistant 交替的，只删一半会留下悬空的用户消息，
下一轮模型会看到"用户说了话但没人回"，反而更容易接错话。

用法
----
    python migrations/rollback_last_turns.py --umo "Banyan:FriendMessage:179778575"
    python migrations/rollback_last_turns.py --umo "..." --drop 2 --apply
    python migrations/rollback_last_turns.py --emoji          # 看有哪些会话

    --drop N   回滚最近 N 轮（默认 1 轮 = 最后一条 user 及其后的所有消息）

安全
----
* 默认预演；
* `--apply` 前用 sqlite backup API 备份 `data_v4.db` 成
  `data_v4.db.bak-rollback-<时间戳>`；
* 只在**没有 in-flight 轮次**时安全：AstrBot 每轮从库里读历史，
  空闲时改库立即生效；正在生成的那一轮会用它自己的内存副本覆盖回来。
  脚本会先看 `provider_stats` 最后一条的时间，5 分钟内有活动就提示。
"""
from __future__ import annotations

import argparse
import datetime
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.paths import DATA_DIR, STATE_DIR  # noqa: E402
from core.state.store import safe_segment  # noqa: E402

DB_PATH = DATA_DIR / "data_v4.db"


def _open_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True,
                          timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = path.with_name(f"{path.name}.bak-rollback-{stamp}")
    src = _open_ro(path)
    out = sqlite3.connect(str(dst))
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    return dst


def _plain(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text") or "")
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text")
    return ""


def rollback(umo: str, *, drop: int, apply: bool) -> dict:
    st = {"ok": False, "before": 0, "after": 0, "dropped": [], "backup": ""}
    if not DB_PATH.exists():
        st["error"] = f"找不到数据库：{DB_PATH}"
        return st
    con = _open_ro(DB_PATH)
    row = con.execute("SELECT conversation_id, content, updated_at "
                      "FROM conversations WHERE user_id = ? "
                      "ORDER BY updated_at DESC LIMIT 1", (umo,)).fetchone()
    last = con.execute("SELECT created_at, provider_model FROM provider_stats "
                       "WHERE umo = ? ORDER BY id DESC LIMIT 1",
                       (umo,)).fetchone()
    con.close()
    if not row:
        st["error"] = f"找不到会话：{umo}"
        return st
    cid, raw, updated = row
    try:
        msgs = json.loads(raw)
    except Exception as e:
        st["error"] = f"content 不是合法 JSON：{e!r}"
        return st
    st["before"] = len(msgs)

    # 从最后一条 user 往前数 drop 轮
    cut = len(msgs)
    seen = 0
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get("role") == "user":
            seen += 1
            if seen == drop:
                cut = i
                break
    if cut >= len(msgs):
        st["error"] = "历史里找不到足够的 user 消息，未改动"
        return st
    st["dropped"] = [f"{m.get('role')}: {_plain(m.get('content'))[:60]!r}"
                     for m in msgs[cut:]]
    new = msgs[:cut]
    st["after"] = len(new)
    st["conversation_id"] = cid
    if last:
        try:
            created = last[0]
            if isinstance(created, str):
                created = datetime.datetime.fromisoformat(created)
            st["last_turn_age_sec"] = int(
                (datetime.datetime.utcnow() - created).total_seconds())
        except Exception:
            st["last_turn_age_sec"] = -1
    if not apply:
        st["ok"] = True
        return st

    st["backup"] = str(_backup(DB_PATH))
    payload = json.dumps(new, ensure_ascii=False)
    con = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE conversations SET content = ? "
                    "WHERE conversation_id = ?", (payload, cid))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    st["ok"] = True
    return st


def rollback_state(umo: str, *, apply: bool) -> dict:
    """状态日志同样回滚：把被回滚那一轮的 user 条目摘掉。"""
    st = {"files": 0, "changed": 0, "backup": ""}
    root = STATE_DIR / safe_segment(umo)
    if not root.is_dir():
        return st
    for path in root.rglob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        log = data.get("conversation_log")
        if not isinstance(log, list) or not log:
            continue
        st["files"] += 1
        # 只摘最后一条 user 条目（它对应的回复本来就因拒答没入账）
        idx = None
        for i in range(len(log) - 1, -1, -1):
            if log[i].get("role") == "user":
                idx = i
                break
        if idx is None or idx != len(log) - 1:
            continue          # 最后一条不是 user → 说明那轮已经入过账，别乱删
        if apply:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bak = path.with_name(f"{path.name}.bak-rollback-{stamp}")
            shutil.copy2(path, bak)
            data["conversation_log"] = log[:idx]
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(path)
            st["backup"] = str(bak)
        st["changed"] += 1
    return st


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="把会话历史回滚到最近一条用户消息之前（默认预演）")
    ap.add_argument("--umo", default="", help="会话 umo，如 Banyan:FriendMessage:179778575")
    ap.add_argument("--drop", type=int, default=1, help="回滚最近几轮，默认 1")
    ap.add_argument("--apply", action="store_true", help="真的写回")
    ap.add_argument("--skip-state", action="store_true", help="不回滚状态日志")
    ap.add_argument("--emoji", action="store_true", help="列出会话（名字写着 emoji 是历史原因）")
    args = ap.parse_args(argv)

    if args.emoji or not args.umo:
        con = _open_ro(DB_PATH)
        for uid, upd, n in con.execute(
                "SELECT user_id, updated_at, length(content) FROM conversations "
                "ORDER BY updated_at DESC LIMIT 20"):
            print(f"{uid}\t{upd}\t{n} bytes")
        con.close()
        return 0

    mode = "写回" if args.apply else "预演（不写盘）"
    print(f"== 会话回滚 · {mode} ==")
    r = rollback(args.umo, drop=args.drop, apply=args.apply)
    if r.get("error"):
        print(f"  ! {r['error']}")
        return 2
    print(f"  会话：{args.umo} [{str(r.get('conversation_id'))[:8]}]")
    print(f"  消息数 {r['before']} → {r['after']}（丢弃 {len(r['dropped'])} 条）")
    for d in r["dropped"]:
        print(f"    - {d}")
    if r.get("backup"):
        print(f"  备份：{r['backup']}")
    if "last_turn_age_sec" in r and r["last_turn_age_sec"] >= 0:
        age = r["last_turn_age_sec"]
        print(f"  距最后一次 LLM 请求：{age} 秒"
              + ("（⚠ 有活动，确认空闲再 --apply）" if age < 300 and args.apply
                 else ""))

    if not args.skip_state:
        s = rollback_state(args.umo, apply=args.apply)
        print(f"  状态日志：{s['files']} 个文件，改写 {s['changed']} 个"
              + (f"（备份 {Path(s['backup']).name}）" if s.get("backup") else ""))

    if not args.apply:
        print("\n（预演结束。加 --apply 才会写盘。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
