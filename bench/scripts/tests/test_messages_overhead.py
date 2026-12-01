#!/usr/bin/env python3
"""Tests for bench/scripts/messages_overhead.py (stdlib unittest, no network).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "messages_overhead.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("messages_overhead", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["messages_overhead"] = module
    spec.loader.exec_module(module)
    return module


class MessagesOverheadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_module()

    def test_percentile_is_nearest_rank(self) -> None:
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        self.assertEqual(self.module.percentile(values, 0.50), 3.0)
        self.assertEqual(self.module.percentile(values, 0.99), 5.0)
        self.assertEqual(self.module.percentile([], 0.99), None)

    def test_first_content_accepts_chat_and_anthropic_deltas(self) -> None:
        self.assertFalse(
            self.module.first_content({"choices": [{"delta": {"role": "assistant"}}]})
        )
        self.assertTrue(
            self.module.first_content({"choices": [{"delta": {"content": "hi"}}]})
        )
        self.assertTrue(self.module.first_content({"choices": [{"text": "hi"}]}))
        self.assertFalse(self.module.first_content({"type": "message_start"}))
        self.assertTrue(
            self.module.first_content(
                {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "hi"},
                }
            )
        )
        self.assertTrue(
            self.module.first_content(
                {
                    "type": "content_block_delta",
                    "delta": {"type": "thinking_delta", "thinking": "x"},
                }
            )
        )
        self.assertTrue(
            self.module.first_content(
                {
                    "type": "content_block_delta",
                    "delta": {"type": "input_json_delta", "partial_json": "{"},
                }
            )
        )
        self.assertFalse(
            self.module.first_content(
                {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": ""},
                }
            )
        )

    def test_stream_done_is_message_stop_only(self) -> None:
        self.assertTrue(self.module.stream_done({"type": "message_stop"}))
        self.assertFalse(self.module.stream_done({"type": "message_delta"}))
        self.assertFalse(self.module.stream_done("[DONE]"))

    def test_bodies_keep_anthropic_and_chat_shapes_apart(self) -> None:
        anthropic = self.module.body_for(True, "messages-translate", True)
        self.assertEqual(anthropic["max_tokens"], 64)
        self.assertTrue(anthropic["stream"])
        self.assertNotIn("temperature", anthropic)
        chat = self.module.body_for(False, "mock", False)
        self.assertNotIn("stream", chat)
        self.assertEqual(chat["max_tokens"], 16)
        self.assertEqual(chat["temperature"], 0)

    def test_scenarios_route_each_path_to_the_right_upstream(self) -> None:
        by_name = {
            scenario.name: scenario
            for scenario in self.module.scenarios("http://mock", "http://gateway")
        }
        self.assertEqual(by_name["chat-gateway"].model, "mock")
        self.assertEqual(by_name["chat-renamed"].model, "chat-renamed")
        self.assertEqual(by_name["messages-passthrough"].reference, "messages-direct")
        self.assertEqual(by_name["messages-translate"].reference, "chat-direct")
        self.assertTrue(by_name["messages-direct"].messages)
        self.assertFalse(by_name["chat-direct"].messages)
        self.assertEqual(by_name["messages-direct"].path, "/v1/messages")
        self.assertEqual(by_name["chat-direct"].path, "/v1/chat/completions")


if __name__ == "__main__":
    unittest.main()
