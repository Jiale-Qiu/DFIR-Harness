"""Unit tests for check-in status labeling and the analyst stop/report option."""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from modules import llm_ui

STATUS = "Findings: ingest done\nScope: new lead - malicious download\nNext step: pivot on it\nUncertain: none"


class StatusSectionTests(unittest.TestCase):
    def test_scope_section_is_split(self) -> None:
        sections = llm_ui._split_status_sections(STATUS)
        self.assertEqual(
            [label for label, _ in sections],
            ["Findings", "Scope", "Next step", "Not verified yet"],
        )
        self.assertIn("new lead", dict(sections)["Scope"])


class CheckpointChoiceTests(unittest.TestCase):
    def test_finish_returns_finish_decision(self) -> None:
        with mock.patch("builtins.input", return_value="f"), contextlib.redirect_stdout(io.StringIO()):
            decision = llm_ui.confirm_checkpoint(STATUS, 2)
        self.assertTrue(decision.approved)
        self.assertEqual(decision.choice, "finish")

    def test_decline_carries_redirect_feedback(self) -> None:
        with mock.patch("builtins.input", return_value="n stay on the ingest"), contextlib.redirect_stdout(io.StringIO()):
            decision = llm_ui.confirm_checkpoint(STATUS, 2)
        self.assertFalse(decision.approved)
        self.assertEqual(decision.feedback, "stay on the ingest")

    def test_scope_lead_warning_is_shown(self) -> None:
        buffer = io.StringIO()
        with mock.patch("builtins.input", return_value="f"), contextlib.redirect_stdout(buffer):
            llm_ui.confirm_checkpoint(STATUS, 2)
        self.assertIn("outside your request", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
