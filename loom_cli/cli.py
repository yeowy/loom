"""Command-line interface for loom."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__
from .store import MemoryStore, default_loom_home

DEFAULT_GLOBAL = """\
# Loom global context

Shared context for every coding-agent harness: `claude`, `agy`,
`codex`, `pi`, and `muse`. This file lives in `~/.loom/` and is rendered by
`loom sync` into each harness's startup file. Edit this file (and the thin
per-harness deltas in `~/.loom/adapters/`), then run `loom sync`; never edit
a rendered startup file directly.

## Layout

- `~/loom/` — the loom code repository (CLI, MCP server, tests).
- `~/.loom/` — loom data: this file, `adapters/`, `memories/`, the
  auto-generated `pinned-cache.md`, and the SQLite FTS5 index.

## Orchestration policy

- The main (user-facing) agent orchestrates: it plans, delegates bounded
  implementation tasks to the harness's default worker, reviews the diff,
  and runs the tests.
- Workers get a self-contained task brief with named files, constraints,
  and the verification command. They do not inherit unstated context.
- Prefer one focused worker per independent task; parallelize only tasks
  that touch disjoint files.

## Guardrails

- Never store secrets, tokens, or credentials in loom memories.
- Do not modify real harness startup files (`~/.claude/`, `~/.codex/`,
  `~/.pi/`, `~/.gemini/`) by hand; change `~/.loom/` and run `loom sync`.
- Pinned memories are scarce: the rendered pinned cache is capped at 80
  lines, so pin only facts every harness needs at startup.

## Memory protocol

Loom memories are plain Markdown files under `~/.loom/memories/<scope>/`,
live across harnesses through the loom MCP server tools:

- `memory_search` — search before repeating work or asking the user.
- `memory_get` / `memory_list` — fetch by id or browse by scope/tag/pinned.
- `memory_save` — save durable facts with a clear scope, title, and tags.
- `memory_delete` — remove stale or wrong memories.
- `context_status` — check totals, scopes, and the last sync time.

The `loom` CLI (`search`, `get`, `list`, `save`, `pin`, `sync`, `status`)
is the fallback when MCP tools are unavailable in a harness.
"""

DEFAULT_ADAPTERS = {
    "claude": """\
# Claude adapter

Rendered to `~/.claude/CLAUDE.md` by `loom sync`. Use the loom MCP tools
(`memory_search`, `memory_save`, and friends) for shared memory, and
`loom import-claude` once to import existing `~/.claude/projects/*/memory/`
notes into `~/.loom/memories/`.
""",
    "agy": """\
# Agy adapter

