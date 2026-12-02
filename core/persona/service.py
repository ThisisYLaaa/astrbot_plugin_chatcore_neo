# -*- coding: utf-8 -*-
"""人格服务：加载、索引、解析。

取代旧 `lili_state` 的三处反射式解析：
    `_resolve_persona_by_name` / `_build_persona_alias_list` / `_persona_alias_index_cache`
以及 `_PERSONA_RENAME_MAP`（旧名兼容）—— 后者现在是 `persona.yaml` 里的
`supersedes` 数据，代码不再维护映射表。

解析优先级（与旧行为一致，但数据来源是显式别名）：
    1. 精确匹配 id
    2. 精确匹配 legacy_dir（旧目录名，迁移期兼容）
    3. 精确匹配别名（含中文名/英文名/拼音/首字母）
    4. 唯一子串模糊匹配别名（多个命中视为歧义，返回 None）
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from ..paths import PERSONAS_DIR
from .model import PersonaDoc, iter_persona_dirs


class PersonaService:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or PERSONAS_DIR
        self.docs: dict[str, PersonaDoc] = {}
        self._alias_index: dict[str, list[str]] = {}
        self._legacy_index: dict[str, str] = {}
        self._supersedes_index: dict[str, str] = {}
        self._dir_to_id: dict[Path, str] = {}
        self._dir_stamps: dict[Path, tuple[int, int]] = {}
        self._last_scan_ts: float = 0.0
        self._lock = threading.RLock()
        self.errors: list[str] = []
        self.reload()

    # ------------------------------------------------------------ 加载
    def _rel(self, d: Path) -> str:
        """报错用相对路径：`sr_xxx` 还是 `Honkai_Star_Rail/xxx` 一眼看清。"""
        try:
            return d.relative_to(self.root).as_posix()
        except ValueError:
            return d.name

    @staticmethod
    def _stamp_of(d: Path, doc: PersonaDoc | None = None) -> tuple[int, int]:
        try:
            yml_ns = (d / "persona.yaml").stat().st_mtime_ns
        except OSError:
            yml_ns = -1
        skill_rel = (doc.content.get("skill", "content/skill.md")
                     if doc is not None else "content/skill.md")
        try:
            sk_ns = (d / skill_rel).stat().st_mtime_ns
        except OSError:
            sk_ns = -1
        return (yml_ns, sk_ns)

    def reload(self) -> None:
        with self._lock:
            self.docs = {}
            self._dir_to_id = {}
            self._dir_stamps = {}
            self.errors = []
            for d in iter_persona_dirs(self.root):
                try:
                    doc = PersonaDoc.load(d)
                except Exception as e:
                    self.errors.append(f"{self._rel(d)}: {e!r}")
                    continue
                if doc.id in self.docs:
                    self.errors.append(
                        f"id 重复: {doc.id} ({self._rel(d)} 与 "
                        f"{self._rel(self.docs[doc.id].dir)})")
                    continue
                self.docs[doc.id] = doc
                self._dir_to_id[d] = doc.id
                self._dir_stamps[d] = self._stamp_of(d, doc)
            self._rebuild_index()
            self._last_scan_ts = time.monotonic()

    def sync_one(self, name: str) -> PersonaDoc | None:
        """单个人格轻量 mtime 检查（2 次 stat），仅在磁盘变动时重读该人格。"""
        if not name:
            return None
        with self._lock:
            doc = self.resolve(name)
            if doc is None or doc.dir is None:
                return None
            d = doc.dir
            if not (d / "persona.yaml").exists():
                self.sync_if_stale()
                return self.resolve(name)
            cur = self._stamp_of(d, doc)
            if cur == self._dir_stamps.get(d):
                return doc
            try:
                new_doc = PersonaDoc.load(d)
            except Exception as e:
                self.errors.append(f"{self._rel(d)}: {e!r}")
                return doc
            old_id = self._dir_to_id.get(d)
            if old_id and old_id != new_doc.id and self.docs.get(old_id) is doc:
                self.docs.pop(old_id, None)
            self.docs[new_doc.id] = new_doc
            self._dir_to_id[d] = new_doc.id
            self._dir_stamps[d] = self._stamp_of(d, new_doc)
            self._rebuild_index()
            return new_doc

    def sync_if_stale(self, min_interval_s: float = 0.0) -> bool:
        """按 mtime 增量同步目录变更，只重解析新增/改动的人格。"""
        with self._lock:
            now = time.monotonic()
            if min_interval_s > 0 and (now - self._last_scan_ts) < min_interval_s:
                return False
            dirs = iter_persona_dirs(self.root)
            live = set(dirs)
            changed = False

            for gone in [d for d in list(self._dir_to_id) if d not in live]:
                old_id = self._dir_to_id.pop(gone, None)
                self._dir_stamps.pop(gone, None)
                if old_id and old_id in self.docs and self.docs[old_id].dir == gone:
                    self.docs.pop(old_id, None)
                changed = True

            for d in dirs:
                old_id = self._dir_to_id.get(d)
                old_doc = self.docs.get(old_id) if old_id else None
                cur = self._stamp_of(d, old_doc)
                if old_doc is not None and cur == self._dir_stamps.get(d):
                    continue
                try:
                    doc = PersonaDoc.load(d)
                except Exception as e:
                    self.errors.append(f"{self._rel(d)}: {e!r}")
                    continue
                if old_id and old_id != doc.id and self.docs.get(old_id) is old_doc:
                    self.docs.pop(old_id, None)
                dup = self.docs.get(doc.id)
                if dup is not None and dup.dir != d and dup.dir in live:
                    self.errors.append(
                        f"id 重复: {doc.id} ({self._rel(d)} 与 {self._rel(dup.dir)})")
                    continue
                self.docs[doc.id] = doc
                self._dir_to_id[d] = doc.id
                self._dir_stamps[d] = self._stamp_of(d, doc)
                changed = True

            if changed:
                self._rebuild_index()
            self._last_scan_ts = now
            return changed

    def _rebuild_index(self) -> None:
        self._alias_index = {}
        self._legacy_index = {}
        self._supersedes_index = {}
        for doc in self.docs.values():
            for a in (doc.aliases or []):
                key = a.strip().lower()
                if key:
                    self._alias_index.setdefault(key, []).append(doc.id)
            if doc.legacy_dir:
                self._legacy_index[doc.legacy_dir.lower()] = doc.id
            for old in doc.supersedes:
                self._supersedes_index[old.lower()] = doc.id

    # ------------------------------------------------------------ 查询
    def __len__(self) -> int:
        return len(self.docs)

    def __contains__(self, key: str) -> bool:
        return key in self.docs

    def get(self, persona_id: str) -> PersonaDoc | None:
        return self.docs.get(persona_id)

    def all(self) -> list[PersonaDoc]:
        return [self.docs[k] for k in sorted(self.docs)]

    def ids(self) -> list[str]:
        return sorted(self.docs)

    def by_world(self, world: str) -> list[PersonaDoc]:
        return [d for d in self.all() if d.world == world]

    def worlds(self) -> list[str]:
        return sorted({d.world for d in self.docs.values() if d.world})

    def resolve(self, name: str) -> PersonaDoc | None:
        """把用户输入的名字解析为一个人格（歧义/未命中返回 None）。"""
        name = (name or "").strip()
        if not name:
            return None
        # 1. 精确 id
        if name in self.docs:
            return self.docs[name]
        low = name.lower()
        # 2. 旧目录名 / supersedes
        for idx in (self._legacy_index, self._supersedes_index):
            hit = idx.get(low)
            if hit:
                return self.docs.get(hit)
        # 3. 精确别名
        hits = self._alias_index.get(low) or []
        if len(hits) == 1:
            return self.docs.get(hits[0])
        if len(hits) > 1:
            return None
        # 4. 唯一子串模糊匹配
        fuzzy = {pid for key, pids in self._alias_index.items() if low in key
                 for pid in pids}
        if len(fuzzy) == 1:
            return self.docs.get(next(iter(fuzzy)))
        return None

    def resolve_or_raise(self, name: str) -> PersonaDoc:
        doc = self.resolve(name)
        if doc is None:
            cands = self.suggest(name)
            raise KeyError(
                f"无法解析人格 {name!r}"
                + (f"；你是不是想找：{', '.join(cands)}" if cands else ""))
        return doc

    def suggest(self, name: str, limit: int = 5) -> list[str]:
        low = (name or "").strip().lower()
        if not low:
            return []
        scored: list[tuple[int, str]] = []
        for pid in self.docs:
            for a in self.docs[pid].aliases + [pid]:
                al = a.lower()
                score = 0
                if low in al or al in low:
                    score = 100 - abs(len(al) - len(low))
                else:
                    common = len(set(low) & set(al))
                    score = common
                scored.append((score, pid))
        best: dict[str, int] = {}
        for s, pid in scored:
            if s > best.get(pid, -1):
                best[pid] = s
        return [p for p, _ in sorted(best.items(), key=lambda kv: -kv[1])[:limit]]

    def alias_conflicts(self) -> dict[str, list[str]]:
        return {k: sorted(v) for k, v in self._alias_index.items() if len(v) > 1}

    def stats(self) -> dict:
        return {
            "personas": len(self.docs),
            "worlds": self.worlds(),
            "world_dirs": sorted({d.world_dir for d in self.docs.values()
                                  if d.world_dir}),
            "aliases": sum(len(d.aliases) for d in self.docs.values()),
            "load_errors": list(self.errors),
        }
