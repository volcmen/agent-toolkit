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

SPEC = importlib.util.spec_from_file_location("guard_isaac_kill", Path(__file__).resolve().parents[1] / "hooks/guard-isaac-kill.py")
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)

ISAAC = {100: "bun src/cli.ts start --reload", 101: "bun src/cli.ts core", 102: "claude --session-id lead"}
INCIDENT_EARLY = (
    "cd apps/event-simulator; sleep 2; curl -s -i 127.0.0.1:18081/healthz | head -20; echo; "
    'pkill -TERM -f "src/cli.ts start"; sleep 1; cat $S/out.txt'
)
INCIDENT_LATE = (
    "(EVENT_SIM_PORT=18080 timeout 60 mise run start > $S/start.log 2>&1 &) ; "
    "timeout 50 sh -c 'until curl -fsS http://127.0.0.1:18080/healthz >/dev/null 2>&1; do sleep 1; done'; echo up=$?; "
    'pkill -f "src/cli.ts start"; tail -5 $S/start.log'
)


@contextlib.contextmanager
def isolated(home, **variables):
    """A process environment where only the given state directory variables exist and HOME is a temporary folder."""
    kept = {name: value for name, value in os.environ.items() if name != "ISAAC_STATE_DIR"}
    with mock.patch.dict(os.environ, {**kept, "HOME": home, **variables}, clear=True):
        yield


def matching(table):
    seen = []

    def match(args):
        seen.append(list(args))
        return table.get(tuple(args), set())

    match.seen = seen
    return match


class Targets(unittest.TestCase):
    def test_the_incident_commands_are_refused_while_isaac_runs(self):
        match = matching({("-f", "src/cli.ts start"): {100, 4242}})
        for command in (INCIDENT_EARLY, INCIDENT_LATE):
            with self.subTest(command=command):
                self.assertIn("pid 100", guard.reason(command, ISAAC, match) or "")

    def test_every_kill_shape_that_reaches_isaac_is_refused(self):
        match = matching({("-f", "isaac"): {101}, ("-x", "bun"): {100, 101}, ("-x", "claude"): {102}})
        for command in (
            "kill 100",
            "kill -9 101",
            "pgrep -f isaac | xargs kill",
            "kill $(pgrep -f isaac)",
            "kill `pgrep -f isaac`",
            "bash -c 'pkill -f isaac'",
            "timeout -s KILL 5 pkill -f isaac",
            "sudo pkill -9 -f isaac 2>/dev/null",
            "env FOO=1 pkill --signal TERM -f isaac",
            "pkill -lf isaac",
            "killall bun",
            "killall -9 claude",
            "/usr/bin/pkill -KILL -f isaac >> /tmp/out 2>&1",
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(guard.reason(command, ISAAC, match))

    def test_commands_that_cannot_reach_isaac_stay_silent(self):
        match = matching({("-f", "isaac"): {101}, ("-f", "next dev"): {555}, ("-x", "bun"): {100}})
        for command in (
            'pkill -f "next dev"',
            "kill 555",
            "pgrep -f isaac",
            'echo "pkill -f isaac"',
            "git commit -m 'pkill -f isaac'",
            "killall -s bun",
            "cat <<'EOF'\npkill -f isaac\nEOF\n",
            "ls -la",
        ):
            with self.subTest(command=command):
                self.assertIsNone(guard.reason(command, ISAAC, match))

    def test_nothing_is_refused_when_isaac_is_not_running(self):
        self.assertIsNone(guard.reason(INCIDENT_LATE, {}, matching({("-f", "src/cli.ts start"): {100}})))

    def test_signal_and_listing_flags_never_reach_the_pgrep_question(self):
        entropy = int.from_bytes(os.urandom(8), "big")
        rng = random.Random(entropy)
        signals = ["-9", "-15", "-TERM", "-KILL", "-HUP", "-USR1", "-SIGTERM", "--signal=TERM", "--signal TERM", ""]
        redirects = ["", " 2>/dev/null", " >/dev/null 2>&1", " &>/dev/null", " >> log"]
        for _ in range(200):
            pattern = rng.choice(["src/cli.ts start", "bun test", "next dev", "isaac"])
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
            (Path(state) / "isaac.lock").write_text(f"{launcher.pid}\n")
            deadline = time.monotonic() + 5
            while not guard.pgrep(["-f", f"sleep {marker}"]) and time.monotonic() < deadline:
                time.sleep(0.05)
            with isolated(home=state, ISAAC_STATE_DIR=state):
                refused = self.decision(f"pkill -f 'sleep {marker}'")
                stranger = self.decision(f"pkill -f 'sleep {marker}9'")
        self.assertEqual((refused or {}).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
        self.assertIsNone(stranger)

    def decision(self, command):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            guard.main(io.StringIO(json.dumps({"tool_input": {"command": command}})))
        return json.loads(out.getvalue()) if out.getvalue() else None


def dead_pid():
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


class EveryStateDirectory(unittest.TestCase):
    """A launcher may sit in the default state directory or in the one ISAAC_STATE_DIR names."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.override = self.root / "override"
        self.default = self.home / ".local/state/isaac"
        for directory in (self.override, self.default):
            directory.mkdir(parents=True)
        self.command = f"kill {os.getpid()}"

    def lock(self, directory, pid):
        (directory / guard.LOCK_NAME).write_text(f"{pid}\n")

    def refused(self):
        with isolated(home=str(self.home), ISAAC_STATE_DIR=str(self.override)):
            return guard.reason(self.command)

    def test_a_live_launcher_in_either_directory_is_refused(self):
        for directory, other in ((self.override, self.default), (self.default, self.override)):
            with self.subTest(place=directory):
                self.lock(other, dead_pid())
                self.lock(directory, os.getpid())
                self.assertIn(f"pid {os.getpid()}", self.refused() or "")

    def test_nothing_is_refused_when_every_lock_is_dead_unreadable_or_missing(self):
        self.assertIsNone(self.refused())
        self.lock(self.override, dead_pid())
        self.lock(self.default, 0)
        self.assertIsNone(self.refused())
        self.lock(self.override, "not a pid")
        self.assertIsNone(self.refused())

    def test_one_directory_reached_by_two_paths_is_read_once(self):
        self.override.rmdir()
        self.override.symlink_to(self.default)
        self.lock(self.default, os.getpid())
        with isolated(home=str(self.home), ISAAC_STATE_DIR=str(self.override)):
            self.assertEqual(len(guard.state_dirs()), 1)
        self.assertIsNotNone(self.refused())

    def test_a_lock_file_holding_a_huge_number_does_not_hide_a_live_launcher_elsewhere(self):
        self.lock(self.override, 10**30)
        self.lock(self.default, os.getpid())
        self.assertIsNotNone(self.refused())

    def test_a_missing_state_directory_does_not_break_the_guard(self):
        with isolated(home=str(self.root / "no-home"), ISAAC_STATE_DIR=str(self.root / "gone")):
            self.assertIsNone(guard.reason(self.command))


if __name__ == "__main__":
    unittest.main()
