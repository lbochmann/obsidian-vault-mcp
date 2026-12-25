import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def load_server_module():
    if "mcp.server.mcpserver" not in sys.modules:
        mcp_module = types.ModuleType("mcp")
        mcp_server_module = types.ModuleType("mcp.server")
        mcpserver_module = types.ModuleType("mcp.server.mcpserver")

        class MCPServer:
            def __init__(self, *_args, **_kwargs):
                pass

            def tool(self):
                return lambda fn: fn

            def prompt(self):
                return lambda fn: fn

            def run(self):
                return None

        mcpserver_module.MCPServer = MCPServer
        mcp_module.server = mcp_server_module
        mcp_server_module.mcpserver = mcpserver_module

        sys.modules["mcp"] = mcp_module
        sys.modules["mcp.server"] = mcp_server_module
        sys.modules["mcp.server.mcpserver"] = mcpserver_module

    if "server" in sys.modules:
        return importlib.reload(sys.modules["server"])
    return importlib.import_module("server")


server = load_server_module()


class FakeTracker:
    def __init__(self):
        self.calls = []

    def log_call(self, **kwargs):
        self.calls.append(kwargs)

    def count_tokens(self, text):
        return len(text)

    def path_ref(self, path_value):
        return path_value


class SearchAndTelemetryTests(unittest.TestCase):
    def test_search_vault_reports_scan_errors_without_losing_matches(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            (vault_path / "good.md").write_text("# Title\nneedle here\n", encoding="utf-8")
            (vault_path / "second.md").write_text("# Other\nanother needle\n", encoding="utf-8")
            broken_path = vault_path / "broken.md"
            broken_path.write_text("will fail to read", encoding="utf-8")

            tracker = FakeTracker()
            real_open = open

            def guarded_open(file, *args, **kwargs):
                if Path(file) == broken_path:
                    raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "simulated decode failure")
                return real_open(file, *args, **kwargs)

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []), \
                 patch("builtins.open", new=guarded_open):
                response = json.loads(server.search_vault("needle"))

            self.assertTrue(response["ok"])
            self.assertEqual(response["matched_file_count"], 2)
            self.assertEqual(response["scan_error_count"], 1)
            self.assertEqual(response["scan_errors"][0]["file"], "broken.md")
            self.assertGreaterEqual(response["result_count"], 2)

    def test_read_note_invalid_path_is_logged_as_error(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = FakeTracker()

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", Path(tmp_dir)):
                response = json.loads(server.read_note("does-not-exist"))

            self.assertFalse(response["ok"])
            self.assertIn("File 'does-not-exist.md' not found.", response["error"])
            self.assertEqual(tracker.calls[-1]["status"], "error")

    def test_search_vault_rejects_empty_query(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = FakeTracker()

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", Path(tmp_dir)), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(server.search_vault("   "))

            self.assertFalse(response["ok"])
            self.assertIn("query must not be empty", response["error"])

    def test_read_note_truncates_large_notes_with_hint(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Big.md").write_text(
                "# Big\n" + ("content line\n" * 50), encoding="utf-8"
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                response = server.read_note("Big", max_chars=100)

            self.assertIn("TRUNCATED BY MCP SERVER", response)
            self.assertIn("read_note_section", response)

    def test_find_stale_notes_uses_frontmatter_updated_date(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "dated-note.md"
            note_path.write_text(
                "---\n"
                "title: Example\n"
                "updated: 2020-01-01\n"
                "---\n\n"
                "# Example\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = server.find_stale_notes(days_old=30)

            self.assertIn("dated-note.md", response)
            self.assertIn("2020-01-01", response)

    def test_find_unlinked_mentions_ignores_frontmatter_code_and_existing_wikilinks(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Alpha Project.md").write_text("# Alpha Project\n", encoding="utf-8")
            (vault_path / "Linked Thing.md").write_text("# Linked Thing\n", encoding="utf-8")
            (vault_path / "Journal.md").write_text(
                "---\n"
                "title: Alpha Project\n"
                "---\n\n"
                "We should connect Alpha Project to the roadmap.\n"
                "This one is already linked: [[Linked Thing]].\n"
                "`Alpha Project` should stay ignored in inline code.\n"
                "```\n"
                "Alpha Project inside a code fence.\n"
                "```\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(server.find_unlinked_mentions())

            self.assertTrue(response["ok"])
            self.assertEqual(response["matched_file_count"], 1)
            self.assertEqual(response["total_result_count"], 1)
            self.assertEqual(response["results"][0]["file"], "Journal.md")
            self.assertEqual(response["results"][0]["note_title"], "Alpha Project")
            self.assertEqual(response["results"][0]["target_paths"], ["Alpha Project.md"])

    def test_search_vault_supports_substring_filepath_filter(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            nested_dir = vault_path / "Projects" / "Example_Area"
            nested_dir.mkdir(parents=True)
            (nested_dir / "02 Example.md").write_text("# Example\nneedle\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(
                    server.search_vault(
                        "needle",
                        filepath_filter="Example_Area/02",
                        filepath_filter_mode="substring",
                    )
                )

            self.assertTrue(response["ok"])
            self.assertEqual(response["matched_file_count"], 1)
            self.assertEqual(response["results"][0]["file"], "Projects/Example_Area/02 Example.md")


class NoteEditingToolTests(unittest.TestCase):
    def test_append_insert_replace_and_frontmatter_update_are_surgical(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            note_path.write_text(
                "---\n"
                "title: Note\n"
                "updated: 2026-05-01\n"
                "---\n\n"
                "# Note\n\n"
                "Intro.\n\n"
                "## Sources\n"
                "- A\n\n"
                "## Changelog / History\n"
                "- Old\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                insert_response = json.loads(server.insert_after_heading("Note", "## Sources", "- B"))
                replace_response = json.loads(server.replace_section("Note", "## Changelog / History", "- New"))
                frontmatter_response = json.loads(
                    server.update_frontmatter("Note", {"updated": "2026-05-08", "status": "complete"})
                )
                append_response = json.loads(server.append_to_note("Note", "## Tail\nDone."))

            updated = note_path.read_text(encoding="utf-8")
            self.assertTrue(insert_response["ok"])
            self.assertTrue(replace_response["ok"])
            self.assertTrue(frontmatter_response["ok"])
            self.assertTrue(append_response["ok"])
            self.assertIn("updated: 2026-05-08\n", updated)
            self.assertIn("status: complete\n", updated)
            self.assertIn("## Sources\n- A\n\n- B\n\n## Changelog / History", updated)
            self.assertIn("## Changelog / History\n\n- New\n\n## Tail\nDone.\n", updated)
            self.assertIn("Intro.", updated)

    def test_replace_section_refuses_h1_to_avoid_whole_note_replacement(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            original = (
                "# Note\n\n"
                "Intro.\n\n"
                "## Trade History\n"
                "- Old\n\n"
                "## Next\n"
                "Still here.\n"
            )
            note_path.write_text(original, encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                response = json.loads(server.replace_section("Note", "# Note", "Replacement"))

            self.assertFalse(response["ok"])
            self.assertIn("Refusing to replace an H1 section", response["error"])
            self.assertEqual(note_path.read_text(encoding="utf-8"), original)

    def test_replace_section_keeps_child_heading_body_inside_target_section(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            note_path.write_text(
                "# Note\n\n"
                "Intro.\n\n"
                "## Trade History\n"
                "- Old\n\n"
                "## Next\n"
                "Still here.\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                response = json.loads(
                    server.replace_section(
                        "Note",
                        "## Trade History",
                        "### 2026-05-20\n- Replaced.",
                    )
                )

            updated = note_path.read_text(encoding="utf-8")
            self.assertTrue(response["ok"])
            self.assertLess(updated.index("Intro."), updated.index("## Trade History"))
            self.assertLess(updated.index("## Trade History"), updated.index("### 2026-05-20"))
            self.assertLess(updated.index("### 2026-05-20"), updated.index("## Next"))
            self.assertIn("## Trade History\n\n### 2026-05-20\n- Replaced.\n\n## Next", updated)

    def test_replace_section_refuses_replacement_that_starts_with_sibling_or_parent_heading(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            original = (
                "# Note\n\n"
                "Intro.\n\n"
                "## Trade History\n"
                "- Old\n\n"
                "## Next\n"
                "Still here.\n"
            )
            note_path.write_text(original, encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                sibling_response = json.loads(
                    server.replace_section("Note", "## Trade History", "## Other\n- Wrong section.")
                )
                parent_response = json.loads(
                    server.replace_section("Note", "## Trade History", "# Trade History\n- Wrong level.")
                )

            self.assertFalse(sibling_response["ok"])
            self.assertFalse(parent_response["ok"])
            self.assertIn("would close or replace the target section", sibling_response["error"])
            self.assertEqual(note_path.read_text(encoding="utf-8"), original)

    def test_update_frontmatter_creates_block_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Plain.md"
            note_path.write_text("# Plain\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                response = json.loads(server.update_frontmatter("Plain", {"updated": "2026-05-08"}))

            self.assertTrue(response["ok"])
            self.assertTrue(response["frontmatter_created"])
            self.assertEqual(note_path.read_text(encoding="utf-8"), "---\nupdated: 2026-05-08\n---\n\n# Plain\n")

    def test_write_note_create_only_refuses_overwrite_and_append_mode_appends(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Existing.md"
            note_path.write_text("# Existing\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                blocked = json.loads(server.write_note("Existing", "# Replacement\n", mode="create_only"))
                appended = json.loads(server.write_note("Existing", "## Added\n", mode="append"))

            self.assertFalse(blocked["ok"])
            self.assertIn("already exists", blocked["error"])
            self.assertTrue(appended["ok"])
            self.assertEqual(appended["mode"], "append")
            self.assertEqual(note_path.read_text(encoding="utf-8"), "# Existing\n\n## Added\n")

    def test_write_note_defaults_to_create_only_and_rejects_invalid_mode(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Existing.md"
            original = "# Existing\n"
            note_path.write_text(original, encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                default_blocked = json.loads(server.write_note("Existing", "# Replacement\n"))
                invalid_mode = json.loads(server.write_note("Existing", "# Replacement\n", mode="upsert"))

            self.assertFalse(default_blocked["ok"])
            self.assertFalse(invalid_mode["ok"])
            self.assertIn("Invalid mode 'upsert'", invalid_mode["error"])
            self.assertEqual(note_path.read_text(encoding="utf-8"), original)

    def test_destructive_writes_create_backups(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            note_path.write_text("# Note\n\n## Section\n- Old\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "BACKUP_ENABLED", True), \
                 patch.object(server, "BACKUP_KEEP", 5):
                response = json.loads(server.replace_section("Note", "## Section", "- New"))

            self.assertTrue(response["ok"])
            self.assertIsNotNone(response["backup_path"])
            backup_file_path = vault_path / response["backup_path"]
            self.assertTrue(backup_file_path.exists())
            self.assertIn("- Old", backup_file_path.read_text(encoding="utf-8"))

    def test_replace_section_ignores_headings_inside_code_fences(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            note_path.write_text(
                "# Note\n\n"
                "## Setup\n\n"
                "Text before code.\n\n"
                "```bash\n"
                "# a bash comment, not a heading\n"
                "echo hi\n"
                "```\n\n"
                "Text after code.\n\n"
                "## Next\n"
                "Keep me.\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                response = json.loads(server.replace_section("Note", "## Setup", "- Replaced"))

            updated = note_path.read_text(encoding="utf-8")
            self.assertTrue(response["ok"])
            self.assertNotIn("Text after code.", updated)
            self.assertNotIn("bash comment", updated)
            self.assertIn("## Setup\n\n- Replaced\n\n## Next\nKeep me.\n", updated)

    def test_get_note_outline_skips_code_fence_comments(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Note.md").write_text(
                "# Note\n\n```python\n# not a heading\n```\n\n## Real heading\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "privacy_rules", []):
                response = server.get_note_outline("Note")

            self.assertIn("## Real heading", response)
            self.assertNotIn("not a heading", response)

    def test_update_frontmatter_replaces_block_list_values_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            note_path.write_text(
                "---\n"
                "title: Note\n"
                "tags:\n"
                "  - alpha\n"
                "  - beta\n"
                "updated: 2026-01-01\n"
                "---\n\n"
                "Body.\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                response = json.loads(server.update_frontmatter("Note", {"tags": ["x", "y"]}))

            updated = note_path.read_text(encoding="utf-8")
            self.assertTrue(response["ok"])
            self.assertNotIn("alpha", updated)
            self.assertNotIn("beta", updated)
            self.assertIn('tags: ["x", "y"]\n', updated)
            self.assertIn("updated: 2026-01-01\n", updated)
            self.assertIn("Body.", updated)

    def test_insert_after_heading_rejects_invalid_placement(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Note.md"
            original = "# Note\n\n## Section\nBody.\n"
            note_path.write_text(original, encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                response = json.loads(
                    server.insert_after_heading("Note", "## Section", "- X", placement="somewhere")
                )

            self.assertFalse(response["ok"])
            self.assertIn("Invalid placement", response["error"])
            self.assertEqual(note_path.read_text(encoding="utf-8"), original)

    def test_find_backlinks_and_move_note_update_wikilinks(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            source_dir = vault_path / "Projects"
            target_dir = vault_path / "Archive"
            source_dir.mkdir()
            target_dir.mkdir()
            (source_dir / "Alpha.md").write_text("# Alpha\n", encoding="utf-8")
            (vault_path / "Journal.md").write_text(
                "Links: [[Alpha]], [[Projects/Alpha#Details|details]], and Alpha as plain text.\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                backlinks = json.loads(server.find_backlinks("Projects/Alpha.md"))
                moved = json.loads(server.move_note("Projects/Alpha.md", "Archive/Beta.md"))

            self.assertEqual(backlinks["result_count"], 2)
            self.assertTrue(moved["ok"])
            self.assertFalse((source_dir / "Alpha.md").exists())
            self.assertTrue((target_dir / "Beta.md").exists())
            journal = (vault_path / "Journal.md").read_text(encoding="utf-8")
            self.assertIn("[[Beta]]", journal)
            self.assertIn("[[Archive/Beta#Details|details]]", journal)
            self.assertIn("Alpha as plain text", journal)


class KnowledgeLayerTests(unittest.TestCase):
    def test_search_vault_ranks_title_and_heading_matches_above_body_matches(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Body Only.md").write_text("# Other\nA needle in the body.\n", encoding="utf-8")
            (vault_path / "Heading Note.md").write_text("# Note\n\n## Needle Concepts\nText.\n", encoding="utf-8")
            (vault_path / "Needle Guide.md").write_text("# Guide\nAbout the needle.\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(server.search_vault("needle"))

            self.assertTrue(response["ok"])
            self.assertEqual(response["ranking"], "score_desc")
            self.assertEqual(response["results"][0]["file"], "Needle Guide.md")
            self.assertEqual(response["results"][1]["file"], "Heading Note.md")
            self.assertEqual(response["results"][1]["match_context"], "heading")
            scores = [item["score"] for item in response["results"]]
            self.assertEqual(scores, sorted(scores, reverse=True))

    def test_search_vault_matches_frontmatter_aliases(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Kubernetes.md").write_text(
                "---\naliases: [k8s, kube]\n---\n\n# Kubernetes\nContainer orchestration.\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(server.search_vault("k8s"))

            self.assertTrue(response["ok"])
            self.assertEqual(response["matched_file_count"], 1)
            self.assertEqual(response["results"][0]["file"], "Kubernetes.md")
            # The aliases frontmatter line itself matches, so this counts as a
            # content match too — the alias bonus must still lift the score.
            self.assertEqual(response["results"][0]["match_type"], "both")
            self.assertGreaterEqual(response["results"][0]["score"], 8)

    def test_mark_reviewed_initializes_and_grows_interval(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            note_path = vault_path / "Topic.md"
            note_path.write_text("---\ndecay: fast\n---\n\n# Topic\nBody.\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path):
                first = json.loads(server.mark_reviewed("Topic", outcome="solid"))
                second = json.loads(server.mark_reviewed("Topic", outcome="solid"))
                shaky = json.loads(server.mark_reviewed("Topic", outcome="shaky"))
                invalid = json.loads(server.mark_reviewed("Topic", outcome="great"))

            self.assertTrue(first["ok"])
            self.assertEqual(first["previous_interval_days"], 7)
            self.assertEqual(first["review_interval_days"], 14)
            self.assertEqual(second["review_interval_days"], 28)
            self.assertEqual(shaky["review_interval_days"], 11)
            self.assertEqual(shaky["review_count"], 3)
            self.assertFalse(invalid["ok"])
            updated = note_path.read_text(encoding="utf-8")
            self.assertIn("review_interval_days: 11\n", updated)
            self.assertIn("review_count: 3\n", updated)

    def test_list_due_notes_lists_only_overdue_scheduled_notes(self):
        from datetime import date

        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Overdue.md").write_text(
                "---\nlast_reviewed: 2020-01-01\nreview_interval_days: 30\n---\n\n# Overdue\n",
                encoding="utf-8",
            )
            (vault_path / "Fresh.md").write_text(
                f"---\nlast_reviewed: {date.today().isoformat()}\nreview_interval_days: 30\n---\n\n# Fresh\n",
                encoding="utf-8",
            )
            (vault_path / "Unscheduled.md").write_text("# Unscheduled\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(server.list_due_notes())
                with_unscheduled = json.loads(server.list_due_notes(include_unscheduled=True))

            self.assertTrue(response["ok"])
            self.assertEqual(response["scheduled_note_count"], 2)
            self.assertEqual(response["due_count"], 1)
            self.assertEqual(response["due_notes"][0]["file"], "Overdue.md")
            self.assertEqual(with_unscheduled["unscheduled_count"], 1)
            self.assertEqual(with_unscheduled["unscheduled_notes"][0]["file"], "Unscheduled.md")

    def test_get_review_prompt_withholds_note_body(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Quiz.md").write_text(
                "---\ndecay: normal\n---\n\n# Quiz\n\n## Core Concept\nSecretBodyDetail must stay hidden.\n",
                encoding="utf-8",
            )

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "privacy_rules", []):
                raw = server.get_review_prompt("Quiz")
                response = json.loads(raw)

            self.assertTrue(response["ok"])
            self.assertIn("## Core Concept", response["outline"])
            self.assertNotIn("SecretBodyDetail", raw)
            self.assertIn("mark_reviewed", response["instructions"])
            self.assertTrue(response["review"]["scheduled"])

    def test_get_vault_health_reports_orphans_dead_links_and_hubs(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Hub.md").write_text("# Hub\n\n## TL;DR\nCore.\n", encoding="utf-8")
            (vault_path / "Linker.md").write_text(
                "# Linker\nSee [[Hub]] and [[Missing Note]].\n", encoding="utf-8"
            )
            (vault_path / "Orphan.md").write_text("Just text, no links, no headings.\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(server.get_vault_health())

            self.assertTrue(response["ok"])
            self.assertEqual(response["note_count"], 3)
            self.assertEqual(response["links"]["dead_link_count"], 1)
            self.assertEqual(response["links"]["dead_links"][0]["target"], "Missing Note")
            self.assertIn("Orphan.md", response["links"]["orphans"])
            self.assertEqual(response["links"]["top_hubs"][0]["file"], "Hub.md")
            self.assertIn("Orphan.md", response["structure"]["notes_without_headings"])
            self.assertIn("Linker.md", response["structure"]["notes_missing_tldr"])

    def test_write_note_suggests_link_candidates_for_new_content(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vault_path = Path(tmp_dir)
            tracker = FakeTracker()
            (vault_path / "Alpha Project.md").write_text("# Alpha Project\n", encoding="utf-8")

            with patch.object(server, "TRACKER", tracker), \
                 patch.object(server, "VAULT_PATH", vault_path), \
                 patch.object(server, "IGNORED_FOLDERS", []):
                response = json.loads(
                    server.write_note(
                        "New Note",
                        "# New Note\n\nThis relates to Alpha Project and [[Already Linked]].\n",
                    )
                )

            self.assertTrue(response["ok"])
            titles = [entry["title"] for entry in response["link_candidates"]]
            self.assertIn("Alpha Project", titles)
            self.assertNotIn("Already Linked", titles)


class MaskingPolicyTests(unittest.TestCase):
    def test_masking_mode_is_detected_in_crlf_frontmatter(self):
        from obsidian_mcp.privacy import get_masking_mode

        crlf_note = "---\r\ntitle: T\r\nmcp_masking: required\r\n---\r\nbody"
        self.assertEqual(get_masking_mode(crlf_note), "required")

    def test_clear_masking_is_not_honored_in_untrusted_folders(self):
        from obsidian_mcp.privacy import effective_masking_mode

        note = "---\nmcp_masking: clear\n---\nbody"
        untrusted = ["00_Inbox", "Clippings"]
        self.assertEqual(effective_masking_mode(note, "00_Inbox/Imported.md", untrusted), "balanced")
        self.assertEqual(effective_masking_mode(note, "Clippings/Web.md", untrusted), "balanced")
        self.assertEqual(effective_masking_mode(note, "04_Knowledge/Trusted.md", untrusted), "clear")


class PresidioLanguageTests(unittest.TestCase):
    def test_apply_deep_masking_uses_configured_language(self):
        analyzer_calls = []

        class FakeAnalyzer:
            def analyze(self, text, language):
                analyzer_calls.append({"text": text, "language": language})
                return [{"entity_type": "PERSON"}]

        class FakeAnonymizer:
            def anonymize(self, text, analyzer_results):
                return SimpleNamespace(text="MASKED")

        with patch.object(server, "privacy_rules", []), \
             patch.object(server, "NLP_LANGUAGE", "en"), \
             patch.object(server, "get_presidio_engines", return_value=(FakeAnalyzer(), FakeAnonymizer())):
            result = server.apply_deep_masking("John Doe", masking_mode="required")

        self.assertEqual(result, "MASKED")
        self.assertEqual(analyzer_calls[0]["language"], "en")


if __name__ == "__main__":
    unittest.main()
