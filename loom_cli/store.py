"""Markdown + frontmatter memory store with SQLite FTS5 BM25 index.

Memories are plain Markdown files under ``<LOOM_HOME>/memories/<scope>/<slug>.md``
with a small deterministic YAML-style frontmatter block. The SQLite index is a
derived cache: it is reconciled against the files on disk on every read, so
manual edits to ``.md`` files are reflected immediately.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

__all__ = [
    "MemoryStore",
    "Store",
    "parse_frontmatter",
    "serialize_memory",
    "format_frontmatter",
    "slugify",
    "sanitize_component",
    "default_loom_home",
]

_COMPONENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

_KNOWN_KEYS = (
    "id",
    "scope",
    "title",
    "tags",
    "pinned",
    "source",
    "created_at",
    "updated_at",
)


def default_loom_home() -> Path:
    env = os.environ.get("LOOM_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".loom"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mtime_iso(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return _now_iso()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text: str) -> str:
    """Turn a title into a slug component: lowercase, dashes, trimmed."""
    lowered = str(text).strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    slug = slug[:80].strip("-")
    return slug or "untitled"


def sanitize_component(value, kind: str = "slug") -> str:
    """Validate/normalize a scope or slug component.

    Rejects path traversal (``..``, ``/``, ``\\``) and anything that is not,
    after lowercasing, ``[a-z0-9][a-z0-9_-]*``.
    """
    raw = str(value).strip() if value is not None else ""
    if not raw:
        raise ValueError(f"{kind} must not be empty")
    if ".." in raw or "/" in raw or "\\" in raw or "\x00" in raw:
        raise ValueError(f"invalid {kind}: {value!r}")
    normalized = raw.lower().replace(" ", "-")
    if not _COMPONENT_RE.match(normalized):
        raise ValueError(f"invalid {kind}: {value!r}")
    return normalized


def _parse_tags_value(raw: str) -> list:
    raw = raw.strip()
    if not raw:
        return []
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        parts = [p.strip().strip("\"'") for p in inner.split(",")]
        return [p for p in parts if p]
    if "," in raw:
        return [p.strip().strip("\"'") for p in raw.split(",") if p.strip()]
    return [raw.strip("\"'")]


def _parse_scalar(raw: str):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("\"", "'"):
        return raw[1:-1]
    return raw


def parse_frontmatter(text: str):
    """Split Markdown text into ``(meta, body)``.

    Handles ``[a, b]`` inline tag lists and files with missing/no
    frontmatter gracefully.
    """
    if not isinstance(text, str):
        text = str(text)
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    closing = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            closing = idx
            break
    if closing is None:
        return {}, text
    meta: dict = {}
    for line in lines[1:closing]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key == "tags":
            meta["tags"] = _parse_tags_value(value)
        elif key == "pinned":
            meta["pinned"] = value.lower() in ("true", "yes", "1", "on")
        else:
            meta[key] = _parse_scalar(value)
    body = "\n".join(lines[closing + 1:])
    # The conventional blank line after the closing delimiter is not content.
    body = body.lstrip("\n")
    if body and not body.endswith("\n"):
        body += "\n"
    return meta, body


def serialize_memory(meta: dict, body: str) -> str:
    """Render a memory file: frontmatter block + blank line + body."""
    lines = ["---"]
    ordered = [k for k in _KNOWN_KEYS if k in meta and meta[k] is not None]
    extras = sorted(k for k in meta if k not in _KNOWN_KEYS and meta[k] is not None)
    for key in ordered + extras:
        value = meta[key]
        if key == "tags":
            tags = value if isinstance(value, (list, tuple)) else [str(value)]
            rendered = ", ".join(str(t) for t in tags)
            lines.append(f"tags: [{rendered}]")
        elif key == "pinned":
            lines.append(f"pinned: {'true' if value else 'false'}")
        else:
            text = str(value).replace("\n", " ").strip()
            lines.append(f"{key}: {text}")
    lines.append("---")
    lines.append("")
    text = "\n".join(lines)
    body_text = "" if body is None else str(body)
    if body_text:
        text += body_text if body_text.endswith("\n") else body_text + "\n"
    return text


# Friendly alias.
format_frontmatter = serialize_memory


def _tags_to_text(tags) -> str:
    return json.dumps([str(t) for t in tags])


def _tags_from_text(raw) -> list:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(t) for t in raw]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(t) for t in parsed]
        except (ValueError, TypeError):
            pass
        return _parse_tags_value(text)
    return [p.strip() for p in text.split(",") if p.strip()]


def _coerce_tags(tags) -> list:
    if tags is None:
        return []
    if isinstance(tags, str):
        return _parse_tags_value(tags)
    return [str(t).strip() for t in tags if str(t).strip()]


def _coerce_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "on")
    return bool(value)


def _first_heading(body: str):
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
    return None


def _record(meta: dict, body: str, path=None) -> dict:
    record = {
        "id": meta.get("id", ""),
        "scope": meta.get("scope", ""),
        "slug": meta.get("slug", ""),
        "title": meta.get("title", ""),
        "tags": _coerce_tags(meta.get("tags", [])),
        "pinned": _coerce_bool(meta.get("pinned", False)),
        "source": meta.get("source", "") or "",
        "created_at": meta.get("created_at", "") or "",
        "updated_at": meta.get("updated_at", "") or "",
        "body": body,
        "content": body,
        "path": str(path) if path is not None else "",
    }
    for key, value in meta.items():
        if key not in record and key not in ("body", "content"):
            record[key] = value
    # Keep slug derivable from id when the file omitted it.
    if not record["slug"] and "/" in record["id"]:
        record["slug"] = record["id"].split("/", 1)[1]
    return record


class MemoryStore:
    """Markdown memory store rooted at a loom home directory."""

    def __init__(self, loom_home=None, home=None, path=None, **kwargs):
        raw = (
            loom_home
            or home
            or path
            or kwargs.get("root")
            or kwargs.get("directory")
            or os.environ.get("LOOM_HOME")
        )
        self.home = Path(raw).expanduser() if raw else default_loom_home()
        self.loom_home = self.home
        self.memories_dir = self.home / "memories"
        self.index_path = self.home / "index.sqlite"
        self.lock_path = self.home / ".lock"
        self.memories_dir.mkdir(parents=True, exist_ok=True)
        self.home.mkdir(parents=True, exist_ok=True)
        if not self.lock_path.exists():
            self.lock_path.touch()

    # -- locking / connection -------------------------------------------
    @contextmanager
    def _locked(self):
        self.home.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    # Public alias so callers/tests can take the same lock if needed.
    locked = _locked

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.index_path), timeout=5.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=5000")
        con.execute(
            "CREATE TABLE IF NOT EXISTS memories_meta ("
            "id TEXT PRIMARY KEY, scope TEXT, slug TEXT, title TEXT, "
            "tags TEXT, pinned INTEGER, source TEXT, created_at TEXT, "
            "updated_at TEXT, mtime_ns INTEGER, path TEXT)"
        )
        con.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5("
            "id UNINDEXED, scope, title, tags, body, "
            "tokenize='porter unicode61')"
        )
        return con

    # -- disk scanning / reconcile --------------------------------------
    def _scan_disk(self) -> dict:
        """Return ``{id: record}`` for every Markdown file on disk."""
        found: dict = {}
        if not self.memories_dir.is_dir():
            return found
        for path in sorted(self.memories_dir.rglob("*.md")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
                mtime_ns = path.stat().st_mtime_ns
            except OSError:
                continue
            meta, body = parse_frontmatter(text)
            parent_scope = path.parent.name
            file_slug = path.stem
            mem_id = str(meta.get("id") or "").strip()
            if mem_id and "/" in mem_id:
                scope_part, slug_part = mem_id.split("/", 1)
                try:
                    scope = sanitize_component(scope_part, "scope")
                    slug = sanitize_component(slug_part, "slug")
                    mem_id = f"{scope}/{slug}"
                except ValueError:
                    scope, slug = parent_scope, file_slug
                    mem_id = f"{scope}/{slug}"
            else:
                try:
                    scope = sanitize_component(meta.get("scope") or parent_scope, "scope")
                except ValueError:
                    scope = slugify(parent_scope or "global")
                try:
                    slug = sanitize_component(file_slug, "slug")
                except ValueError:
                    slug = slugify(file_slug)
                mem_id = f"{scope}/{slug}"
            title = (
                str(meta.get("title") or meta.get("name") or "").strip()
                or _first_heading(body)
                or file_slug
            )
            merged = dict(meta)
            merged.update(
                {
                    "id": mem_id,
                    "scope": scope,
                    "slug": slug,
                    "title": title,
                    "tags": _coerce_tags(meta.get("tags", [])),
                    "pinned": _coerce_bool(meta.get("pinned", False)),
                    "source": str(meta.get("source") or ""),
                    "created_at": str(meta.get("created_at") or _mtime_iso(path)),
                    "updated_at": str(meta.get("updated_at") or _mtime_iso(path)),
                }
            )
            record = _record(merged, body, path)
            record["_mtime_ns"] = mtime_ns
            if mem_id not in found:
                found[mem_id] = record
        return found

    def _upsert_locked(self, con, record) -> None:
        path_str = record.get("path", "")
        try:
            mtime_ns = int(record.get("_mtime_ns") or Path(path_str).stat().st_mtime_ns)
        except (OSError, ValueError, TypeError):
            mtime_ns = 0
        con.execute(
            "INSERT OR REPLACE INTO memories_meta "
            "(id, scope, slug, title, tags, pinned, source, created_at, "
            "updated_at, mtime_ns, path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record["id"],
                record["scope"],
                record["slug"],
                record["title"],
                _tags_to_text(record["tags"]),
                1 if record["pinned"] else 0,
                record["source"],
                record["created_at"],
                record["updated_at"],
                mtime_ns,
                path_str,
            ),
        )
        con.execute("DELETE FROM memories_fts WHERE id = ?", (record["id"],))
        con.execute(
            "INSERT INTO memories_fts (id, scope, title, tags, body) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                record["id"],
                record["scope"],
                record["title"],
                " ".join(record["tags"]),
                record["body"],
            ),
        )

    def _reconcile_locked(self, con) -> dict:
        disk = self._scan_disk()
        existing = {}
        for row in con.execute("SELECT id, mtime_ns, path FROM memories_meta"):
            existing[row["id"]] = (row["mtime_ns"], row["path"])
        for mem_id in list(existing):
            if mem_id not in disk:
                con.execute("DELETE FROM memories_meta WHERE id = ?", (mem_id,))
                con.execute("DELETE FROM memories_fts WHERE id = ?", (mem_id,))
        for mem_id, record in disk.items():
            current = existing.get(mem_id)
            if (
                current is None
                or current[0] != record["_mtime_ns"]
                or current[1] != record.get("path", "")
            ):
                self._upsert_locked(con, record)
        return disk

    def _reconcile(self) -> dict:
        with self._locked():
            con = self._connect()
            try:
                disk = self._reconcile_locked(con)
                con.commit()
                return disk
            finally:
                con.close()

    # ``ensure_index``/``sync_index`` aliases for the reconcile step.
    ensure_index = _reconcile
    sync_index = _reconcile

    def reindex(self) -> int:
        """Force a full rebuild of the FTS5 index from the Markdown files."""
        with self._locked():
            con = self._connect()
            try:
                con.execute("DELETE FROM memories_fts")
                con.execute("DELETE FROM memories_meta")
                disk = self._scan_disk()
                for record in disk.values():
                    self._upsert_locked(con, record)
                con.commit()
                return len(disk)
            finally:
                con.close()

    rebuild_index = reindex
    rebuild = reindex

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _public(record: dict) -> dict:
        return {k: v for k, v in record.items() if not k.startswith("_")}

    @staticmethod
    def _split_id(memory_id):
        if not isinstance(memory_id, str) or "/" not in memory_id:
            raise ValueError(f"invalid memory id: {memory_id!r}")
        scope_part, slug_part = memory_id.split("/", 1)
        scope = sanitize_component(scope_part, "scope")
        slug = sanitize_component(slug_part, "slug")
        return scope, slug

    def _path_for(self, scope: str, slug: str) -> Path:
        return self.memories_dir / scope / f"{slug}.md"

    # -- CRUD ------------------------------------------------------------
    def save(
        self,
        id=None,
        scope=None,
        slug=None,
        title=None,
        content=None,
        body=None,
        tags=None,
        pinned=None,
        source=None,
        created_at=None,
        updated_at=None,
        **kwargs,
    ) -> dict:
        """Create or update a memory; returns the stored record."""
        if content is None:
            content = body if body is not None else kwargs.get("text")
        if title is None:
            title = kwargs.get("name")
        if tags is None:
            tags = kwargs.get("tag")
        if source is None:
            source = kwargs.get("harness")

        if id is not None:
            id_scope, id_slug = self._split_id(str(id))
            if scope is not None and sanitize_component(scope, "scope") != id_scope:
                raise ValueError("scope does not match id scope")
            scope, slug = id_scope, id_slug
        else:
            if scope is None:
                raise ValueError("scope is required")
            scope = sanitize_component(scope, "scope")
            if slug is None:
                if title is None:
                    raise ValueError("title is required to derive a slug")
                slug = slugify(title)
            else:
                slug = sanitize_component(slug, "slug")
        mem_id = f"{scope}/{slug}"
        path = self._path_for(scope, slug)
        body_text = "" if content is None else str(content)
        pinned_bool = None if pinned is None else _coerce_bool(pinned)
        tag_list = _coerce_tags(tags)

        with self._locked():
            con = self._connect()
            try:
                self._reconcile_locked(con)
                row = con.execute(
                    "SELECT * FROM memories_meta WHERE id = ?", (mem_id,)
                ).fetchone()
                existing_meta: dict = {}
                old_body = None
                if row is not None:
                    existing_meta = {
                        "created_at": row["created_at"],
                        "source": row["source"],
                    }
                    try:
                        parsed, old_body = parse_frontmatter(
                            path.read_text(encoding="utf-8", errors="replace")
                        )
                        existing_meta.update(parsed)
                    except OSError:
                        pass
                if content is None and old_body is not None:
                    body_text = old_body
                if pinned_bool is None:
                    pinned_bool = (
                        _coerce_bool(existing_meta.get("pinned", False))
                        if row is not None
                        else False
                    )
                final_title = str(title) if title is not None else str(
                    existing_meta.get("title") or slug
                )
                if not final_title.strip():
                    raise ValueError("title must not be empty")
                now = _now_iso()
                meta = dict(existing_meta)
                meta.update(
                    {
                        "id": mem_id,
                        "scope": scope,
                        "title": final_title,
                        "tags": tag_list if tags is not None else _coerce_tags(existing_meta.get("tags", [])) if row is not None else tag_list,
                        "pinned": pinned_bool,
                        "source": str(source) if source is not None else str(existing_meta.get("source") or ""),
                        "created_at": str(created_at or existing_meta.get("created_at") or now),
                        "updated_at": str(updated_at or now),
                    }
                )
                # ``slug`` is part of the id/path, not a frontmatter key.
                meta.pop("slug", None)
                path.parent.mkdir(parents=True, exist_ok=True)
                text = serialize_memory(meta, body_text)
                tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
                with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, path)
                record = _record(meta, body_text if body_text.endswith("\n") or not body_text else body_text + "\n", path)
                record["_mtime_ns"] = path.stat().st_mtime_ns
                self._upsert_locked(con, record)
                con.commit()
                return self._public(record)
            finally:
                con.close()

    # Aliases other callers may reasonably use.
    put = save
    create = save
    upsert = save

    def get(self, memory_id) -> dict | None:
        scope, slug = self._split_id(memory_id)
        mem_id = f"{scope}/{slug}"
        with self._locked():
            con = self._connect()
            try:
                self._reconcile_locked(con)
                con.commit()
                row = con.execute(
                    "SELECT * FROM memories_meta WHERE id = ?", (mem_id,)
                ).fetchone()
                if row is None:
                    return None
                path = Path(row["path"]) if row["path"] else self._path_for(scope, slug)
                try:
                    meta, body = parse_frontmatter(
                        path.read_text(encoding="utf-8", errors="replace")
                    )
                except OSError:
                    return None
                merged = dict(meta)
                merged.update(
                    {
                        "id": mem_id,
                        "scope": row["scope"],
                        "slug": row["slug"],
                        "title": row["title"],
                        "tags": _tags_from_text(row["tags"]),
                        "pinned": bool(row["pinned"]),
                        "source": row["source"] or "",
                        "created_at": row["created_at"] or "",
                        "updated_at": row["updated_at"] or "",
                    }
                )
                return self._public(_record(merged, body, path))
            finally:
                con.close()

    def delete(self, memory_id) -> bool:
        scope, slug = self._split_id(memory_id)
        mem_id = f"{scope}/{slug}"
        path = self._path_for(scope, slug)
        with self._locked():
            con = self._connect()
            try:
                self._reconcile_locked(con)
                row = con.execute(
                    "SELECT id FROM memories_meta WHERE id = ?", (mem_id,)
                ).fetchone()
                if row is None and not path.is_file():
                    con.commit()
                    return False
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                con.execute("DELETE FROM memories_meta WHERE id = ?", (mem_id,))
                con.execute("DELETE FROM memories_fts WHERE id = ?", (mem_id,))
                con.commit()
                return True
            finally:
                con.close()

    remove = delete

    def list(self, scope=None, tag=None, pinned_only=False, **kwargs) -> list:
        if "pinned" in kwargs and kwargs["pinned"] is not None:
            pinned_only = _coerce_bool(kwargs["pinned"])
        if tag is None and "tags" in kwargs:
            tag = kwargs["tags"]
        with self._locked():
            con = self._connect()
            try:
                disk = self._reconcile_locked(con)
                con.commit()
            finally:
                con.close()
        records = [self._public(r) for r in disk.values()]
        records.sort(key=lambda r: (r["scope"], r["id"]))
        if scope is not None:
            wanted = str(scope).strip().lower()
            records = [r for r in records if r["scope"] == wanted]
        if tag is not None:
            wanted_tag = str(tag).strip().lower()
            records = [
                r for r in records
                if wanted_tag in [str(t).lower() for t in r["tags"]]
            ]
        if pinned_only:
            records = [r for r in records if r["pinned"]]
        return records

    # ``list_memories`` alias.
    list_memories = list

    def set_pinned(self, memory_id, pinned: bool) -> dict | None:
        record = self.get(memory_id)
        if record is None:
            return None
        return self.save(
            id=memory_id,
            scope=record["scope"],
            slug=record["slug"],
            title=record["title"],
            content=record["body"],
            tags=record["tags"],
            pinned=_coerce_bool(pinned),
            source=record["source"] or None,
            created_at=record["created_at"] or None,
        )

    def pin(self, memory_id):
        return self.set_pinned(memory_id, True)

    def unpin(self, memory_id):
        return self.set_pinned(memory_id, False)

    # -- search ----------------------------------------------------------
    @staticmethod
    def _fallback_snippet(body: str, phrase: str, tokens) -> str:
        text = re.sub(r"\s+", " ", body or "").strip()
        haystack = text.lower()
        needle = phrase.lower()
        pos = haystack.find(needle) if needle else -1
        if pos < 0:
            for tok in tokens:
                pos = haystack.find(tok.lower())
                if pos >= 0:
                    break
        if pos < 0:
            return text[:160]
        start = max(0, pos - 60)
        end = min(len(text), pos + 100)
        snippet = text[start:end].strip()
        if start > 0:
            snippet = "..." + snippet
        if end < len(text):
            snippet = snippet + "..."
        return snippet

    def search(self, query, scope=None, limit=8, **kwargs) -> list:
        if "max_results" in kwargs and kwargs["max_results"] is not None:
            limit = kwargs["max_results"]
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 8
        if limit <= 0:
            limit = 8
        limit = min(limit, 50)
        raw_query = "" if query is None else str(query)
        if not raw_query.strip():
            return []
        tokens = _TOKEN_RE.findall(raw_query)
        scope_value = None
        if scope is not None:
            scope_value = str(scope).strip().lower() or None

        with self._locked():
            con = self._connect()
            try:
                disk = self._reconcile_locked(con)
                con.commit()
                rows = []
                if tokens:
                    fts_query = " OR ".join(
                        '"' + tok.replace('"', '""') + '"' for tok in tokens
                    )
                    sql = (
                        "SELECT m.id, m.scope, m.slug, m.title, m.tags, "
                        "m.pinned, m.source, m.created_at, m.updated_at, "
                        "snippet(memories_fts, 4, '', '', '...', 16) AS snippet, "
                        "bm25(memories_fts, 0.0, 2.0, 5.0, 3.0, 1.0) AS score "
                        "FROM memories_fts "
                        "JOIN memories_meta m ON m.id = memories_fts.id "
                        "WHERE memories_fts MATCH ?"
                    )
                    params: list = [fts_query]
                    if scope_value:
                        sql += " AND m.scope = ?"
                        params.append(scope_value)
                    sql += " ORDER BY score ASC LIMIT ?"
                    params.append(limit)
                    try:
                        rows = con.execute(sql, params).fetchall()
                    except sqlite3.Error:
                        rows = []
                if rows:
                    results = []
                    for row in rows:
                        results.append(
                            {
                                "id": row["id"],
                                "scope": row["scope"],
                                "slug": row["slug"],
                                "title": row["title"],
                                "tags": _tags_from_text(row["tags"]),
                                "pinned": bool(row["pinned"]),
                                "source": row["source"] or "",
                                "created_at": row["created_at"] or "",
                                "updated_at": row["updated_at"] or "",
                                "snippet": re.sub(r"\s+", " ", row["snippet"] or "").strip(),
                                "score": float(row["score"]),
                                "body": disk.get(row["id"], {}).get("body", ""),
                                "content": disk.get(row["id"], {}).get("body", ""),
                            }
                        )
                    return results

                # Fallback: case-insensitive substring match. Never raises
                # for punctuation-heavy queries such as ``foo-bar`` or ``c++``.
                phrase = raw_query.strip().strip("\"'").lower()
                scored = []
                for record in disk.values():
                    if scope_value and record["scope"] != scope_value:
                        continue
                    title_l = record["title"].lower()
                    tags_l = " ".join(record["tags"]).lower()
                    body_l = record["body"].lower()
                    id_l = record["id"].lower()
                    haystack = f"{title_l} {tags_l} {body_l} {id_l}"
                    score = 0
                    if phrase and phrase in haystack:
                        score += 10
                        if phrase in title_l:
                            score += 10
                        if phrase in tags_l:
                            score += 6
                        if phrase in body_l:
                            score += 3
                    def _has_token(field: str, tok_l: str) -> bool:
                        return (
                            re.search(
                                r"(?<![A-Za-z0-9_])"
                                + re.escape(tok_l)
                                + r"(?![A-Za-z0-9_])",
                                field,
                            )
                            is not None
                        )

                    token_hits = 0
                    for tok in tokens:
                        tok_l = tok.lower()
                        if _has_token(title_l, tok_l):
                            token_hits += 1
                            score += 5
                        if _has_token(tags_l, tok_l):
                            token_hits += 1
                            score += 3
                        if _has_token(body_l, tok_l):
                            token_hits += 1
                            score += 1
                        if _has_token(id_l, tok_l):
                            score += 2
                    all_tokens = bool(tokens) and all(
                        _has_token(haystack, tok.lower()) for tok in tokens
                    )
                    if score == 0 and not all_tokens:
                        continue
                    if not (phrase and phrase in haystack) and not all_tokens:
                        # Require at least title/tag token evidence when the
                        # body only mentions a stray short token like ``c``.
                        if not (
                            any(_has_token(title_l, tok.lower()) for tok in tokens)
                            or any(_has_token(tags_l, tok.lower()) for tok in tokens)
                        ):
                            continue
                    scored.append((score, record))
                scored.sort(key=lambda item: (-item[0], item[1]["scope"], item[1]["id"]))
                results = []
                for score, record in scored[:limit]:
                    results.append(
                        {
                            "id": record["id"],
                            "scope": record["scope"],
                            "slug": record["slug"],
                            "title": record["title"],
                            "tags": list(record["tags"]),
                            "pinned": bool(record["pinned"]),
                            "source": record["source"],
                            "created_at": record["created_at"],
                            "updated_at": record["updated_at"],
                            "snippet": self._fallback_snippet(record["body"], phrase, tokens),
                            "score": -float(score),
                            "body": record["body"],
                            "content": record["body"],
                        }
                    )
                return results
            finally:
                con.close()

    # -- status ----------------------------------------------------------
    def status(self) -> dict:
        records = self.list()
        counts: dict = {}
        for record in records:
            counts[record["scope"]] = counts.get(record["scope"], 0) + 1
        pinned_cache = self.home / "pinned-cache.md"
        last_sync = None
        if pinned_cache.is_file():
            last_sync = _mtime_iso(pinned_cache)
        return {
            "loom_home": str(self.home),
            "total_memories": len(records),
            "pinned_count": sum(1 for r in records if r["pinned"]),
            "counts_by_scope": dict(sorted(counts.items())),
            "scopes": sorted(counts),
            "last_sync": last_sync,
        }

    context_status = status

    # Verbose aliases mirroring the MCP tool names.
    save_memory = save
    get_memory = get
    delete_memory = delete
    search_memories = search
    remove_memory = delete


Store = MemoryStore




