"""Unit tests for scratch file authoring, table promotion, and findings prompt injection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from modules.tools import findings, scratch_data
from modules.llm_ui import ConfirmDecision

try:
    import duckdb
except ImportError:  # pragma: no cover - duckdb is a runtime dependency of the harness
    duckdb = None


def make_ctx(base: Path, con=None) -> dict:
    return {
        "con": con,
        "mounted_views": set(),
        "base_output": base,
        "main_directory": None,
        "state": {},
    }


class ScratchConfinementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.ctx = make_ctx(self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resolve_accepts_nested_paths(self) -> None:
        target, err = scratch_data._resolve_scratch(self.ctx, "parsers\\iis.py")
        self.assertIsNone(err)
        self.assertEqual(target, (self.base / "_scratch" / "parsers" / "iis.py").resolve())

    def test_resolve_rejects_traversal_and_absolute_paths(self) -> None:
        for bad in ("..\\evidence.csv", "..", ".", str(self.base / "outside.csv")):
            target, err = scratch_data._resolve_scratch(self.ctx, bad)
            self.assertIsNone(target, msg=bad)
            self.assertIsNotNone(err, msg=bad)

    def test_write_requires_overwrite_flag(self) -> None:
        args = {"path": "parser.py", "content": "print('hi')", "reason": "test"}
        with mock.patch.object(scratch_data, "confirm_action", return_value=True):
            result = scratch_data._write_scratch_file(args, self.ctx)
        self.assertEqual(result["status"], "written")

        with mock.patch.object(scratch_data, "confirm_action", return_value=True):
            again = scratch_data._write_scratch_file(args, self.ctx)
        self.assertIn("overwrite=true", again["error"])

        args["overwrite"] = True
        with mock.patch.object(scratch_data, "confirm_action", return_value=True):
            replaced = scratch_data._write_scratch_file(args, self.ctx)
        self.assertEqual(replaced["status"], "written")
        self.assertTrue((self.base / "_scratch" / "parser.py").is_file())

    def test_write_rejected_when_analyst_declines(self) -> None:
        args = {"path": "parser.py", "content": "print('hi')", "reason": "test"}
        declined = ConfirmDecision(approved=False, choice="no", feedback="use PowerShell instead")
        with mock.patch.object(scratch_data, "confirm_action", return_value=declined):
            result = scratch_data._write_scratch_file(args, self.ctx)
        self.assertEqual(result["status"], "declined")
        self.assertIn("use PowerShell instead", result["analyst_feedback"])
        self.assertFalse((self.base / "_scratch" / "parser.py").exists())


@unittest.skipIf(duckdb is None, "duckdb is not installed")
class AgentTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.con = duckdb.connect(":memory:")
        self.ctx = make_ctx(self.base, self.con)

    def tearDown(self) -> None:
        self.con.close()
        self._tmp.cleanup()

    def _write_csv(self, name: str = "weblogs.csv") -> None:
        scratch = self.base / "_scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / name).write_text("ts,ip,path\n2026-01-01,10.0.0.5,/login\n", encoding="utf-8")

    def test_register_creates_view_and_persists_copy(self) -> None:
        self._write_csv()
        result = scratch_data._register_table(
            {"name": "weblogs", "path": "weblogs.csv", "reason": "parsed IIS log"}, self.ctx
        )

        self.assertEqual(result["status"], "registered")
        self.assertEqual(result["table"], "agent_weblogs")
        self.assertEqual(result["rows"], 1)
        self.assertIn("agent_weblogs", self.ctx["mounted_views"])
        self.assertTrue(self.ctx["state"]["prompt_dirty"])
        self.assertTrue((self.base / scratch_data.AGENT_DIRNAME / "weblogs.csv").is_file())
        self.assertEqual(self.con.execute("SELECT ip FROM agent_weblogs").fetchone()[0], "10.0.0.5")

    def test_register_rejects_bad_names_and_extensions(self) -> None:
        self._write_csv("notes.txt")
        bad_name = scratch_data._register_table({"name": "bad name", "path": "notes.txt"}, self.ctx)
        self.assertIn("identifier", bad_name["error"])

        bad_ext = scratch_data._register_table({"name": "notes", "path": "notes.txt"}, self.ctx)
        self.assertIn(".csv", bad_ext["error"])

        evidence_name = scratch_data._register_table({"name": "evtx", "path": "notes.txt"}, self.ctx)
        self.assertIn("evidence view", evidence_name["error"])

    def test_persisted_tables_remount_in_new_session(self) -> None:
        self._write_csv()
        scratch_data._register_table(
            {"name": "weblogs", "path": "weblogs.csv", "reason": "parsed IIS log"}, self.ctx
        )

        with duckdb.connect(":memory:") as fresh:
            mounted = scratch_data.mount_agent_tables(fresh, self.base)
            self.assertEqual(mounted, {"agent_weblogs"})
            self.assertEqual(fresh.execute("SELECT COUNT(*) FROM agent_weblogs").fetchone()[0], 1)


class FindingsPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_log_yields_no_section(self) -> None:
        self.assertEqual(findings.findings_prompt_section(self.base), "")

    def test_section_carries_findings(self) -> None:
        path = self.base / findings.FINDINGS_FILENAME
        path.write_text(
            "# Case Findings Log\n\n"
            "## F-001 - target.exe executed the payload\n\n"
            "**Reasoning chain**\n4688 shows the process start.\n",
            encoding="utf-8",
        )
        section = findings.findings_prompt_section(self.base)
        self.assertIn("F-001", section)
        self.assertIn("prior agent work", section)
        self.assertIn("4688 shows the process start.", section)

    def test_long_log_is_bounded(self) -> None:
        blocks = [
            f"## F-{idx:03d} - finding {idx}\n\n**Reasoning chain**\n" + ("detail " * 400)
            for idx in range(1, 30)
        ]
        path = self.base / findings.FINDINGS_FILENAME
        path.write_text("# Case Findings Log\n\n" + "\n\n".join(blocks), encoding="utf-8")

        section = findings.findings_prompt_section(self.base)
        self.assertIn("Finding index", section)
        self.assertIn("F-001 - finding 1", section)
        self.assertIn("F-029 - finding 29", section)
        self.assertLess(len(section), findings.MAX_PROMPT_CHARS + 2_500)


if __name__ == "__main__":
    unittest.main()
