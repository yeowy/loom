import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loom_cli.store import (
    MemoryStore,
    parse_frontmatter,
    sanitize_component,
    serialize_memory,
    slugify,
)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / ".loom"
        self.store = MemoryStore(self.home)

    def save_sample(self, **kw):
        defaults = {
            "scope": "myapp",
            "slug": "e2e-worker-cap",
            "title": "MyApp e2e worker concurrency cap",
            "content": "Cap e2e workers at two so timeouts do not cascade.\n",
            "tags": ["myapp", "e2e", "ci"],
            "source": "claude",
        }
        defaults.update(kw)
        return self.store.save(**defaults)


class TestFrontmatter(StoreTestCase):
    def test_round_trip_through_file(self):
        saved = self.save_sample()
        self.assertEqual(saved["id"], "myapp/e2e-worker-cap")
        self.assertFalse(saved["pinned"])
        text = Path(saved["path"]).read_text(encoding="utf-8")
        meta, body = parse_frontmatter(text)
        self.assertEqual(meta["id"], "myapp/e2e-worker-cap")
        self.assertEqual(meta["scope"], "myapp")
        self.assertEqual(meta["title"], "MyApp e2e worker concurrency cap")
        self.assertEqual(meta["tags"], ["myapp", "e2e", "ci"])
        self.assertIs(meta["pinned"], False)
        self.assertEqual(meta["source"], "claude")
        self.assertIn("202", meta["created_at"])
        self.assertEqual(body, "Cap e2e workers at two so timeouts do not cascade.\n")
        again = serialize_memory(meta, body)
        meta2, body2 = parse_frontmatter(again)
        self.assertEqual(meta2, meta)
        self.assertEqual(body2, body)

    def test_parse_missing_optional_fields(self):
        meta, body = parse_frontmatter("---\ntitle: Only a title\n---\n\nBody text.\n")
        self.assertEqual(meta, {"title": "Only a title"})
        self.assertEqual(body, "Body text.\n")

    def test_parse_without_frontmatter(self):
        meta, body = parse_frontmatter("# Heading\n\nNo frontmatter.\n")
        self.assertEqual(meta, {})
        self.assertEqual(body, "# Heading\n\nNo frontmatter.\n")

    def test_parse_inline_and_plain_tags(self):
        meta, _ = parse_frontmatter("---\ntags: [a, b, c]\npinned: true\n---\nX\n")
        self.assertEqual(meta["tags"], ["a", "b", "c"])
        self.assertIs(meta["pinned"], True)
        meta, _ = parse_frontmatter("---\ntags: solo\npinned: false\n---\nX\n")
        self.assertEqual(meta["tags"], ["solo"])
        self.assertIs(meta["pinned"], False)

    def test_slugify_and_sanitize(self):
        self.assertEqual(slugify("MyApp e2e Workers!"), "myapp-e2e-workers")
        self.assertEqual(sanitize_component("My Scope", "scope"), "my-scope")
        for bad in ("../evil", "a/b", "a\\b", "..", ""):
            with self.assertRaises(ValueError):
                sanitize_component(bad, "slug")


class TestCrud(StoreTestCase):
    def test_save_get_list_delete(self):
        self.save_sample()
        got = self.store.get("myapp/e2e-worker-cap")
        self.assertIsNotNone(got)
        self.assertEqual(got["title"], "MyApp e2e worker concurrency cap")
        self.assertIn("Cap e2e workers", got["body"])
        self.assertIn("Cap e2e workers", got["content"])
        self.assertIsNone(self.store.get("myapp/nope"))
        self.assertTrue(self.store.delete("myapp/e2e-worker-cap"))
        self.assertIsNone(self.store.get("myapp/e2e-worker-cap"))
        self.assertFalse(self.store.delete("myapp/e2e-worker-cap"))

    def test_update_preserves_created_and_pinned_by_default(self):
        first = self.save_sample(pinned=True)
        second = self.store.save(
            id="myapp/e2e-worker-cap",
            title="MyApp e2e worker concurrency cap v2",
            content="Updated body.\n",
        )
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertTrue(second["pinned"])  # pinned=None preserves on update
        self.assertEqual(second["tags"], ["myapp", "e2e", "ci"])

    def test_id_derived_from_title(self):
        saved = self.store.save(
            scope="global", title="Git workflow ask first", content="Ask first.\n"
        )
        self.assertEqual(saved["id"], "global/git-workflow-ask-first")

    def test_rejects_traversal(self):
        with self.assertRaises(ValueError):
            self.store.save(scope="../evil", title="T", content="x")
        with self.assertRaises(ValueError):
            self.store.save(scope="global", slug="../evil", title="T", content="x")
        with self.assertRaises(ValueError):
            self.store.save(scope="global", slug="a/b", title="T", content="x")
        with self.assertRaises(ValueError):
            self.store.get("../evil/x")


