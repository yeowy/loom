# loom

Shared global context and live cross-harness memory for five
coding-agent harnesses: `claude`, `agy`, `codex`, `pi`, and `muse`.

`loom` is a zero-dependency Python 3.13 CLI plus a stdio MCP server. One
set of plain Markdown files under `~/.loom/` is the single source of truth:

- `loom sync` renders `~/.loom/global.md` + a thin per-harness adapter +
  a capped pinned-memory cache into every harness's startup file.
- Memories are Markdown files with frontmatter, indexed by SQLite FTS5
  (BM25). Manual edits to the `.md` files are picked up automatically.
- Every harness reads and writes the same memories live through the MCP
  tools (`memory_search`, `memory_get`, `memory_list`, `memory_save`,
  `memory_delete`, `context_status`), so a fact saved in one harness is
  searchable in the others immediately.

## Install

No packages to install — Python 3.13 standard library only. Put the two
entrypoints on your `PATH` with symlinks:

```sh
mkdir -p ~/.local/bin
ln -s ~/loom/bin/loom ~/.local/bin/loom
ln -s ~/loom/bin/loom-mcp ~/.local/bin/loom-mcp
```

Create the data skeleton (never overwrites existing files; `--force` does):

```sh
loom init
```

## CLI

```sh
loom init [--force]                       # create ~/.loom skeleton
loom search <query> [--scope S] [--limit N] [--json]
loom get <id> [--json]                    # <id> is <scope>/<slug>
loom list [--scope S] [--tag T] [--pinned] [--json]
loom save --scope S --title T [--slug SLUG | --id ID] [--tags a,b]
          [--pinned] [--source H] [-f FILE | <content>]   # default: stdin
loom delete <id>
loom pin <id>  |  loom unpin <id>         # flips pinned, then syncs
loom sync [--dry-run] [--no-hooks] [--json]
loom import-claude [--source-dir DIR] [--overwrite] [--dry-run] [--json]
loom status [--json]
loom reindex                              # rebuild the FTS5 index
```

Data location defaults to `~/.loom/`; override with `--home DIR` or the
`LOOM_HOME` environment variable. Set `LOOM_NO_AUTO_SYNC=1` to stop the MCP
server from auto-syncing after pinned saves/deletes.

## MCP registration

The server is `loom-mcp` (stdio, newline-delimited JSON-RPC 2.0; it also
answers `Content-Length`-framed requests in kind). Register it once per
harness with that harness's source tag:

**Claude Code** (user scope):

```sh
claude mcp add --scope user loom -- loom-mcp --harness claude
```

**Codex**:

```sh
codex mcp add loom -- loom-mcp --harness codex
```

**Pi** (writes `~/.pi/agent/mcp.json`):

```sh
pi mcp add loom -- loom-mcp --harness pi
```

**Agy**:

```sh
agy mcp add loom -- loom-mcp --harness agy
```

**Muse** (user scope, in `mcpServers` settings):

```sh
muse mcp add loom --user -- loom-mcp --harness muse
```

If `loom-mcp` is not on `PATH`, use the absolute path `~/loom/bin/loom-mcp`
as the command in each snippet. After registering, `loom sync` renders the
shared context into each harness (below), and the MCP tools above are live.

## Data layout

```
~/.loom/
  global.md            # shared workspace map, orchestration policy, guardrails
  adapters/            # thin per-harness deltas: claude/agy/codex/pi/muse.md
  memories/<scope>/<slug>.md   # plain Markdown + frontmatter memories
  pinned-cache.md      # generated; pinned memories, capped at 80 lines
  index.sqlite         # generated FTS5 index (WAL); safe to delete/rebuild
  .lock                # flock file serializing writes
```

Rendered startup files: Claude `~/.claude/CLAUDE.md`, Agy
`~/.gemini/config/plugins/ds-orchestrator/rules/00-orchestrator.md` (whose
`session-start` hook also keeps `20-claude-md.md` synced), Codex
`~/.codex/AGENTS.md`, Pi `~/.pi/agent/AGENTS.md`, and Muse
`~/.loom/rendered/muse.md` (Muse also reads `~/.claude/CLAUDE.md`
interactively, so loom never rewrites Muse settings).

Memory files look like:

```markdown
---
id: global/git-workflow
scope: global
title: Confirm before force-pushing
tags: [git, workflow]
pinned: false
source: claude
created_at: 2026-12-09T08:00:00Z
updated_at: 2026-12-09T08:00:00Z
---

Always confirm before force-pushing to shared branches...
```

Existing Claude notes import read-only (scope inferred from the project
directory name; `MEMORY.md` index files skipped):

```sh
loom import-claude
```

## Workspace and worker isolation

`loom sync` only ever writes the harness startup files listed above plus
`~/.loom/pinned-cache.md` — it never writes `AGENTS.md` or other files into
project checkouts. Workers delegated by an orchestrator share the same
`~/.loom/` memory store through MCP, while their own project directories
stay untouched.

## Development

```sh
python3 -m unittest discover -s tests -v && ./bin/loom --help >/dev/null
```

Structure: `loom_cli/store.py` (Markdown store + FTS5/BM25),
`loom_cli/sync.py` (startup-file renderer), `loom_cli/importer.py`
(Claude memory import), `loom_cli/mcp_server.py` (stdio MCP server),
`loom_cli/cli.py` (argparse CLI). Tests always run in temporary
directories and never touch real harness files.
