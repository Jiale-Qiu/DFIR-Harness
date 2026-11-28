"""Unit tests for case priority marks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from modules.tools import priorities


class PriorityStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_add_and_load(self) -> None:
        entry, created, error = priorities.add_priority(
            self.base, "C:\\cases\\invoice.pdf", note="check execution", added_by="analyst"
        )
        self.assertTrue(created)
        self.assertIsNone(error)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["id"], "P-001")
        self.assertEqual(entry["kind"], "file")
        self.assertEqual(entry["added_by"], "analyst")

        stored = priorities.load_priorities(self.base)
        self.assertEqual([item["target"] for item in stored], ["C:\\cases\\invoice.pdf"])

    def test_duplicate_target_is_idempotent(self) -> None:
        first, _, _ = priorities.add_priority(self.base, "10.0.0.5", note="c2 traffic")
        second, created, error = priorities.add_priority(self.base, "  10.0.0.5  ", note="duplicate")
        self.assertFalse(created)
        self.assertIsNone(error)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(priorities.load_priorities(self.base)), 1)

    def test_kind_inference_and_override(self) -> None:
        self.assertEqual(priorities.infer_kind("evtx", {"evtx"}), "view")
        self.assertEqual(priorities.infer_kind("C:\\cases\\a.pdf"), "file")
        self.assertEqual(priorities.infer_kind("10.0.0.5"), "entity")

        entry, _, _ = priorities.add_priority(self.base, "alice left the company", kind="note")
        self.assertEqual(entry["kind"], "note")

    def test_remove_by_index_and_id(self) -> None:
        priorities.add_priority(self.base, "a.pdf")
        priorities.add_priority(self.base, "b.pdf")

        ok, _ = priorities.remove_priority(self.base, "1")
        self.assertTrue(ok)
        self.assertEqual([item["target"] for item in priorities.load_priorities(self.base)], ["b.pdf"])

        ok, _ = priorities.remove_priority(self.base, "P-002")
        self.assertTrue(ok)
        self.assertEqual(priorities.load_priorities(self.base), [])

        ok, _ = priorities.remove_priority(self.base, "missing.pdf")
        self.assertFalse(ok)

    def test_corrupt_file_is_tolerated(self) -> None:
        priorities.priorities_path(self.base).write_text("{not json", encoding="utf-8")
        self.assertEqual(priorities.load_priorities(self.base), [])

        entry, created, error = priorities.add_priority(self.base, "x.pdf")
        self.assertTrue(created)
        self.assertIsNone(error)
        self.assertEqual(entry["id"], "P-001")

    def test_prompt_section_lists_marks(self) -> None:
        self.assertEqual(priorities.format_prompt_section(self.base), "")

        priorities.add_priority(self.base, "C:\\cases\\evil.pdf", note="suspicious", added_by="analyst")
        section = priorities.format_prompt_section(self.base)
        self.assertIn("Marked Priorities", section)
        self.assertIn("P-001", section)
        self.assertIn("analyst", section)
        self.assertIn("suspicious", section)


if __name__ == "__main__":
    unittest.main()
