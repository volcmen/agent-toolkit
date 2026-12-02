import contextlib
import importlib.util
import io
import json
import os
import random
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location("guard_desk_kill", Path(__file__).resolve().parents[1] / "hooks/guard-desk-kill.py")
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)

DESK = {100: "bun src/cli.ts start --reload", 101: "bun src/cli.ts core", 102: "claude --session-id lead"}
INCIDENT_EARLY = (
    "cd apps/event-simulator; sleep 2; curl -s -i 127.0.0.1:18081/healthz | head -20; echo; "
    'pkill -TERM -f "src/cli.ts start"; sleep 1; cat $S/out.txt'
)
INCIDENT_LATE = (
    "(EVENT_SIM_PORT=18080 timeout 60 mise run start > $S/start.log 2>&1 &) ; "
    "timeout 50 sh -c 'until curl -fsS http://127.0.0.1:18080/healthz >/dev/null 2>&1; do sleep 1; done'; echo up=$?; "
    'pkill -f "src/cli.ts start"; tail -5 $S/start.log'
)


def matching(table):
    seen = []

    def match(args):
        seen.append(list(args))
        return table.get(tuple(args), set())

    match.seen = seen
    return match


class Targets(unittest.TestCase):
    def test_the_incident_commands_are_refused_while_desk_runs(self):
        match = matching({("-f", "src/cli.ts start"): {100, 4242}})
        for command in (INCIDENT_EARLY, INCIDENT_LATE):
            with self.subTest(command=command):
                self.assertIn("pid 100", guard.reason(command, DESK, match) or "")

    def test_every_kill_shape_that_reaches_desk_is_refused(self):
        match = matching({("-f", "desk"): {101}, ("-x", "bun"): {100, 101}, ("-x", "claude"): {102}})
        for command in (
            "kill 100",
            "kill -9 101",
            "pgrep -f desk | xargs kill",
            "kill $(pgrep -f desk)",
            "kill `pgrep -f desk`",
            "bash -c 'pkill -f desk'",
            "timeout -s KILL 5 pkill -f desk",
            "sudo pkill -9 -f desk 2>/dev/null",
            "env FOO=1 pkill --signal TERM -f desk",
            "pkill -lf desk",
            "killall bun",
            "killall -9 claude",
            "/usr/bin/pkill -KILL -f desk >> /tmp/out 2>&1",
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(guard.reason(command, DESK, match))

    def test_commands_that_cannot_reach_desk_stay_silent(self):
        match = matching({("-f", "desk"): {101}, ("-f", "next dev"): {555}, ("-x", "bun"): {100}})
        for command in (
            'pkill -f "next dev"',
            "kill 555",
            "pgrep -f desk",
            'echo "pkill -f desk"',
            "git commit -m 'pkill -f desk'",
            "killall -s bun",
            "cat <<'EOF'\npkill -f desk\nEOF\n",
            "ls -la",
        ):
            with self.subTest(command=command):
                self.assertIsNone(guard.reason(command, DESK, match))

    def test_nothing_is_refused_when_desk_is_not_running(self):
        self.assertIsNone(guard.reason(INCIDENT_LATE, {}, matching({("-f", "src/cli.ts start"): {100}})))

    def test_signal_and_listing_flags_never_reach_the_pgrep_question(self):
        entropy = int.from_bytes(os.urandom(8), "big")
        rng = random.Random(entropy)
        signals = ["-9", "-15", "-TERM", "-KILL", "-HUP", "-USR1", "-SIGTERM", "--signal=TERM", "--signal TERM", ""]
        redirects = ["", " 2>/dev/null", " >/dev/null 2>&1", " &>/dev/null", " >> log"]
        for _ in range(200):
            pattern = rng.choice(["src/cli.ts start", "bun test", "next dev", "desk"])
            flags = ["-f", rng.choice(["", "-l", "-I"])]
            rng.shuffle(flags)
            words = [rng.choice(signals), *flags, json.dumps(pattern)]
            command = "pkill " + " ".join(word for word in words if word) + rng.choice(redirects)
            match = matching({})
            guard.targets(command, match)
            self.assertEqual(match.seen, [["-f", pattern]], f"entropy={entropy} command={command!r}")


class LiveProcesses(unittest.TestCase):
    def test_a_pattern_matching_the_launcher_child_is_refused_and_a_stranger_is_not(self):
        marker = f"{3000 + random.randrange(10**6)}.{os.getpid()}"
        launcher = subprocess.Popen(["sh", "-c", "sleep $MARKER & wait"], env={**os.environ, "MARKER": marker})
        self.addCleanup(launcher.wait)
        self.addCleanup(launcher.terminate)
        self.addCleanup(subprocess.run, ["pkill", "-P", str(launcher.pid)])
        with tempfile.TemporaryDirectory() as state:
            (Path(state) / "desk.lock").write_text(f"{launcher.pid}\n")
            deadline = time.monotonic() + 5
            while not guard.pgrep(["-f", f"sleep {marker}"]) and time.monotonic() < deadline:
                time.sleep(0.05)
            with mock.patch.dict(os.environ, {"DESK_STATE_DIR": state}):
                refused = self.decision(f"pkill -f 'sleep {marker}'")
                stranger = self.decision(f"pkill -f 'sleep {marker}9'")
        self.assertEqual((refused or {}).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
        self.assertIsNone(stranger)

    def decision(self, command):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            guard.main(io.StringIO(json.dumps({"tool_input": {"command": command}})))
        return json.loads(out.getvalue()) if out.getvalue() else None


if __name__ == "__main__":
    unittest.main()
