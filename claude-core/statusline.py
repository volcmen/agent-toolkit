#!/usr/bin/env python3
"""Claude Code status line.

Reads session JSON on stdin and prints three rows:
  1. identity   [Model] ⚡effort  🧠  📁 dir  🌿 branch +staged ~modified ?untracked ↑↓  🌲 worktree  🔗 PR
  2. context    ████████░░░░░░  29% (290k/1.0M)  💰 $9.43  🕐 1h 44m  🔄 cache
  3. limits     5h ▰▰▰▱▱ 63% ↻2h13m  7d ▰▰▱▱▱ 41% ↻3d11h  ✏️ +156 −23  "session"  v2.x

Fields: https://code.claude.com/docs/en/statusline#available-data
Standard library only, so it starts fast on every refresh.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata

# ── Palette (truecolor, soft "mocha" tones) ─────────────────────────────────
def rgb(h: str) -> str:
    return f"\x1b[38;2;{int(h[1:3], 16)};{int(h[3:5], 16)};{int(h[5:7], 16)}m"


RESET, BOLD, DIM = "\x1b[0m", "\x1b[1m", "\x1b[2m"
C = {
    "model": rgb("#89dceb"),  # sky
    "effort": rgb("#f9e2af"),  # yellow
    "dir": rgb("#cdd6f4"),  # text
    "branch": rgb("#cba6f7"),  # mauve
    "green": rgb("#a6e3a1"),
    "yellow": rgb("#f9e2af"),
    "peach": rgb("#fab387"),
    "red": rgb("#f38ba8"),
    "blue": rgb("#89b4fa"),
    "teal": rgb("#94e2d5"),
    "gold": rgb("#e5c07b"),
    "muted": rgb("#7f849c"),  # overlay1
    "faint": rgb("#45475a"),  # surface1
}
EFFORT_COLOR = {"low": "muted", "medium": "teal", "high": "effort", "xhigh": "peach", "max": "red"}
GAP = "  "


def paint(text: str, color: str, *, bold: bool = False) -> str:
    return f"{BOLD if bold else ''}{C[color]}{text}{RESET}"


def level(pct: float) -> str:
    return "red" if pct >= 80 else "peach" if pct >= 65 else "yellow" if pct >= 50 else "green"


# ── Formatting helpers ──────────────────────────────────────────────────────
def human(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.0f}k"
    return str(int(n))


def duration(seconds: float) -> str:
    s = max(int(seconds), 0)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def until(epoch: float | None) -> str:
    return duration(epoch - time.time()) if epoch else ""


def bar(pct: float, width: int, full: str = "█", empty: str = "░") -> str:
    """Bar with an eighth-block leading edge for smooth progress."""
    pct = max(0.0, min(pct, 100.0))
    color = C[level(pct)]
    if full == "█":
        cells = pct / 100 * width
        whole = int(cells)
        frac = int((cells - whole) * 8)
        edge = " ▏▎▍▌▋▊▉"[frac] if whole < width and frac else ""
        filled = "█" * whole + edge.strip()
    else:
        filled = full * round(pct / 100 * width)
    rest = width - len(filled)
    return f"{color}{filled}{C['faint']}{empty * rest}{RESET}"


def link(url: str, text: str) -> str:
    return f"\x1b]8;;{url}\x1b\\{text}\x1b]8;;\x1b\\"


ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;;.*?\x1b\\")


def width(text: str) -> int:
    plain = ANSI.sub("", text)
    w = 0
    for ch in plain:
        if unicodedata.combining(ch) or ch == "️":
            continue
        w += 2 if unicodedata.east_asian_width(ch) in "WF" else 1
    return w


def fit(segments: list[tuple[int, str]], max_width: int) -> str:
    """Join segments; drop the lowest-priority ones (highest number) until it fits."""
    segs = [s for s in segments if s[1]]
    while segs:
        line = GAP.join(text for _, text in segs)
        if width(line) <= max_width or len(segs) == 1:
            return line
        drop = max(range(len(segs)), key=lambda i: (segs[i][0], i))
        segs.pop(drop)
    return ""


# ── Git (cached per session; `git status` can be slow in big repos) ─────────
def git_info(cwd: str, session_id: str) -> dict:
    cache = os.path.join(tempfile.gettempdir(), f"claude-statusline-git-{session_id or 'none'}.json")
    try:
        if time.time() - os.path.getmtime(cache) < 5:
            with open(cache) as f:
                return json.load(f)
    except (OSError, ValueError):
        pass

    info: dict = {}
    try:
        out = subprocess.run(
            ["git", "--no-optional-locks", "-C", cwd, "status", "--porcelain=v2", "--branch"],
            capture_output=True, text=True, timeout=2,
        )
        if out.returncode == 0:
            staged = modified = untracked = conflicts = 0
            ahead = behind = 0
            branch = oid = ""
            for ln in out.stdout.splitlines():
                if ln.startswith("# branch.head "):
                    branch = ln.split(" ", 2)[2]
                elif ln.startswith("# branch.oid "):
                    oid = ln.split(" ", 2)[2][:7]
                elif ln.startswith("# branch.ab "):
                    a, b = ln.split()[2:4]
                    ahead, behind = int(a), -int(b)
                elif ln[:2] in ("1 ", "2 "):
                    xy = ln[2:4]
                    staged += xy[0] != "."
                    modified += xy[1] != "."
                elif ln.startswith("u "):
                    conflicts += 1
                elif ln.startswith("? "):
                    untracked += 1
            info = {
                "branch": branch if branch != "(detached)" else f"@{oid}",
                "staged": staged, "modified": modified, "untracked": untracked,
                "conflicts": conflicts, "ahead": ahead, "behind": behind,
            }
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        with open(cache, "w") as f:
            json.dump(info, f)
    except OSError:
        pass
    return info


# ── Rows ────────────────────────────────────────────────────────────────────
def row_identity(d: dict, git: dict) -> list[tuple[int, str]]:
    segs: list[tuple[int, str]] = []
    model = (d.get("model") or {}).get("display_name") or "Claude"
    segs.append((0, paint(f"[{model}]", "model", bold=True)))

    effort = (d.get("effort") or {}).get("level")
    mode = ""
    if effort:
        mode = paint(f"⚡{effort}", EFFORT_COLOR.get(effort, "effort"))
    if (d.get("thinking") or {}).get("enabled"):
        mode += (" " if mode else "") + paint("🧠", "muted")
    if d.get("fast_mode"):
        mode += (" " if mode else "") + paint("🚀fast", "peach", bold=True)
    segs.append((1, mode))

    if agent := (d.get("agent") or {}).get("name"):
        segs.append((3, paint(f"🤖 {agent}", "teal")))

    ws = d.get("workspace") or {}
    cwd = ws.get("current_dir") or d.get("cwd") or ""
    project = ws.get("project_dir") or ""
    where = paint(f"📁 {os.path.basename(cwd) or cwd}", "dir")
    if project and cwd != project and not cwd.startswith(project + os.sep):
        where += paint(f" ← {os.path.basename(project)}", "muted")
    elif project and cwd.startswith(project + os.sep):
        where = paint(f"📁 {os.path.basename(project)}", "dir") + paint(f"/{os.path.relpath(cwd, project)}", "muted")
    if extra := len(ws.get("added_dirs") or []):
        where += paint(f" +{extra}", "muted")
    segs.append((0, where))

    if git.get("branch"):
        g = paint(f"🌿 {git['branch']}", "branch", bold=True)
        marks = [
            ("staged", "+", "green"), ("modified", "~", "yellow"), ("untracked", "?", "muted"),
            ("conflicts", "!", "red"), ("ahead", "↑", "teal"), ("behind", "↓", "red"),
        ]
        bits = [paint(f"{sym}{git[k]}", col) for k, sym, col in marks if git.get(k)]
        if bits:
            g += " " + " ".join(bits)
        segs.append((0, g))

    wt = (d.get("worktree") or {}).get("name") or ws.get("git_worktree")
    if wt:
        segs.append((2, paint(f"🌲 {wt}", "teal")))

    if pr := d.get("pr"):
        state = pr.get("review_state") or ""
        col = {"approved": "green", "changes_requested": "red", "draft": "muted"}.get(state, "yellow")
        icon = {"approved": "✔", "changes_requested": "✘", "draft": "✎"}.get(state, "●")
        label = f"🔗 #{pr.get('number')} {icon}"
        segs.append((2, paint(link(pr["url"], label) if pr.get("url") else label, col)))

    if (repo := ws.get("repo")) and repo.get("name"):
        segs.append((5, paint(f"{repo.get('owner')}/{repo['name']}", "faint")))

    style = (d.get("output_style") or {}).get("name")
    if style and style != "default":
        segs.append((4, paint(f"🎨 {style}", "muted")))
    if vim := (d.get("vim") or {}).get("mode"):
        segs.append((1, paint(f" {vim} ", "blue", bold=True)))
    return segs


def row_context(d: dict, max_width: int) -> list[tuple[int, str]]:
    segs: list[tuple[int, str]] = []
    cw = d.get("context_window") or {}
    pct = float(cw.get("used_percentage") or 0)
    used, size = cw.get("total_input_tokens") or 0, cw.get("context_window_size") or 0
    bar_w = 24 if max_width >= 100 else 14 if max_width >= 70 else 8
    ctx = f"{bar(pct, bar_w)}  {paint(f'{pct:.0f}%', level(pct), bold=True)}"
    if size:
        ctx += paint(f" ({human(used)}/{human(size)})", "muted")
    if d.get("exceeds_200k_tokens") and size <= 200_000:
        ctx += paint(" ⚠", "red")
    segs.append((0, ctx))

    cost = d.get("cost") or {}
    segs.append((1, paint(f"💰 ${cost.get('total_cost_usd') or 0:.2f}", "gold")))
    total_ms, api_ms = cost.get("total_duration_ms") or 0, cost.get("total_api_duration_ms") or 0
    clock = paint(f"🕐 {duration(total_ms / 1000)}", "dir")
    if api_ms:
        clock += paint(f" ({duration(api_ms / 1000)} api)", "faint")
    segs.append((1, clock))

    if pc := d.get("prompt_cache"):
        hit = pc.get("hit_ratio")
        txt = f"🔄 {hit * 100:.0f}%" if hit is not None else "🔄"
        if pc.get("warm") and pc.get("expires_at"):
            segs.append((2, paint(txt, "teal") + paint(f" {until(pc['expires_at'])}", "muted")))
        else:
            segs.append((2, paint(txt + " cold", "muted")))
    return segs


def row_limits(d: dict) -> list[tuple[int, str]]:
    segs: list[tuple[int, str]] = []
    rl = d.get("rate_limits") or {}
    for key, label, prio in (("five_hour", "5h", 0), ("seven_day", "7d", 0)):
        w = rl.get(key) or {}
        if (p := w.get("used_percentage")) is None:
            continue
        s = f"{paint(label, 'muted')} {bar(p, 10, '▰', '▱')} {paint(f'{p:.0f}%', level(p), bold=True)}"
        if reset := until(w.get("resets_at")):
            s += paint(f" ↻ {reset}", "faint")
        segs.append((prio, s))
    if (sp := rl.get("spend_limit")) and sp.get("used_percentage") is not None:
        p = sp["used_percentage"]
        amount = f"${sp['used_usd']:.2f}/${sp['limit_usd']:.0f}" if sp.get("used_usd") is not None else f"{p:.0f}%"
        s = f"{paint('spend', 'muted')} {bar(p, 10, '▰', '▱')} {paint(amount, level(p), bold=True)}"
        if reset := until(sp.get("resets_at")):
            s += paint(f" ↻ {reset}", "faint")
        segs.append((0, s))

    cost = d.get("cost") or {}
    added, removed = cost.get("total_lines_added") or 0, cost.get("total_lines_removed") or 0
    if added or removed:
        segs.append((1, paint("✏️ ", "muted") + paint(f"+{added}", "green") + " " + paint(f"−{removed}", "red")))
    if name := d.get("session_name"):
        segs.append((2, paint(f"💬 {name}", "muted")))
    if ver := d.get("version"):
        segs.append((3, paint(f"v{ver}", "faint")))
    return segs


def main() -> None:
    try:
        d = json.load(sys.stdin)
    except ValueError:
        print(paint("[statusline] no data", "muted"))
        return

    max_width = max(int(os.environ.get("COLUMNS") or 120) - 4, 20)
    ws = d.get("workspace") or {}
    git = git_info(ws.get("current_dir") or d.get("cwd") or os.getcwd(), d.get("session_id") or "")

    for segs in (row_identity(d, git), row_context(d, max_width), row_limits(d)):
        if line := fit(segs, max_width):
            print(line)


if __name__ == "__main__":
    main()