class TestListAndSearch(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.save_sample()
        self.store.save(
            scope="global",
            slug="git-workflow-ask-first",
            title="Confirm before force-pushing",
            content="Confirm the target branch before any force-push.\n",
            tags=["git", "workflow"],
            pinned=True,
            source="codex",
        )
        self.store.save(
            scope="global",
            slug="cpp-flags",
            title="C++ compiler flags",
            content="Pass -flag for c++ builds and a/b test the foo-bar path.\n",
            tags=["cpp"],
            source="pi",
        )

    def test_list_filters(self):
        self.assertEqual(len(self.store.list()), 3)
        self.assertEqual([r["id"] for r in self.store.list(scope="global")],
                         ["global/cpp-flags", "global/git-workflow-ask-first"])
        self.assertEqual([r["id"] for r in self.store.list(tag="e2e")],
                         ["myapp/e2e-worker-cap"])
        self.assertEqual([r["id"] for r in self.store.list(pinned_only=True)],
                         ["global/git-workflow-ask-first"])

    def test_search_basic_and_scope(self):
        results = self.store.search("e2e workers")
        self.assertEqual(results[0]["id"], "myapp/e2e-worker-cap")
        self.assertIn("snippet", results[0])
        self.assertIn("score", results[0])
        self.assertIn("e2e", results[0]["snippet"].lower())
        scoped = self.store.search("force", scope="global")
        self.assertEqual(scoped[0]["id"], "global/git-workflow-ask-first")
        self.assertEqual(self.store.search("force", scope="myapp"), [])

    def test_search_title_weighting(self):
        # "force" lives in a title; a body-only mention must rank below it.
        self.store.save(
            scope="global",
            slug="body-only",
            title="Unrelated note",
            content="This body mentions force once, in passing.\n",
        )
        results = self.store.search("force")
        self.assertEqual(results[0]["id"], "global/git-workflow-ask-first")

    def test_search_special_characters_never_raise(self):
        for query in ("foo-bar", "a/b", "c++", "-flag", '"quoted phrase"', "foo_bar"):
            results = self.store.search(query)  # must not raise
            self.assertIsInstance(results, list)
        hits = {r["id"] for r in self.store.search("c++")}
        self.assertIn("global/cpp-flags", hits)
        hits = {r["id"] for r in self.store.search("-flag")}
        self.assertIn("global/cpp-flags", hits)
        hits = {r["id"] for r in self.store.search("foo-bar")}
        self.assertIn("global/cpp-flags", hits)

    def test_search_limit_clamped(self):
        results = self.store.search("e2e", limit=500)
        self.assertLessEqual(len(results), 50)


class TestIndexReconcile(StoreTestCase):
    def test_manual_edit_is_seen_without_reindex(self):
        self.save_sample()
        path = Path(self.store.get("myapp/e2e-worker-cap")["path"])
        (self.home / "memories" / "global").mkdir(parents=True, exist_ok=True)
        manual = self.home / "memories" / "global" / "hand-written.md"
        manual.write_text(
            "---\ntitle: Hand written zebra note\ntags: [manual]\n---\n\nBody about zebras.\n",
            encoding="utf-8",
        )
        got = self.store.get("global/hand-written")
        self.assertIsNotNone(got)
        self.assertEqual(got["title"], "Hand written zebra note")
        self.assertEqual(got["scope"], "global")
        results = self.store.search("zebras")
        self.assertEqual(results[0]["id"], "global/hand-written")

        # Edit the file on disk: new wording must be searchable immediately.
        manual.write_text(
            "---\ntitle: Hand written platypus note\ntags: [manual]\n---\n\nBody about platypus now.\n",
            encoding="utf-8",
        )
        self.assertEqual(self.store.search("zebras"), [])
        self.assertEqual(self.store.search("platypus")[0]["id"], "global/hand-written")

        # Delete the file on disk: it must disappear from list/search.
        manual.unlink()
        self.assertEqual(self.store.search("platypus"), [])
        self.assertNotIn("global/hand-written", [r["id"] for r in self.store.list()])
        _ = path

    def test_explicit_reindex(self):
        self.save_sample()
        count = self.store.reindex()
        self.assertEqual(count, 1)
        self.assertEqual(self.store.search("cascade")[0]["id"], "myapp/e2e-worker-cap")


class TestConcurrency(StoreTestCase):
    def test_parallel_saves_do_not_corrupt(self):
        repo = Path(__file__).resolve().parent.parent
        script = textwrap.dedent(
            """
            import sys
            sys.path.insert(0, sys.argv[1])
            from loom_cli.store import MemoryStore
            store = MemoryStore(sys.argv[2])
            n = int(sys.argv[3])
            for i in range(5):
                store.save(
                    scope="backend",
                    slug=f"worker-{n}-{i}",
                    title=f"Worker {n} note {i}",
                    content=f"body {n} {i} needle-{n}-{i}\\n",
                    tags=["backend"],
                )
            print("ok")
            """
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(repo), str(self.home), str(n)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for n in range(6)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, msg=err)
            self.assertIn("ok", out)
        records = self.store.list(scope="backend")
        self.assertEqual(len(records), 30)
        results = self.store.search("needle-3-2")
        self.assertIn("backend/worker-3-2", {r["id"] for r in results})


if __name__ == "__main__":
    unittest.main()

