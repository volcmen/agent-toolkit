#!/usr/bin/env python3
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("guard_red_write", Path(__file__).resolve().parent / "guard-red-write.py")
red_write = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(red_write)

KILL_WORDS = re.compile(r"\b(pkill|killall|kill|pgrep)\b")
SEPARATOR = re.compile(r"[;&|()\n]+")
REDIRECT = re.compile(r"[<>&]*[<>][<>&]*")
SIGNAL = re.compile(r"-(\d+|[A-Z][A-Z0-9]+)")
WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "nice", "timeout", "xargs"}
LISTING_FLAGS = set("laqI")
SHELLS = {"bash", "sh", "zsh", "fish"}


# Isaac (formerly desk) keeps its lock under the old file name, so one lock name serves both.
LOCK_NAME = "desk.lock"
STATE_DIR_VARIABLES = ("ISAAC_STATE_DIR", "DESK_STATE_DIR")
STATE_DIR_DEFAULTS = (".local/state/isaac", ".local/state/desk")


def state_dirs():
    """Every directory a launcher may hold its lock in: both variables, both default homes, each once by real path."""
    candidates = [Path(value) for value in (os.environ.get(name) for name in STATE_DIR_VARIABLES) if value]
    candidates += [Path.home() / relative for relative in STATE_DIR_DEFAULTS]
    seen, found = set(), []
    for candidate in candidates:
        real = os.path.realpath(candidate)
        if real not in seen:
            seen.add(real)
            found.append(candidate)
    return found


def alive(pid):
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def live_launchers():
    pids = set()
    for directory in state_dirs():
        try:
            launcher = int((directory / LOCK_NAME).read_text().strip())
        except (OSError, ValueError):
            continue
        if launcher > 0 and alive(launcher):
            pids.add(launcher)
    return pids


def desk_processes():
    launchers = live_launchers()
    if not launchers:
        return {}
    rows = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,command="], capture_output=True, text=True, timeout=5).stdout
    found = {}
    for row in rows.splitlines():
        fields = row.split(None, 2)
        if len(fields) == 3 and (int(fields[0]) in launchers or int(fields[1]) in launchers):
            found[int(fields[0])] = fields[2]
    return found


def pgrep(args):
    try:
        result = subprocess.run(["pgrep", *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {int(line) for line in result.stdout.split() if line.isdigit()} if result.returncode == 0 else set()


def selection(args, signals):
    kept = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if signals and (SIGNAL.fullmatch(arg) or arg.startswith("--signal=")):
            continue
        if signals and arg == "--signal":
            skip_next = True
            continue
        if arg == "-d":
            skip_next = True
            continue
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            letters = "".join(char for char in arg[1:] if char not in LISTING_FLAGS)
            if letters:
                kept.append("-" + letters)
            continue
        kept.append(arg)
    return kept


def killall_targets(args, match):
    if any(arg in ("-s", "-d", "-l", "-help") for arg in args):
        return set()
    names, filters, regex = [], [], False
    index = 0
    while index < len(args):
        arg = args[index]
        value = args[index + 1] if index + 1 < len(args) else None
        if arg == "-c" and value is not None:
            names.append(value)
            index += 1
        elif arg in ("-u", "-t") and value is not None:
            filters += [arg, value]
            index += 1
        elif arg == "-m":
            regex = True
        elif not arg.startswith("-"):
            names.append(arg)
        index += 1
    if not names:
        return match(filters) if filters else set()
    pids = set()
    for name in names:
        pids |= match([*filters, name] if regex else [*filters, "-x", name])
    return pids


def unwrap(words):
    while words:
        program = words[0].rsplit("/", 1)[-1]
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]
        elif program in WRAPPERS:
            words = words[1:]
            while words and (words[0].startswith("-") or (program == "env" and "=" in words[0])):
                takes_value = program == "timeout" and words[0] in ("-s", "-k", "--signal", "--kill-after")
                words = words[2:] if takes_value else words[1:]
            if program == "timeout" and words:
                words = words[1:]
        else:
            return words
    return words


def segments(command):
    try:
        words = red_write.tokens(red_write.strip_heredocs(command.replace("`", " ; ")))
    except ValueError:
        return []
    found, current, redirected = [], [], False
    for word in words + [";"]:
        if word and SEPARATOR.fullmatch(word):
            if current:
                found.append(current)
            current, redirected = [], False
        elif REDIRECT.fullmatch(word):
            if current and current[-1].isdigit():
                current.pop()
            redirected = True
        elif redirected:
            redirected = False
        elif word != "$":
            current.append(word)
    return found


def targets(command, match):
    parts = [unwrap(part) for part in segments(command)]
    feeds_kill = any(part and part[0].rsplit("/", 1)[-1] == "kill" for part in parts)
    pids = set()
    for part in parts:
        if not part:
            continue
        program, args = part[0].rsplit("/", 1)[-1], part[1:]
        if program in SHELLS:
            for index, option in enumerate(args[:-1]):
                if option.startswith("-") and not option.startswith("--") and "c" in option[1:]:
                    pids |= targets(args[index + 1], match)
        elif program == "pkill":
            pids |= match(selection(args, signals=True))
        elif program == "pgrep" and feeds_kill:
            pids |= match(selection(args, signals=False))
        elif program == "killall":
            pids |= killall_targets(args, match)
        elif program == "kill":
            pids |= {int(arg) for arg in args if arg.isdigit()}
    return pids


def reason(command, protected=None, match=pgrep):
    if not KILL_WORDS.search(command):
        return None
    protected = desk_processes() if protected is None else protected
    if not protected:
        return None
    hit = sorted(set(protected) & targets(command, match))
    if not hit:
        return None
    listed = "; ".join(f"pid {pid}: {protected[pid][:120]}" for pid in hit)
    return (
        f"this command would also signal the running Isaac (desk) ({listed}). "
        "Signal only processes you started: keep the pid from `$!` when you start one and kill that pid, "
        "or narrow the pattern so it cannot match Isaac. To stop Isaac itself, the user runs `isaac stop` (`desk stop` still works)."
    )


def main(stdin=None):
    try:
        command = json.load(stdin or sys.stdin).get("tool_input", {}).get("command", "") or ""
    except (ValueError, AttributeError):
        return 0
    why = reason(command)
    if why:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "guard-desk-kill: " + why,
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
