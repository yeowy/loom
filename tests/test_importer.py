import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loom_cli.importer import import_claude, infer_scope
from loom_cli.store import MemoryStore


class ImporterTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.source = self.root / ".claude" / "projects"
        self.loom_home = self.root / ".loom"
        self.store = MemoryStore(self.loom_home)

    def write_note(self, project, filename, text):
        path = self.source / project / "memory" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def import_all(self, **kw):
        return import_claude(source_dir=self.source, loom_home=self.loom_home, **kw)


class TestScopeInference(unittest.TestCase):
    def test_suffix_mapping(self):
        cases = {
            "-home-alice-myapp": "myapp",
            "-Users-alice-webapp": "webapp",
            "-home-alice-agy": "agy",
            "-home-alice-backend": "backend",
            "-home-alice-worker": "worker",
            "-home-alice": "global",
            "-home-alice-claude": "global",
            "some-other-project": "global",
        }
        for project, scope in cases.items():
            self.assertEqual(infer_scope(project), scope, project)


class TestImport(ImporterTestCase):
    def test_imports_notes_with_frontmatter_and_heading(self):
        self.write_note(
            "-home-alice-myapp",
            "e2e-worker-cap.md",
            "---\n"
            "name: e2e-worker-cap\n"
            "description: MyApp e2e worker concurrency cap\n"
            "type: project\n"
            "---\n\n"
            "Cap e2e workers at two so timeouts do not cascade.\n",
        )
        self.write_note(
            "-home-alice",
            "git-workflow.md",
            "# Git workflow\n\nConfirm before force-pushing to shared branches.\n",
        )
        self.write_note(
            "-home-alice-backend",
            "plain-note.md",
            "A plain body with no heading and no frontmatter.\n",
        )
        result = self.import_all()
        self.assertEqual(result["imported_count"], 3)
        got = self.store.get("myapp/e2e-worker-cap")
        self.assertIsNotNone(got)
        self.assertEqual(got["title"], "e2e-worker-cap")
        self.assertEqual(got["source"], "claude-import")
        self.assertFalse(got["pinned"])
        self.assertEqual(set(got["tags"]), {"myapp", "imported"})
        self.assertIn("Cap e2e workers", got["body"])
        self.assertNotIn("name: e2e-worker", got["body"])  # frontmatter stripped
        wf = self.store.get("global/git-workflow")
        self.assertEqual(wf["title"], "Git workflow")
        plain = self.store.get("backend/plain-note")
        self.assertEqual(plain["title"], "plain-note")

    def test_skips_memory_index_file(self):
        self.write_note(
            "-home-alice-myapp",
            "MEMORY.md",
            "# Memory index\n\n"
            "- [e2e worker cap](e2e-worker-cap.md)\n"
            "- [git workflow](git-workflow.md)\n",
        )
        self.write_note(
            "-home-alice-myapp",
            "e2e-worker-cap.md",
            "# Workers\n\nCap the workers.\n",
        )
        result = self.import_all()
        self.assertEqual(result["imported"], ["myapp/e2e-worker-cap"])
        self.assertIsNone(self.store.get("myapp/memory"))

    def test_substantial_memory_file_is_imported(self):
        body = ("Detailed operational notes that are not just links. " * 8) + "\n"
        self.write_note("-home-alice", "MEMORY.md", "# Index plus notes\n\n" + body)
        result = self.import_all()
        self.assertEqual(result["imported"], ["global/memory"])

    def test_idempotent_and_overwrite(self):
        src = self.write_note(
            "-home-alice-myapp", "workers.md", "# Workers\n\nVersion one.\n"
        )
        first = self.import_all()
        self.assertEqual(first["imported_count"], 1)
        second = self.import_all()
        self.assertEqual(second["imported_count"], 0)
        self.assertEqual(second["skipped_count"], 1)
        src.write_text("# Workers\n\nVersion two.\n", encoding="utf-8")
        third = self.import_all()
        self.assertEqual(third["imported_count"], 0)
        self.assertIn("Version one.", self.store.get("myapp/workers")["body"])
        fourth = self.import_all(overwrite=True)
        self.assertEqual(fourth["imported_count"], 1)
        self.assertIn("Version two.", self.store.get("myapp/workers")["body"])

    def test_dry_run_imports_nothing(self):
        self.write_note("-home-alice", "note.md", "# Note\n\nDry run body.\n")
        result = self.import_all(dry_run=True)
        self.assertEqual(result["imported_count"], 1)
        self.assertTrue(result["dry_run"])
        self.assertIsNone(self.store.get("global/note"))

    def test_source_files_untouched(self):
        path = self.write_note(
            "-home-alice", "note.md", "---\nname: note\n---\n\nOriginal body.\n"
        )
        before = path.read_text(encoding="utf-8")
        before_mtime = path.stat().st_mtime_ns
        self.import_all()
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(path.stat().st_mtime_ns, before_mtime)


if __name__ == "__main__":
    unittest.main()
