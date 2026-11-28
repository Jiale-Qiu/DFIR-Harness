"""Unit tests for context-window compaction."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from modules import context


def system_message(text: str = "SYSTEM PROMPT") -> dict:
    return {"role": "system", "content": text}


def exchange(index: int, payload_chars: int = 4_000) -> list[dict]:
    """One assistant tool call plus its result."""
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": f"call_{index}",
                    "type": "function",
                    "function": {"name": "query_duckdb", "arguments": '{"sql": "SELECT 1"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": f"call_{index}", "content": "x" * payload_chars},
    ]


class EstimateTests(unittest.TestCase):
    def test_estimate_scales_with_length(self) -> None:
        self.assertEqual(context.estimate_tokens(""), 0)
        self.assertGreater(context.estimate_tokens("a" * 400), context.estimate_tokens("a" * 40))

    def test_tool_calls_count_towards_size(self) -> None:
        plain = {"role": "assistant", "content": ""}
        with_calls = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "a", "function": {"name": "x", "arguments": "y" * 400}}],
        }
        self.assertGreater(context.message_tokens(with_calls), context.message_tokens(plain))

    def test_window_override_and_floor(self) -> None:
        with mock.patch.dict(os.environ, {context.WINDOW_ENV: "65536"}):
            self.assertEqual(context.window_tokens(), 65536)
        with mock.patch.dict(os.environ, {context.WINDOW_ENV: "10"}):
            self.assertEqual(context.window_tokens(), context.DEFAULT_CONTEXT_WINDOW)
        with mock.patch.dict(os.environ, {context.WINDOW_ENV: "nonsense"}):
            self.assertEqual(context.window_tokens(), context.DEFAULT_CONTEXT_WINDOW)

    def test_budget_subtracts_reserve(self) -> None:
        with mock.patch.dict(os.environ, {context.WINDOW_ENV: "20000"}):
            self.assertEqual(context.budget_tokens(5_000), 15_000)


class CompactTests(unittest.TestCase):
    def test_small_conversation_is_untouched(self) -> None:
        messages = [system_message(), {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
        fitted, dropped = context.compact(messages, budget=10_000)
        self.assertEqual(dropped, 0)
        self.assertEqual(fitted, messages)

    def test_system_prompt_and_newest_exchange_always_survive(self) -> None:
        messages = [system_message()]
        for index in range(8):
            messages.extend(exchange(index))
        messages.append({"role": "assistant", "content": "FINAL ANSWER"})

        fitted, dropped = context.compact(messages, budget=6_000)

        self.assertGreater(dropped, 0)
        self.assertEqual(fitted[0], messages[0])
        self.assertEqual(fitted[-1], messages[-1])
        self.assertEqual(fitted[-3], messages[-3])
        self.assertLessEqual(context.total_tokens(fitted), 6_000 + context.message_tokens(fitted[1]))

    def test_input_messages_are_not_mutated(self) -> None:
        messages = [system_message()]
        for index in range(6):
            messages.extend(exchange(index))
        snapshot = [dict(item) for item in messages]

        context.compact(messages, budget=4_000)
        self.assertEqual(messages, snapshot)

    def test_digest_is_clearly_marked(self) -> None:
        messages = [system_message()]
        for index in range(6):
            messages.extend(exchange(index))
        fitted, dropped = context.compact(messages, budget=4_000)

        self.assertGreater(dropped, 0)
        self.assertIn(context._COMPACT_TAG, fitted[1]["content"])
        self.assertIn("findings.md", fitted[1]["content"])

    def test_tool_calls_are_never_orphaned(self) -> None:
        messages = [system_message()]
        for index in range(10):
            messages.extend(exchange(index, payload_chars=2_000))
        fitted, _ = context.compact(messages, budget=3_000, keep_recent=1)

        pending: set[str] = set()
        for message in fitted:
            if message.get("role") == "tool":
                self.assertIn(message["tool_call_id"], pending, "tool result without its assistant message")
                pending.discard(message["tool_call_id"])
            for call in message.get("tool_calls") or []:
                pending.add(call["id"])

    def test_single_oversized_message_is_truncated(self) -> None:
        messages = [
            system_message(),
            {"role": "user", "content": "the question"},
            {"role": "tool", "tool_call_id": "a", "content": "y" * 400_000},
            {"role": "assistant", "content": "answer"},
        ]
        fitted, _ = context.compact(messages, budget=8_000)
        self.assertIn("truncated", fitted[2]["content"])
        self.assertLess(context.total_tokens(fitted), 40_000)
        self.assertEqual(fitted[0], messages[0])
        self.assertEqual(fitted[-1], messages[-1])

    def test_keeps_opening_request_recent_turns_and_digests_the_middle(self) -> None:
        opening = {"role": "user", "content": "OPENING-REQUEST"}
        messages = [system_message(), opening]
        for index in range(6):
            messages.extend(exchange(index, payload_chars=4_000))
        newest = messages[-1]
        newest_assistant = messages[-2]

        fitted, dropped = context.compact(messages, budget=4_000, keep_recent=2)

        self.assertGreater(dropped, 0)
        self.assertIn(context._COMPACT_TAG, fitted[1]["content"])  # digest replaces the middle
        flattened = " ".join(str(item.get("content")) for item in fitted)
        self.assertIn("OPENING-REQUEST", flattened)  # the analyst's original question survives
        self.assertEqual(fitted[-1], newest)  # newest tool result is verbatim
        self.assertEqual(fitted[-2], newest_assistant)  # its assistant message is verbatim


if __name__ == "__main__":
    unittest.main()
