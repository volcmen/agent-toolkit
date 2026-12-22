# Waiting on slow work

When the next step depends on CI, a deploy, build, server, test suite,
container, or queue, observe the terminal condition; never sleep for a guessed
delay. Use the highest available option:

1. Event or stream: `Monitor` on a command, log, state-change stream, or
   bounded poller that emits only on state change. A watch always carries a
   deadline of at most 30 minutes, 10 in a single-prompt `-p` run, and notifies
   on expiry so it can be re-armed; there is no unbounded watch.
2. Native wait under `timeout <s>` (exit 124 on expiry): `glab ci status --wait`, `gh pr checks --watch`, `kubectl wait`,
   `kubectl rollout status`, `docker wait`, `docker compose up --wait`, a test
   command that exits. Anything beyond a few seconds runs with
   `run_in_background: true`.
3. Bounded condition loop that checks the real condition, tolerates transient
   read failures, exits on success or failure, and enforces a deadline:
   `timeout 120 sh -c 'until curl -fsS URL >/dev/null 2>&1; do sleep 1; done'`
4. `/loop` or `CronCreate` only when the state cannot be observed continuously;
   both are session-scoped, so durable work needs a routine, CI workflow, or the
   platform's scheduler.

Call `Monitor` only when your tool list names it; when deferred, load it first
with `ToolSearch` (`select:Monitor`). Without it, as in a subagent, wait in the
foreground: the command itself with the Bash `timeout` raised to cover it, else
option 3.

Never block the main turn when background execution exists. Do not poll what
the harness already notifies (background tasks, subagents). Every watcher has a
deadline and recognizes success, failure, cancellation, and timeout; silence is
not success. Local ports poll in seconds, remote APIs and CI every 30–60 s.
Emit transitions, not heartbeats. Report the observed terminal state and its
evidence; stop monitors when done. Browser: wait for a selector, URL, or DOM
condition, then re-snapshot. Filesystem: `fswatch`. Jenkins MCP: re-evaluate
every 30–60 s, authenticate once, fetch the console log once after a final state.