Rendered to the ds-orchestrator plugin rules file under
`~/.gemini/config/plugins/ds-orchestrator/rules/` by `loom sync`.
Agy tool names differ per plugin; translate intents ("read file", "edit
file", "run command") to the tools Agy actually exposes in the session.
The plugin's `session-start` hook keeps `20-claude-md.md` in step;
`loom sync` pipes `{}` to it unless `--no-hooks` is passed.
""",
    "codex": """\
# Codex adapter

Rendered to `~/.codex/AGENTS.md` by `loom sync`. Prefer the loom MCP
tools for shared memory; fall back to the `loom` CLI when they are not
registered in the session.
""",
    "pi": """\
# Pi adapter

Rendered to `~/.pi/agent/AGENTS.md` by `loom sync`. Prefer the loom MCP
tools for shared memory; fall back to the `loom` CLI when they are not
registered in the session.
""",
    "muse": """\
# Muse adapter

Muse reads `~/.claude/CLAUDE.md` interactively on its own, so loom does
not clobber Muse settings. The rendered copy at
`~/.loom/rendered/muse.md` is for reference and testing.
""",
}

HARNESS_NAMES = ("claude", "agy", "codex", "pi", "muse")


def _loom_home(args) -> Path:
    raw = getattr(args, "home", None) or os.environ.get("LOOM_HOME")
    return Path(raw).expanduser() if raw else default_loom_home()


def _store(args) -> MemoryStore:
    return MemoryStore(_loom_home(args))


def _run_sync(loom_home: Path, respect_env: bool = True) -> None:
    if respect_env and os.environ.get("LOOM_NO_AUTO_SYNC", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    try:
        from .sync import sync

        sync(loom_home=loom_home)
    except Exception as exc:  # sync failure must not hide the save/delete
        print(f"loom: warning: sync failed: {exc}", file=sys.stderr)


def _dump_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# -- subcommands ---------------------------------------------------------

def cmd_init(args) -> int:
    home = _loom_home(args)
    (home / "adapters").mkdir(parents=True, exist_ok=True)
    (home / "memories").mkdir(parents=True, exist_ok=True)
    written = []
    kept = []

    def place(path: Path, content: str) -> None:
        if path.exists() and not args.force:
            kept.append(str(path))
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(str(path))

    place(home / "global.md", DEFAULT_GLOBAL)
    for harness in HARNESS_NAMES:
        place(home / "adapters" / f"{harness}.md", DEFAULT_ADAPTERS[harness])

    if getattr(args, "json", False):
        _dump_json(
            {"loom_home": str(home), "written": written, "kept": kept, "force": bool(args.force)}
        )
    else:
        for path in written:
            print(f"created {path}")
        for path in kept:
            print(f"kept {path}")
        print(f"loom home ready at {home}")
    return 0


def cmd_search(args) -> int:
    query = " ".join(args.query) if isinstance(args.query, list) else str(args.query)
    results = _store(args).search(query, scope=args.scope, limit=args.limit)
    if args.json:
        _dump_json(results)
    elif not results:
        print("No results.")
    else:
        for result in results:
            print(f"{result['id']} \u2014 {result['title']}")
            if result.get("snippet"):
                print(f"  {result['snippet']}")
    return 0


def cmd_get(args) -> int:
    record = _store(args).get(args.id)
    if record is None:
        print(f"loom: memory not found: {args.id}", file=sys.stderr)
        return 1
    if args.json:
        _dump_json(record)
    else:
        print(f"id: {record['id']}")
        print(f"title: {record['title']}")
        print(f"scope: {record['scope']}")
        print(f"tags: [{', '.join(record['tags'])}]")
        print(f"pinned: {str(record['pinned']).lower()}")
        print(f"source: {record['source']}")
        print(f"updated_at: {record['updated_at']}")
        print()
        print(record["body"], end="" if record["body"].endswith("\n") else "\n")
    return 0


def cmd_list(args) -> int:
    records = _store(args).list(scope=args.scope, tag=args.tag, pinned_only=args.pinned)
    if args.json:
        _dump_json(records)
    elif not records:
        print("No memories.")
    else:
        for record in records:
            marker = " [pinned]" if record["pinned"] else ""
            print(f"{record['id']} \u2014 {record['title']}{marker}")
    return 0


def cmd_save(args) -> int:
    if args.file:
        content = Path(args.file).expanduser().read_text(encoding="utf-8")
    elif args.content:
        content = " ".join(args.content)
    else:
        content = sys.stdin.read()
    tags = None
    if args.tags:
        tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    store = _store(args)
    saved = store.save(
        id=args.mem_id,
        scope=args.scope,
        slug=args.slug,
        title=args.title,
        content=content,
        tags=tags,
        pinned=True if args.pinned else None,
        source=args.source or "cli",
    )
    if args.json:
        _dump_json(saved)
    else:
        print(saved["id"])
    if args.pinned:
        _run_sync(_loom_home(args))
    return 0


def cmd_delete(args) -> int:
    store = _store(args)
    existing = store.get(args.id)
    if existing is None:
        print(f"loom: memory not found: {args.id}", file=sys.stderr)
        return 1
    was_pinned = bool(existing.get("pinned"))
    if not store.delete(args.id):
        print(f"loom: memory not found: {args.id}", file=sys.stderr)
        return 1
    print(f"deleted {args.id}")
    if was_pinned:
        _run_sync(_loom_home(args))
    return 0


def _cmd_set_pinned(args, pinned: bool) -> int:
    store = _store(args)
    record = store.get(args.id)
    if record is None:
        print(f"loom: memory not found: {args.id}", file=sys.stderr)
        return 1
    store.set_pinned(args.id, pinned)
    print(f"{'pinned' if pinned else 'unpinned'} {args.id}")
    _run_sync(_loom_home(args), respect_env=False)
    return 0


def cmd_pin(args) -> int:
    return _cmd_set_pinned(args, True)


def cmd_unpin(args) -> int:
    return _cmd_set_pinned(args, False)


def cmd_sync(args) -> int:
    from .sync import sync

    home = _loom_home(args)
    results = sync(
        loom_home=home,
        dry_run=bool(args.dry_run),
        run_hooks=False if args.no_hooks else None,
    )
    payload = {
        "targets": {name: dict(info) for name, info in results.items()},
        "changed": [name for name, info in results.items() if info.get("changed")],
        "dry_run": bool(args.dry_run),
    }
    if args.json:
        _dump_json(payload)
    else:
        for name, info in results.items():
            if info.get("changed"):
                status = "would change" if args.dry_run else "changed"
            else:
                status = "unchanged"
            print(f"{name}: {status} ({info.get('path', '')})")
    return 0


def cmd_import_claude(args) -> int:
    from .importer import import_claude

    result = import_claude(
        source_dir=args.source_dir,
        loom_home=_loom_home(args),
        overwrite=bool(args.overwrite),
        dry_run=bool(args.dry_run),
    )
    if args.json:
        _dump_json(result)
    else:
        for mem_id in result["imported"]:
            print(mem_id)
        prefix = "(dry-run) " if args.dry_run else ""
        print(
            f"{prefix}imported {result['imported_count']} memory(ies), "
            f"skipped {result['skipped_count']}"
        )
    return 0


def cmd_status(args) -> int:
    from .sync import get_last_sync

    home = _loom_home(args)
    status = MemoryStore(home).status()
    last = get_last_sync(home)
    if last is not None:
        status["last_sync"] = last
    if args.json:
        _dump_json(status)
    else:
        print(f"loom_home: {status['loom_home']}")
        print(f"total_memories: {status['total_memories']}")
        print(f"pinned_count: {status['pinned_count']}")
        print(f"scopes: {', '.join(status['scopes']) or '(none)'}")
        for scope in status["scopes"]:
            print(f"  {scope}: {status['counts_by_scope'][scope]}")
        print(f"last_sync: {status['last_sync'] or 'none'}")
    return 0


def cmd_reindex(args) -> int:
    count = _store(args).reindex()
    print(f"reindexed {count} memories")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--home",
        default=argparse.SUPPRESS,
        help="Override LOOM_HOME (default ~/.loom).",
    )
    parent.add_argument("--loom-home", dest="home", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        prog="loom",
        description="Shared global context and live memory across coding-agent harnesses.",
    )
    parser.add_argument("--home", default=None, help="Override LOOM_HOME (default ~/.loom).")
    parser.add_argument("--loom-home", dest="home", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--version", action="version", version=f"loom {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p_init = sub.add_parser("init", parents=[parent], help="Create the ~/.loom skeleton.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing files.")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_search = sub.add_parser("search", parents=[parent], help="Search memories.")
    p_search.add_argument("query", nargs="+", help="Search query.")
    p_search.add_argument("--scope", default=None)
    p_search.add_argument("--limit", type=int, default=8)
    p_search.add_argument("--json", action="store_true")
    p_search.set_defaults(func=cmd_search)

    p_get = sub.add_parser("get", parents=[parent], help="Print one memory.")
    p_get.add_argument("id")
    p_get.add_argument("--json", action="store_true")
    p_get.set_defaults(func=cmd_get)

    p_list = sub.add_parser("list", parents=[parent], help="List memories.")
    p_list.add_argument("--scope", default=None)
    p_list.add_argument("--tag", default=None)
    p_list.add_argument("--pinned", action="store_true")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_save = sub.add_parser("save", parents=[parent], help="Save a memory.")
    p_save.add_argument("--scope", required=True)
    p_save.add_argument("--title", required=True)
    p_save.add_argument("--slug", default=None)
    p_save.add_argument("--id", dest="mem_id", default=None)
    p_save.add_argument("--tags", default=None, help="Comma-separated tags.")
    p_save.add_argument("--pinned", action="store_true")
    p_save.add_argument("--source", default=None)
    p_save.add_argument("-f", "--file", dest="file", default=None, help="Read content from FILE.")
    p_save.add_argument("--json", action="store_true")
    p_save.add_argument("content", nargs="*", help="Content (default: read stdin).")
    p_save.set_defaults(func=cmd_save)

    p_delete = sub.add_parser("delete", parents=[parent], help="Delete a memory.")
    p_delete.add_argument("id")
    p_delete.set_defaults(func=cmd_delete)

    p_pin = sub.add_parser("pin", parents=[parent], help="Pin a memory and sync.")
    p_pin.add_argument("id")
    p_pin.set_defaults(func=cmd_pin)

    p_unpin = sub.add_parser("unpin", parents=[parent], help="Unpin a memory and sync.")
    p_unpin.add_argument("id")
    p_unpin.set_defaults(func=cmd_unpin)

    p_sync = sub.add_parser("sync", parents=[parent], help="Render startup files for all harnesses.")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--no-hooks", action="store_true")
    p_sync.add_argument("--json", action="store_true")
    p_sync.set_defaults(func=cmd_sync)

    p_import = sub.add_parser(
        "import-claude", parents=[parent], help="Import Claude project memory notes."
    )
    p_import.add_argument("--source-dir", default=None)
    p_import.add_argument("--overwrite", action="store_true")
    p_import.add_argument("--dry-run", action="store_true")
    p_import.add_argument("--json", action="store_true")
    p_import.set_defaults(func=cmd_import_claude)

    p_status = sub.add_parser("status", parents=[parent], help="Show loom status.")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_reindex = sub.add_parser("reindex", parents=[parent], help="Rebuild the FTS5 index.")
    p_reindex.set_defaults(func=cmd_reindex)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 2
    try:
        return int(func(args))
    except BrokenPipeError:
        return 0
    except (ValueError, OSError) as exc:
        print(f"loom: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())



