"""Minimal MCP server over stdio (JSON-RPC 2.0) for loom memory.

Supports newline-delimited JSON (the standard MCP stdio transport) and
auto-detects LSP-style ``Content-Length:`` framing, replying in the same
framing as the request. Nothing except JSON-RPC messages is ever written
to stdout; diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys

from .store import MemoryStore, sanitize_component, slugify

__all__ = [
    "MCPServer",
    "LoomMCPServer",
    "TOOLS",
    "serve",
    "main",
]

SERVER_VERSION = "0.1.0"
_DEFAULT_PROTOCOL = "2024-11-05"

TOOLS = [
    {
        "name": "memory_search",
        "description": "Search loom memories by relevance (FTS5 BM25).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "scope": {"type": "string", "description": "Optional scope filter."},
                "limit": {
                    "type": "integer",
                    "default": 8,
                    "maximum": 50,
                    "description": "Maximum results (default 8, max 50).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_get",
        "description": "Fetch one memory by id (``<scope>/<slug>``).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Memory id, e.g. global/git-workflow."},
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_list",
        "description": "List memories, optionally filtered by scope, tag, or pinned state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string"},
                "tag": {"type": "string"},
                "pinned_only": {"type": "boolean", "default": False},
            },
            "required": [],
        },
    },
    {
        "name": "memory_save",
        "description": "Create or update a memory. Derives the id from slug/title when omitted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "scope": {"type": "string"},
                "slug": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "pinned": {"type": "boolean", "default": False},
            },
            "required": ["scope", "title", "content"],
        },
    },
    {
        "name": "memory_delete",
        "description": "Delete a memory by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "context_status",
        "description": "Report loom home, memory counts by scope, and last sync time.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
]


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _ToolError(Exception):
    pass


def _auto_sync_enabled() -> bool:
    return os.environ.get("LOOM_NO_AUTO_SYNC", "").strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    )


def _require_str(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _ToolError(f"{key} is required and must be a non-empty string")
    return value


def _optional_str(args: dict, key: str):
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _ToolError(f"{key} must be a string")
    return value


def _coerce_limit(value) -> int:
    if value is None:
        return 8
    if isinstance(value, bool):
        raise _ToolError("limit must be an integer")
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise _ToolError("limit must be an integer")
    return max(1, min(limit, 50))


def _coerce_bool_arg(value, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1", "on"):
            return True
        if lowered in ("false", "no", "0", "off", ""):
            return False
    raise _ToolError(f"{key} must be a boolean")


class MCPServer:
    """JSON-RPC 2.0 MCP server dispatching loom memory tools."""

    def __init__(self, loom_home=None, harness=None, store=None, **kwargs):
        if harness is None:
            harness = kwargs.get("source") or kwargs.get("default_source")
        if loom_home is None:
            loom_home = kwargs.get("home") or kwargs.get("path")
        self.harness = harness
        self.store = store or MemoryStore(loom_home)
        self.loom_home = self.store.home

    # -- framing ---------------------------------------------------------
    @staticmethod
    def _read_exact(stream, n: int) -> bytes:
        chunks = []
        remaining = n
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_message(self, stream):
        """Return ``(payload_bytes, framing)`` or ``(None, framing)`` at EOF."""
        while True:
            line = stream.readline()
            if not line:
                return None, "ndjson"
            if isinstance(line, str):
                line_bytes = line.encode("utf-8")
            else:
                line_bytes = line
            stripped = line_bytes.strip()
            if not stripped:
                continue
            lowered = stripped.lower()
            if lowered.startswith(b"content-"):
                # Header block: read until a blank line, then the body.
                length = None
                current = stripped
                while True:
                    if current.lower().startswith(b"content-length:"):
                        try:
                            length = int(current.split(b":", 1)[1].strip())
                        except ValueError:
                            length = None
                    next_line = stream.readline()
                    if not next_line:
                        return None, "length"
                    if isinstance(next_line, str):
                        next_line = next_line.encode("utf-8")
                    if not next_line.strip():
                        break
                    current = next_line.strip()
                if length is None:
                    continue
                body = self._read_exact(stream, length)
                return body, "length"
            return stripped, "ndjson"

    @staticmethod
    def _write_message(stream, payload: dict, framing: str) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if framing == "length":
            data = b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
        else:
            data = body + b"\n"
        try:
            stream.write(data)
            stream.flush()
        except TypeError:
            # Text stream fallback (in-process tests).
            stream.write(data.decode("utf-8"))
            stream.flush()

    # -- dispatch --------------------------------------------------------
    @staticmethod
    def _result(msg_id, result) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id, code: int, message: str) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": code, "message": message},
        }

    def handle_message(self, message):
        """Handle one decoded JSON-RPC message; None means no response."""
        if not isinstance(message, dict):
            return self._error(None, -32600, "Invalid Request: expected an object")
        method = message.get("method")
        has_id = "id" in message
        msg_id = message.get("id")
        if isinstance(method, str) and method.startswith("notifications/"):
            return None
        if not has_id:
            # A request without an id is a notification: never respond.
            return None
        if not isinstance(method, str) or not method:
            return self._error(msg_id, -32600, "Invalid Request: missing method")
        params = message.get("params")
        if params is None:
            params = {}
        try:
            if method == "initialize":
                version = _DEFAULT_PROTOCOL
                if isinstance(params, dict):
                    offered = params.get("protocolVersion")
                    if isinstance(offered, str) and offered.strip():
                        version = offered
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "loom", "version": SERVER_VERSION},
                }
                return self._result(msg_id, result)
            if method == "ping":
                return self._result(msg_id, {})
            if method == "tools/list":
                return self._result(msg_id, {"tools": TOOLS})
            if method == "tools/call":
                return self._result(msg_id, self._call_tool(params))
            raise _RpcError(-32601, f"Method not found: {method}")
        except _RpcError as exc:
            return self._error(msg_id, exc.code, exc.message)
        except Exception as exc:  # never leak a traceback to stdout
            print(f"loom-mcp: internal error handling {method}: {exc}", file=sys.stderr)
            return self._error(msg_id, -32603, f"Internal error: {exc}")

    handle_request = handle_message

    def _maybe_sync(self) -> None:
        if not _auto_sync_enabled():
            return
        try:
            from .sync import sync as _sync

            _sync(loom_home=self.loom_home)
        except Exception as exc:
            print(f"loom-mcp: auto-sync failed: {exc}", file=sys.stderr)

    def _derive_id(self, args: dict) -> str:
        mem_id = _optional_str(args, "id")
        if mem_id:
            scope, slug = mem_id.split("/", 1) if "/" in mem_id else (None, None)
            if scope is None:
                raise _ToolError(f"invalid id: {mem_id!r} (expected <scope>/<slug>)")
            return f"{sanitize_component(scope, 'scope')}/{sanitize_component(slug, 'slug')}"
        scope_raw = _require_str(args, "scope")
        slug_raw = _optional_str(args, "slug")
        scope = sanitize_component(scope_raw, "scope")
        if slug_raw:
            slug = sanitize_component(slug_raw, "slug")
        else:
            slug = slugify(_require_str(args, "title"))
        return f"{scope}/{slug}"

    def _call_tool(self, params) -> dict:
        try:
            if not isinstance(params, dict):
                raise _ToolError("tools/call params must be an object")
            name = params.get("name")
            if not isinstance(name, str) or not name:
                raise _ToolError("tools/call requires a tool name")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise _ToolError("tool arguments must be an object")
            payload = self._dispatch_tool(name, args)
        except _ToolError as exc:
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": False}

    def _dispatch_tool(self, name: str, args: dict):
        if name == "memory_search":
            query = _require_str(args, "query")
            scope = _optional_str(args, "scope")
            limit = _coerce_limit(args.get("limit"))
            return self.store.search(query, scope=scope, limit=limit)
        if name == "memory_get":
            mem_id = _require_str(args, "id")
            record = self.store.get(mem_id)
            if record is None:
                raise _ToolError(f"memory not found: {mem_id}")
            return record
        if name == "memory_list":
            scope = _optional_str(args, "scope")
            tag = _optional_str(args, "tag")
            pinned_only = False
            if args.get("pinned_only") is not None:
                pinned_only = _coerce_bool_arg(args.get("pinned_only"), "pinned_only")
            return self.store.list(scope=scope, tag=tag, pinned_only=pinned_only)
        if name == "memory_save":
            return self._tool_save(args)
        if name == "memory_delete":
            mem_id = _require_str(args, "id")
            existing = self.store.get(mem_id)
            if existing is None:
                raise _ToolError(f"memory not found: {mem_id}")
            was_pinned = bool(existing.get("pinned"))
            deleted = self.store.delete(mem_id)
            if not deleted:
                raise _ToolError(f"memory not found: {mem_id}")
            if was_pinned:
                self._maybe_sync()
            return {"deleted": True, "id": mem_id}
        if name == "context_status":
            return self._status()
        raise _ToolError(f"Unknown tool: {name}")

    def _tool_save(self, args: dict) -> dict:
        mem_id_arg = _optional_str(args, "id")
        scope = _optional_str(args, "scope")
        if scope is None and mem_id_arg and "/" in mem_id_arg:
            # Updates addressed only by id take their scope from the id.
            scope = mem_id_arg.split("/", 1)[0]
        if not isinstance(scope, str) or not scope.strip():
            raise _ToolError("scope is required and must be a non-empty string")
        title = _require_str(args, "title")
        content = _require_str(args, "content")
        slug_arg = _optional_str(args, "slug")
        tags_arg = args.get("tags")
        if tags_arg is not None and not isinstance(tags_arg, list):
            raise _ToolError("tags must be an array of strings")
        pinned = False
        if args.get("pinned") is not None:
            pinned = _coerce_bool_arg(args.get("pinned"), "pinned")

        derived = self._derive_id(
            {"id": mem_id_arg, "scope": scope, "slug": slug_arg, "title": title}
        )
        previous = None
        try:
            previous = self.store.get(derived)
        except ValueError:
            previous = None
        was_pinned = bool(previous.get("pinned")) if previous else False
        existed = previous is not None

        saved = self.store.save(
            id=mem_id_arg,
            scope=scope,
            slug=slug_arg,
            title=title,
            content=content,
            tags=tags_arg,
            pinned=pinned,
            source=self.harness,
        )
        if pinned or (existed and pinned != was_pinned):
            self._maybe_sync()
        return saved

    def _status(self) -> dict:
        status = self.store.status()
        try:
            from .sync import get_last_sync

            last = get_last_sync(self.loom_home)
            if last is not None:
                status["last_sync"] = last
        except Exception:
            pass
        return status

    # -- serve loop ------------------------------------------------------
    def serve(self, instream=None, outstream=None) -> int:
        in_stream = instream if instream is not None else sys.stdin.buffer
        out_stream = outstream if outstream is not None else sys.stdout.buffer
        while True:
            try:
                payload, framing = self._read_message(in_stream)
            except (OSError, ValueError) as exc:
                print(f"loom-mcp: read error: {exc}", file=sys.stderr)
                break
            if payload is None:
                break
            if not payload.strip():
                continue
            try:
                message = json.loads(payload.decode("utf-8", errors="replace"))
            except (ValueError, UnicodeDecodeError) as exc:
                print(f"loom-mcp: ignoring malformed message: {exc}", file=sys.stderr)
                response = self._error(None, -32700, f"Parse error: {exc}")
                self._write_message(out_stream, response, framing)
                continue
            # Batch arrays are not used by MCP clients here; handle the
            # first element defensively and ignore the rest of the batch.
            if isinstance(message, list):
                for item in message:
                    response = self.handle_message(item)
                    if response is not None:
                        self._write_message(out_stream, response, framing)
                continue
            response = self.handle_message(message)
            if response is not None:
                self._write_message(out_stream, response, framing)
        return 0


LoomMCPServer = MCPServer
Server = MCPServer


def serve(loom_home=None, harness=None, instream=None, outstream=None) -> int:
    server = MCPServer(loom_home=loom_home, harness=harness)
    return server.serve(instream=instream, outstream=outstream)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="loom-mcp", description="loom MCP memory server (stdio)")
    parser.add_argument(
        "--harness",
        default=None,
        help="Default source tag for memory_save (claude, agy, codex, pi, muse).",
    )
    parser.add_argument("--home", default=None, help="Override LOOM_HOME.")
    parser.add_argument("--loom-home", dest="home", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    server = MCPServer(loom_home=args.home, harness=args.harness)
    try:
        return server.serve()
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())



