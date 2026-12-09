import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MCP_BIN = REPO / "bin" / "loom-mcp"


class McpClient:
    """Lockstep NDJSON client for the stdio MCP server."""

    def __init__(self, argv, env):
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._next_id = 0

    def _read_line(self):
        ready, _, _ = select.select([self.proc.stdout], [], [], 10)
        if not ready:
            raise AssertionError("timed out waiting for MCP server response")
        line = self.proc.stdout.readline()
        if not line:
            err = ""
            try:
                err = self.proc.stderr.read()
            except Exception:
                pass
            raise AssertionError(f"MCP server closed stdout unexpectedly: {err}")
        return line

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        if "id" not in message:
            return None
        return json.loads(self._read_line())

    def send_raw(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return json.loads(self._read_line())

    def request(self, method, params=None):
        self._next_id += 1
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            message["params"] = params
        response = self.send(message)
        self.assert_id = self._next_id
        return response

    def notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        return self.send(message)

    def call_tool(self, name, arguments=None):
        return self.request(
            "tools/call", {"name": name, "arguments": arguments or {}}
        )

    def tool_payload(self, response):
        result = response["result"]
        if result["isError"]:
            raise AssertionError(f"expected tool success, got: {result}")
        return json.loads(result["content"][0]["text"])

    def tool_error_text(self, response):
        result = response["result"]
        if not result["isError"]:
            raise AssertionError(f"expected tool error, got: {result}")
        return result["content"][0]["text"]

    def close(self):
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except Exception:
                pass


class TestMcp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "fakehome"
        self.fake_home.mkdir()
        self.loom_home = self.fake_home / ".loom"
        self.env = dict(
            os.environ,
            HOME=str(self.fake_home),
            LOOM_HOME=str(self.loom_home),
            LOOM_NO_AUTO_SYNC="1",
        )
        self.clients = []
        self.addCleanup(self._close_all)

    def _close_all(self):
        for client in self.clients:
            client.close()

    def start_client(self, env=None, harness="claude"):
        argv = [sys.executable, str(MCP_BIN), "--home", str(self.loom_home)]
        if harness:
            argv += ["--harness", harness]
        client = McpClient(argv, env or self.env)
        self.clients.append(client)
        return client

    def test_initialize_ping_and_tools_list(self):
        client = self.start_client()
        resp = client.request(
            "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}}
        )
        result = resp["result"]
        self.assertEqual(resp["id"], 1)
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(result["serverInfo"]["name"], "loom")
        self.assertEqual(result["serverInfo"]["version"], "0.1.0")

        client.notify("notifications/initialized")
        # The notification must produce no response: the next line belongs
        # to this ping, with ping's id.
        ping = client.request("ping")
        self.assertEqual(ping["id"], 2)
        self.assertEqual(ping["result"], {})

        listing = client.request("tools/list")
        tools = {t["name"]: t for t in listing["result"]["tools"]}
        self.assertEqual(
            set(tools),
            {"memory_search", "memory_get", "memory_list",
             "memory_save", "memory_delete", "context_status"},
        )
        self.assertEqual(tools["memory_search"]["inputSchema"]["required"], ["query"])
        self.assertEqual(tools["memory_get"]["inputSchema"]["required"], ["id"])
        self.assertEqual(
            tools["memory_save"]["inputSchema"]["required"],
            ["scope", "title", "content"],
        )
        self.assertEqual(tools["memory_delete"]["inputSchema"]["required"], ["id"])
        self.assertEqual(tools["context_status"]["inputSchema"]["required"], [])
        for tool in tools.values():
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertIn("description", tool)

    def test_initialize_default_version(self):
        client = self.start_client()
        resp = client.request("initialize", {})
        self.assertEqual(resp["result"]["protocolVersion"], "2024-11-05")

    def test_all_six_tools_round_trip(self):
        client = self.start_client()
        client.request("initialize", {"protocolVersion": "2024-11-05"})

        saved = client.tool_payload(client.call_tool("memory_save", {
            "scope": "global",
            "title": "Git workflow ask first",
            "content": "Confirm before force-pushing to shared branches.\n",
            "tags": ["git", "workflow"],
        }))
        self.assertEqual(saved["id"], "global/git-workflow-ask-first")
        self.assertEqual(saved["source"], "claude")  # --harness default tag
        self.assertFalse(saved["pinned"])

        client.tool_payload(client.call_tool("memory_save", {
            "scope": "app",
            "slug": "cap-workers",
            "title": "Cap MyApp e2e workers",
            "content": "Cap e2e workers at two.\n",
            "tags": ["app", "e2e"],
            "pinned": True,
        }))

        found = client.tool_payload(client.call_tool("memory_search", {
            "query": "git workflow",
        }))
        self.assertEqual(found[0]["id"], "global/git-workflow-ask-first")
        scoped = client.tool_payload(client.call_tool("memory_search", {
            "query": "workers", "scope": "app", "limit": 5,
        }))
        self.assertEqual([r["id"] for r in scoped], ["app/cap-workers"])

        got = client.tool_payload(client.call_tool("memory_get", {
            "id": "app/cap-workers",
        }))
        self.assertEqual(got["title"], "Cap MyApp e2e workers")
        self.assertTrue(got["pinned"])

        listed = client.tool_payload(client.call_tool("memory_list", {}))
        self.assertEqual(len(listed), 2)
        by_tag = client.tool_payload(client.call_tool("memory_list", {"tag": "e2e"}))
        self.assertEqual([r["id"] for r in by_tag], ["app/cap-workers"])
        pinned = client.tool_payload(
            client.call_tool("memory_list", {"pinned_only": True})
        )
        self.assertEqual([r["id"] for r in pinned], ["app/cap-workers"])
        by_scope = client.tool_payload(
            client.call_tool("memory_list", {"scope": "global"})
        )
        self.assertEqual([r["id"] for r in by_scope], ["global/git-workflow-ask-first"])

        status = client.tool_payload(client.call_tool("context_status", {}))
        self.assertEqual(status["loom_home"], str(self.loom_home))
        self.assertEqual(status["total_memories"], 2)
        self.assertEqual(status["pinned_count"], 1)
        self.assertEqual(status["counts_by_scope"], {"app": 1, "global": 1})
        self.assertEqual(status["scopes"], ["app", "global"])
        self.assertIn("last_sync", status)

        # Saving with an explicit id updates in place.
        updated = client.tool_payload(client.call_tool("memory_save", {
            "id": "global/git-workflow-ask-first",
            "scope": "global",
            "title": "Git workflow ask first",
            "content": "Confirm before force-pushing to any shared branch.\n",
        }))
        self.assertEqual(updated["id"], "global/git-workflow-ask-first")
        self.assertIn("any shared branch", updated["body"])

        # An id-addressed save may omit scope; it is taken from the id.
        by_id_only = client.tool_payload(client.call_tool("memory_save", {
            "id": "global/git-workflow-ask-first",
            "title": "Git workflow ask first",
            "content": "Confirm before force-pushing to any shared branch, always.\n",
        }))
        self.assertEqual(by_id_only["scope"], "global")

        deleted = client.tool_payload(client.call_tool("memory_delete", {
            "id": "app/cap-workers",
        }))
        self.assertTrue(deleted["deleted"])
        error_text = client.tool_error_text(client.call_tool("memory_get", {
            "id": "app/cap-workers",
        }))
        self.assertIn("not found", error_text)

    def test_error_handling(self):
        client = self.start_client()
        bad_method = client.request("nope/method", {})
        self.assertEqual(bad_method["error"]["code"], -32601)
        self.assertEqual(bad_method["id"], client.assert_id)

        self.assertIn("Unknown tool", client.tool_error_text(
            client.call_tool("memory_nope", {})))
        self.assertIn("id is required", client.tool_error_text(
            client.call_tool("memory_get", {})))
        self.assertIn("query is required", client.tool_error_text(
            client.call_tool("memory_search", {})))
        self.assertIn("content is required", client.tool_error_text(
            client.call_tool("memory_save", {"scope": "global", "title": "T"})))
        self.assertIn("not found", client.tool_error_text(
            client.call_tool("memory_delete", {"id": "global/missing"})))

        parse_error = client.send_raw("this is not json")
        self.assertIsNone(parse_error["id"])
        self.assertEqual(parse_error["error"]["code"], -32700)

        # The server survives all of the above.
        ping = client.request("ping")
        self.assertEqual(ping["result"], {})

    def test_content_length_framing(self):
        proc = subprocess.Popen(
            [sys.executable, str(MCP_BIN), "--home", str(self.loom_home)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        def _cleanup_proc():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except Exception:
                    pass

        self.addCleanup(_cleanup_proc)

        def framed(message):
            body = json.dumps(message).encode("utf-8")
            proc.stdin.write(
                b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
            )
            proc.stdin.flush()
            header = b""
            while not header.endswith(b"\r\n\r\n"):
                chunk = proc.stdout.read(1)
                self.assertTrue(chunk, "framed server closed stdout")
                header += chunk
            length = int(header.split(b":", 1)[1].split(b"\r")[0].strip())
            payload = proc.stdout.read(length)
            self.assertEqual(len(payload), length)
            return json.loads(payload)

        init = framed({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        listing = framed({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(listing["id"], 2)
        self.assertEqual(len(listing["result"]["tools"]), 6)
        proc.stdin.close()
        proc.wait(timeout=5)

    def test_pinned_save_auto_syncs(self):
        env = dict(self.env)
        env.pop("LOOM_NO_AUTO_SYNC", None)
        client = self.start_client(env=env, harness="codex")
        client.request("initialize", {"protocolVersion": "2024-11-05"})
        client.tool_payload(client.call_tool("memory_save", {
            "scope": "global",
            "slug": "pinned-fact",
            "title": "Pinned fact",
            "content": "Pinned body line.\n",
            "pinned": True,
        }))
        claude_file = self.fake_home / ".claude" / "CLAUDE.md"
        self.assertTrue(claude_file.is_file())
        self.assertIn("global/pinned-fact", claude_file.read_text(encoding="utf-8"))
        cache_path = self.loom_home / "pinned-cache.md"
        self.assertIn("global/pinned-fact", cache_path.read_text(encoding="utf-8"))

        client.tool_payload(client.call_tool("memory_delete", {
            "id": "global/pinned-fact",
        }))
        self.assertNotIn(
            "global/pinned-fact", cache_path.read_text(encoding="utf-8")
        )


if __name__ == "__main__":
    unittest.main()

