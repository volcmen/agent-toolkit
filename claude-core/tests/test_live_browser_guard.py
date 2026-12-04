#!/usr/bin/env python3

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

LB = Path(__file__).resolve().parents[1] / "skills/live-browser/scripts/lb"
SESSION = "claude-guard-test-ab12"


def runtime_available() -> bool:
    if shutil.which("bun"):
        return True
    node = shutil.which("node")
    if not node:
        return False
    major = subprocess.run([node, "-p", "process.versions.node.split('.')[0]"], capture_output=True, text=True, check=False).stdout
    return major.strip().isdigit() and int(major) >= 22


@unittest.skipUnless(runtime_available(), "needs bun or node >= 22")
class AllowlistGuard(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sockets = Path(tmp.name)
        (self.sockets / "lb").mkdir()
        (self.sockets / "lb" / f"{SESSION}.json").write_text(json.dumps({"name": SESSION, "tabs": ["T1"]}))
        self.calls = self.sockets / "calls.log"
        stub = self.sockets / "stub.sh"
        stub.write_text(
            f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done >> {self.calls}\n'
            f'printf "config=%s socket=%s\\n" "${{AGENT_BROWSER_CONFIG-unset}}" "${{AGENT_BROWSER_SOCKET_DIR-unset}}" > {self.sockets}/env.log\n'
            f'[ -z "$STUB_EXIT" ] || exit "$STUB_EXIT"\n'
        )
        stub.chmod(0o755)
        self.env = {**os.environ, "AGENT_BROWSER_SOCKET_DIR": str(self.sockets), "AGENT_BROWSER_CONFIG": "/nonexistent.json", "LIVE_BROWSER_AB": str(stub)}

    def lb(self, *args):
        return subprocess.run([str(LB), *args], env=self.env, capture_output=True, text=True, check=False)

    def stub_args(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_allowed_command_passes_its_arguments_through_unchanged(self):
        result = self.lb("x", SESSION, "eval", "--stdin", "-i", "--text", "a b")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stub_args()[-5:], ["eval", "--stdin", "-i", "--text", "a b"])
        self.assertIn("--content-boundaries", self.stub_args())
        self.assertEqual(self.stub_args()[self.stub_args().index("--session") + 1], SESSION)

    def test_refused_requests_exit_2_without_running_agent_browser(self):
        refused = [
            ("x", SESSION, "cookies"),
            ("x", SESSION, "tab", "new"),
            ("x", SESSION, "close"),
            ("x", SESSION, "batch", "get title", "cookies"),
            ("x", SESSION, "batch"),
            ("x", SESSION, "open", "https://example.com", "--cdp", "9333"),
            ("x", SESSION, "snapshot", "--profile=Default"),
            ("x", SESSION, "click", "@e1", "--new-tab"),
            ("x", SESSION, "--json", "get", "title"),
            ("x", SESSION, "open", "https://example.com", "--", "--cdp"),
            ("x", SESSION, "open", "https://example.com", "-pkernel"),
            ("x", SESSION, "open", "chrome://settings"),
            ("x", SESSION, "open", "file:///etc/passwd"),
            ("x", SESSION, "batch", "get title\nsnapshot"),
            ("x", "bad name", "get", "title"),
            ("x", "../x", "get", "title"),
            ("x", "claude-nobody-ffff", "get", "title"),
            ("list", "--bogus"),
            ("stop", SESSION, "--bogus"),
        ]
        for args in refused:
            with self.subTest(args=args):
                self.assertEqual(self.lb(*args).returncode, 2)
                self.assertEqual(self.stub_args(), [])

    def test_http_and_scheme_less_urls_are_allowed(self):
        for url in ("https://example.com", "example.com:8080/a"):
            with self.subTest(url=url):
                self.assertEqual(self.lb("x", SESSION, "open", url).returncode, 0)

    def test_the_child_exit_code_is_passed_through(self):
        self.env["STUB_EXIT"] = "7"
        self.assertEqual(self.lb("x", SESSION, "get", "title").returncode, 7)

    def test_the_child_sees_only_the_socket_dir_of_the_agent_browser_variables(self):
        self.lb("x", SESSION, "get", "title")
        self.assertEqual((self.sockets / "env.log").read_text().strip(), f"config=unset socket={self.sockets}")

    def test_the_session_runs_under_an_existing_action_policy_file(self):
        self.lb("x", SESSION, "get", "title")
        args = self.stub_args()
        self.assertTrue(Path(args[args.index("--action-policy") + 1]).is_file())

    def test_stop_refuses_a_path_traversing_name(self):
        result = self.lb("stop", "../x")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.stub_args(), [])

    def test_close_is_pointed_at_stop(self):
        self.assertIn("lb stop", self.lb("x", SESSION, "quit").stderr)


if __name__ == "__main__":
    unittest.main()
