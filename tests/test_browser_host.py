"""Tests for host-aware browser routing in ~/job: every host uses its own browser tool."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import browser_host
import prepare
import scrape


class JobBrowserHostTests(unittest.TestCase):
    def test_host_detection_priority(self) -> None:
        self.assertEqual(
            browser_host.detect_agent_host(env={"ANTIGRAVITY_AGENT": "1", "OPENCODE_API_KEY": "x"}),
            "antigravity",
        )
        self.assertEqual(
            browser_host.detect_agent_host(env={"LLM_BACKEND": "claude-sub"}),
            "claude",
        )
        self.assertEqual(
            browser_host.detect_agent_host(env={"OPENCODE_ORCHESTRATOR_PROVIDER": "go"}),
            "opencode",
        )

    def test_every_host_gets_its_own_browser_tool_and_no_relay(self) -> None:
        for env, host in (
            ({"ANTIGRAVITY_AGENT": "1"}, "antigravity"),
            ({"LLM_BACKEND": "claude-sub"}, "claude"),
            ({"OPENCODE_ORCHESTRATOR_PROVIDER": "go"}, "opencode"),
        ):
            prof = browser_host.host_browser_profile(env=env)
            self.assertEqual(prof["host"], host)
            self.assertNotIn("browser-control", prof["driver"] + prof["label"] + prof["how"])
        self.assertFalse(hasattr(browser_host, "uses_browser_control"))

    def test_prepare_and_send_one_time_delegate_under_antigravity_and_claude(self) -> None:
        sample_row = {
            "person": "Asha Rao (https://www.linkedin.com/in/asharao)",
            "handle": "asharao",
            "company": "Acme",
            "role": "Senior Android Engineer (1234567890)",
            "url": "https://www.linkedin.com/in/asharao",
            "note_text": "Hi Asha, saw the Acme Android role (Kotlin/Compose): https://da.gd/abc & https://github.com/u - happy to connect for a referral?",
        }
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_AGENT": "1"}, clear=False), \
             mock.patch.object(prepare, "staged_notes", return_value=[sample_row]), \
             mock.patch.object(prepare, "eval_note", return_value=[]):
            out = prepare.prepare(limit=5)
        self.assertEqual(out["status"], "browser_host_required")
        self.assertEqual(out["host"], "antigravity")
        self.assertEqual(len(out["items"]), 1)
        self.assertIn("vanityName=asharao", out["items"][0]["invite_url"])

        clean_claude = {
            **{k: "" for k in browser_host._ANTIGRAVITY_ENV_KEYS},
            **{k: "" for k in browser_host._OPENCODE_ENV_KEYS},
            "LLM_BACKEND": "claude-sub",
        }
        with mock.patch.dict(os.environ, clean_claude, clear=False), \
             mock.patch.object(prepare, "eval_note", return_value=[]):
            one = prepare.send_one_time_request(
                "https://www.linkedin.com/in/asharao",
                sample_row["note_text"],
                confirm=True,
            )
        self.assertEqual(one["status"], "browser_host_required")
        self.assertEqual(one["host"], "claude")

        clean_oc = {
            **{k: "" for k in browser_host._ANTIGRAVITY_ENV_KEYS},
            **{k: "" for k in browser_host._CLAUDE_ENV_KEYS},
            "LLM_BACKEND": "opencode",
        }
        with mock.patch.dict(os.environ, clean_oc, clear=False), \
             mock.patch("subprocess.run") as run_mock, \
             mock.patch.object(prepare, "staged_notes", return_value=[sample_row]), \
             mock.patch.object(prepare, "eval_note", return_value=[]):
            out = prepare.prepare(limit=5)
        run_mock.assert_not_called()
        self.assertEqual(out["status"], "browser_host_required")
        self.assertEqual(out["driver"], "host-browser")

    def test_scrape_browser_raises_host_browser_required_under_antigravity(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_AGENT": "1"}, clear=False):
            with self.assertRaises(browser_host.HostBrowserRequired) as ctx:
                scrape.Browser()
        self.assertIn("BROWSER_HOST_REQUEST", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
