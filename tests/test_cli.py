import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOOM_BIN = REPO / "bin" / "loom"


class CliTestCase(unittest.TestCase):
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
        )

    def run_cli(self, *args, input_text=None, env=None):
        return subprocess.run(
            [sys.executable, str(LOOM_BIN), *args],
            capture_output=True,
            text=True,
            input=input_text,
            env=env or self.env,
            timeout=30,
        )

    def run_ok(self, *args, **kw):
        result = self.run_cli(*args, **kw)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        return result


class TestCliInit(CliTestCase):
    def test_help_lists_commands(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0)
        for command in ("init", "search", "save", "sync", "import-claude", "status"):
            self.assertIn(command, result.stdout)

    def test_home_flag_before_subcommand(self):
        env = dict(self.env)
        env.pop("LOOM_HOME", None)
        other = self.root / "elsewhere" / ".loom"
        result = self.run_cli("--home", str(other), "init", env=env)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue((other / "global.md").is_file())

    def test_init_creates_skeleton_without_overwriting(self):
        self.run_ok("init")
        global_path = self.loom_home / "global.md"
        self.assertTrue(global_path.is_file())
        for harness in ("claude", "agy", "codex", "pi", "muse"):
            self.assertTrue((self.loom_home / "adapters" / f"{harness}.md").is_file())
        self.assertTrue((self.loom_home / "memories").is_dir())
        global_path.write_text("MARKER\n", encoding="utf-8")
        self.run_ok("init")
        self.assertEqual(global_path.read_text(encoding="utf-8"), "MARKER\n")
        # --home is also accepted after the subcommand.
        self.run_ok("init", "--force")
        self.assertNotIn("MARKER", global_path.read_text(encoding="utf-8"))


class TestCliFlow(CliTestCase):
    def test_save_search_get_list_delete(self):
        self.run_ok("init")
        out = self.run_ok(
            "save", "--scope", "global", "--title", "Git workflow ask first",
            "--tags", "git,workflow", "--source", "codex",
            "Confirm before force-pushing.",
        )
        mem_id = out.stdout.strip()
        self.assertEqual(mem_id, "global/git-workflow-ask-first")

        # Content from stdin when neither a positional nor -f is given.
        out = self.run_ok(
            "save", "--scope", "myapp", "--slug", "stdin-note",
            "--title", "Stdin note",
            input_text="Body supplied on stdin.\n",
        )
        self.assertEqual(out.stdout.strip(), "myapp/stdin-note")

        # Content from a file with -f.
        content_file = self.root / "body.md"
        content_file.write_text("Body from a file.\n", encoding="utf-8")
        self.run_ok(
            "save", "--scope", "global", "--slug", "file-note",
            "--title", "File note", "-f", str(content_file),
        )

        found = json.loads(self.run_ok("search", "git workflow", "--json").stdout)
        self.assertEqual(found[0]["id"], mem_id)
        got = json.loads(self.run_ok("get", mem_id, "--json").stdout)
        self.assertEqual(got["source"], "codex")
        self.assertEqual(got["tags"], ["git", "workflow"])
        listed = json.loads(self.run_ok("list", "--json").stdout)
        self.assertEqual(len(listed), 3)
        status = json.loads(self.run_ok("status", "--json").stdout)
        self.assertEqual(status["total_memories"], 3)
        self.assertEqual(status["counts_by_scope"], {"global": 2, "myapp": 1})

        self.run_ok("delete", mem_id)
        missing = self.run_cli("get", mem_id)
        self.assertEqual(missing.returncode, 1)

    def test_pin_unpin_sync_and_reindex(self):
        self.run_ok("init")
        self.run_ok(
            "save", "--scope", "global", "--slug", "pinned-one",
            "--title", "Pinned one", "Pinned body line.",
        )
        # Dry-run first: reports changes but writes no startup file.
        dry = json.loads(
            self.run_ok("sync", "--dry-run", "--json").stdout
        )
        self.assertIn("claude", dry["changed"])
        self.assertFalse((self.fake_home / ".claude" / "CLAUDE.md").exists())

        self.run_ok("pin", "global/pinned-one")
        claude_file = self.fake_home / ".claude" / "CLAUDE.md"
        self.assertIn("global/pinned-one", claude_file.read_text(encoding="utf-8"))
        pinned = json.loads(self.run_ok("list", "--pinned", "--json").stdout)
        self.assertEqual([r["id"] for r in pinned], ["global/pinned-one"])

        self.run_ok("unpin", "global/pinned-one")
        cache = (self.loom_home / "pinned-cache.md").read_text(encoding="utf-8")
        self.assertNotIn("- **global/pinned-one**", cache)

        result = self.run_ok("reindex")
        self.assertIn("1", result.stdout)

    def test_import_claude_via_cli(self):
        self.run_ok("init")
        note = (
            self.fake_home / ".claude" / "projects"
            / "-home-alice-myapp" / "memory" / "workers.md"
        )
        note.parent.mkdir(parents=True)
        note.write_text("# Workers\n\nCap the workers at two.\n", encoding="utf-8")
        result = json.loads(self.run_ok("import-claude", "--json").stdout)
        self.assertEqual(result["imported"], ["myapp/workers"])
        self.assertTrue(
            (self.loom_home / "memories" / "myapp" / "workers.md").is_file()
        )
        # Source untouched.
        self.assertIn("Cap the workers", note.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

