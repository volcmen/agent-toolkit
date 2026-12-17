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


@contextlib.contextmanager
def isolated(home, **variables):
    """A process environment where only the given state directory variables exist and HOME is a temporary folder."""
    kept = {name: value for name, value in os.environ.items() if name not in guard.STATE_DIR_VARIABLES}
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
            with isolated(home=state, DESK_STATE_DIR=state):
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
    """Isaac and desk share one lock file name, but a launcher may sit in any of four state directories."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.variable_dirs = {name: self.root / name.lower() for name in guard.STATE_DIR_VARIABLES}
        self.default_dirs = {name: self.home / ".local/state" / name for name in ("isaac", "desk")}
        for directory in [*self.variable_dirs.values(), *self.default_dirs.values()]:
            directory.mkdir(parents=True)
        self.command = f"kill {os.getpid()}"

    def environment(self, variables=True):
        values = {name: str(directory) for name, directory in self.variable_dirs.items()} if variables else {}
        return isolated(home=str(self.home), **values)

    def lock(self, directory, pid):
        (directory / guard.LOCK_NAME).write_text(f"{pid}\n")

    def refused(self, variables=True):
        with self.environment(variables):
            return guard.reason(self.command)

    def test_a_live_launcher_in_any_one_of_the_four_directories_is_refused(self):
        places = {**{f"variable {name}": directory for name, directory in self.variable_dirs.items()},
                  **{f"home {name}": directory for name, directory in self.default_dirs.items()}}
        for label, directory in places.items():
            with self.subTest(place=label):
                self.lock(directory, os.getpid())
                self.assertIn(f"pid {os.getpid()}", self.refused() or "")
                (directory / guard.LOCK_NAME).unlink()

    def test_one_live_launcher_is_enough_when_the_others_are_dead_or_absent(self):
        for directory in (self.variable_dirs["ISAAC_STATE_DIR"], self.default_dirs["isaac"]):
            self.lock(directory, dead_pid())
        self.lock(self.default_dirs["desk"], os.getpid())
        self.assertIsNotNone(self.refused())

    def test_nothing_is_refused_when_every_lock_is_dead_unreadable_or_missing(self):
        self.lock(self.variable_dirs["ISAAC_STATE_DIR"], dead_pid())
        self.lock(self.variable_dirs["DESK_STATE_DIR"], "not a pid")
        self.lock(self.default_dirs["isaac"], 0)
        self.assertIsNone(self.refused())
        self.assertIsNone(self.refused(variables=False))

    def test_the_old_default_dir_is_found_through_a_link_to_the_new_one(self):
        moved = self.default_dirs["isaac"]
        self.default_dirs["desk"].rmdir()
        self.default_dirs["desk"].symlink_to(moved)
        self.lock(moved, os.getpid())
        with self.environment(variables=False):
            self.assertEqual(len(guard.state_dirs()), 1)
            self.assertIsNotNone(guard.reason(self.command))

    def test_the_variables_add_to_the_defaults_and_do_not_replace_them(self):
        self.lock(self.default_dirs["desk"], os.getpid())
        self.assertIsNotNone(self.refused())
        with self.environment():
            self.assertEqual(len(guard.state_dirs()), 4)

    def test_a_lock_file_holding_a_huge_number_does_not_hide_a_live_launcher_elsewhere(self):
        self.lock(self.variable_dirs["ISAAC_STATE_DIR"], 10**30)
        self.lock(self.default_dirs["desk"], os.getpid())
        self.assertIsNotNone(self.refused())

    def test_a_missing_state_directory_does_not_break_the_guard(self):
        with isolated(home=str(self.root / "no-home"), ISAAC_STATE_DIR=str(self.root / "gone")):
            self.assertIsNone(guard.reason(self.command))


if __name__ == "__main__":
    unittest.main()
