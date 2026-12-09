"""Import existing Claude project memory notes into loom.

Scans ``~/.claude/projects/*/memory/*.md`` read-only and copies the
individual topic notes into ``<LOOM_HOME>/memories/<scope>/``. Source files
are never modified.
"""

from __future__ import annotations

import re
from pathlib import Path

from .store import MemoryStore, parse_frontmatter, slugify

__all__ = [
    "import_claude",
    "import_claude_memories",
    "import_memories",
    "infer_scope",
    "scope_for_project",
]

_HOME_PROJECT_RE = re.compile(r"^-(?:home|Users)-[^-]+-(.+)$")
_GLOBAL_SEGMENTS = frozenset({"claude", ".claude", "-claude"})


def infer_scope(project_dir_name: str) -> str:
    name = str(project_dir_name or "").strip()
    match = _HOME_PROJECT_RE.match(name)
    if not match:
        return "global"
    tail = match.group(1).strip("-")
    if not tail or tail.lower() in _GLOBAL_SEGMENTS:
        return "global"
    scope = slugify(tail)
    return scope if scope and scope != "memory" else "global"


scope_for_project = infer_scope


def _candidate_files(source_dir: Path):
    """Yield ``(project_name, path)`` for memory topic files under source."""
    results = []
    if not source_dir.is_dir():
        return results
    # Standard layout: <source>/<project>/memory/*.md
    projects = sorted(p for p in source_dir.iterdir() if p.is_dir())
    standard = []
    for project in projects:
        memory_dir = project / "memory"
        if memory_dir.is_dir():
            for path in sorted(memory_dir.glob("*.md")):
                standard.append((project.name, path))
    if standard:
        return standard
    # source_dir is a single project directory containing memory/.
    if (source_dir / "memory").is_dir():
        for path in sorted((source_dir / "memory").glob("*.md")):
            results.append((source_dir.name, path))
        return results
    # Last resort: any memory/*.md below the given root.
    seen = set()
    for path in sorted(source_dir.rglob("memory/*.md")):
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        results.append((path.parent.parent.name, path))
    return results


def _non_link_content(body: str) -> str:
    """Body lines with index bullet-link lines removed entirely.

    A ``MEMORY.md`` index line such as ``- [title](note.md) — summary``
    is part of the index even when it carries a short summary, so only
    genuinely separate prose counts as substantial non-link content.
    """
    kept = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^[-*]\s*\[[^\]]*\]\([^)]*\)", stripped):
            continue
        kept.append(stripped)
    return "\n".join(kept)


def _is_substantial(body: str) -> bool:
    remaining = _non_link_content(body)
    return len(remaining) > 200


def _extract_title(meta: dict, body: str, path: Path) -> str:
    for key in ("title", "name", "description"):
        value = str(meta.get(key) or "").strip()
        if value:
            return value
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading
    return path.stem


def import_claude(
    source_dir=None,
    loom_home=None,
    overwrite=False,
    dry_run=False,
    store=None,
    home=None,
    **kwargs,
) -> dict:
    """Import Claude project memory notes into loom.

    Returns ``{"imported": [ids], "skipped": [ids], "count": n,
    "dry_run": bool, ...}``. With ``dry_run=True`` nothing is written.
    Existing ids are skipped unless ``overwrite=True``.
    """
    if source_dir is None:
        source_dir = kwargs.get("source") or kwargs.get("claude_projects_dir")
    if loom_home is None:
        loom_home = home or kwargs.get("loom_home") or kwargs.get("target_home")
    if "overwrite" in kwargs:
        overwrite = kwargs["overwrite"]

    if source_dir is not None:
        source = Path(source_dir).expanduser()
    else:
        source = Path.home() / ".claude" / "projects"

    if store is not None:
        eff_store = store
    elif loom_home is not None:
        eff_store = MemoryStore(Path(loom_home).expanduser())
    else:
        eff_store = MemoryStore()

    imported: list = []
    skipped: list = []
    plans = []  # (mem_id, scope, slug, title, body)

    for project_name, path in _candidate_files(source):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, body = parse_frontmatter(text)
        scope = infer_scope(project_name)
        if path.name == "MEMORY.md" and not _is_substantial(body):
            skipped.append(f"{scope}/MEMORY")
            continue
        slug = slugify(path.stem) if path.name != "MEMORY.md" else slugify("memory")
        # Preserve the filename slug faithfully when it is already clean.
        if re.fullmatch(r"[a-z0-9][a-z0-9_-]*", path.stem.lower()):
            slug = path.stem.lower()
        title = _extract_title(meta, body, path)
        mem_id = f"{scope}/{slug}"
        existing = None
        try:
            existing = eff_store.get(mem_id)
        except ValueError:
            existing = None
        if existing is not None and not overwrite:
            skipped.append(mem_id)
            continue
        plans.append((mem_id, scope, slug, title, body, meta))

    if not dry_run:
        for mem_id, scope, slug, title, body, meta in plans:
            created = str(meta.get("created_at") or "") or None
            eff_store.save(
                id=mem_id,
                scope=scope,
                slug=slug,
                title=title,
                content=body,
                tags=[scope, "imported"] if scope != "imported" else ["imported"],
                pinned=False,
                source="claude-import",
                created_at=created,
            )
            imported.append(mem_id)
    else:
        imported = [plan[0] for plan in plans]

    return {
        "imported": imported,
        "skipped": skipped,
        "count": len(imported),
        "imported_count": len(imported),
        "skipped_count": len(skipped),
        "dry_run": bool(dry_run),
        "overwrite": bool(overwrite),
        "source_dir": str(source),
        "loom_home": str(eff_store.home),
    }


import_claude_memories = import_claude
import_memories = import_claude

