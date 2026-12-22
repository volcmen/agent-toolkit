# Architecture

The project has one canonical plugin implementation and product-specific
manifests and bundle templates. Its purpose is deliberately narrow: make a configured Obsidian vault
available as bounded, durable memory without turning the vault into an
unconditional source of instructions.

## Lifecycle

One CLI, `scripts/obsidian_memory.py`, implements every lifecycle verb. Two
delivery paths call it. Claude Code installs the plugin from the workspace
marketplace and runs its lifecycle as a mod: `hooks/mod.json` lists
`hooks/register.ts`, which registers event handlers, three tools, and a
command. Codex runs two command hooks declared in `codex/hooks.json` and
referenced by the Codex manifest. The Claude plugin has no
`hooks/hooks.json`, because Claude Code would load it in addition to the mod.
The shared policy rule is delivered separately per product (see Trust boundaries).

1. `session-start` reads local configuration from
   `~/.config/obsidian-memory/config.json` and prints a token-bounded L0
   capsule containing the current hot-cache item, aggregate task/capture
   counts, and routes to deeper notes. Codex runs it from the `SessionStart`
   hook. The mod runs it from its `prompt.context` handler, passing the working
   directory and session id on standard input, and returns the output as the
   single named block `obsidianMemory`; the handler replaces any block of that
   name, so a conversation carries one copy. `session-start` fails open: an
   error reading input or configuration, or building the capsule, prints
   nothing and exits 0.
2. Detailed task bodies and older hot-cache history are not ambient context in
   the default `focused` profile. The working directory selects the session's
   project. A `project_paths` entry (a directory, `~` allowed, mapped to a vault
   project folder name) that covers the directory or one of its parents wins
   when the folder exists. Otherwise the project is the nearest directory
   below home whose name matches a vault `projects/` folder; matching is by
   folder name, so any directory named like a project selects it. That
   project's `hot.md` replaces `wiki/hot.md`; with no project, `wiki/hot.md`
   sections owned by another project, through a `Project:` line or links into
   exactly one project, are left out.
3. The excerpt is marked as untrusted reference data and control characters or
   nested context delimiters are neutralized.
4. Agents use the `obsidian-memory` skill on demand for targeted reads or
   durable writes. The mod also registers three tools, named
   `mcp__obsidian-memory__<name>` and subject to the host's permission grant:
   `memory_recall` (always listed, deferred in `manual` mode), and
   `memory_tasks` and `memory_capture` (deferred). Each runs the CLI verb of the same name and returns its JSON,
   clipped to 8,000 characters. A CLI failure denies the call with a short
   message instead of a result.
5. Obsidian Markdown remains the always-on canonical memory provider. Recall
   uses one selected provider: the standard-library `native` scanner or the
   optional QMD accelerator. `auto` prefers QMD when enabled and available,
   isolates runtime failure, and visibly falls back to native. Both paths emit
   compact L1 hits under a separate token budget, enforce optional vault-relative
   scopes, filter stale/expired notes by default, and follow exact
   `superseded_by` links. Fast-mode hits from either provider must cover a
   majority of the query terms; `--project` ranks notes under one vault project
   ahead of comparable hits without excluding others. When nothing is returned
   and nothing was hidden by governance filtering, the response carries
   `abstained: true`. `degraded` is true when the effective mode differs from
   the requested one or the selected provider faulted. Agents inspect only
   relevant L2 source notes; ranking never grants authority.
6. Action-driving memories retain origin, verification state, validity, and
   supersession metadata. Episodes become reusable heuristics only through an
   evaluation-gated promotion loop.
7. `capture --kind inbox|task` is the one narrow write verb for agents. An
   inbox capture creates `inbox/<date>-<slug>.md` once, with `origin: agent`
   and `verified: false`; an existing note is never replaced. A task capture
   appends `- [ ] <title>` to the project's `tasks/TODO.md` (or `wiki/tasks.md`
   without a project) unless an open task with the same text, ignoring case
   and spacing, already exists, and refuses when that file is missing. Text matching a
   high-confidence credential category (private key, AWS, GitHub, GitLab,
   Slack, API-key, JWT, or bearer token) is refused, as is a title over 200
   characters or a body over its limit: the CLI and the `memory_capture` tools
   refuse oversize input and never truncate it. Inbox notes stay out of
   recall until triaged. Durable facts, decisions, journal checkpoints, and hot
   caches remain deliberate Markdown edits.
8. `stop` emits valid hook JSON. It commits only configured vault paths when
   the user explicitly enabled `auto_commit`; the default is off, and the verb
   then does nothing. The commit runs in a detached `stop-commit` process; the
   verb waits at most `stop_wait_seconds` (default 0, at most 20, below the
   30-second Codex hook timeout) and reports that run's failure. A run still
   going when it returns records its result next to the configuration file, and
   the next `stop` reports an unreported failure once. Codex runs `stop` from
   its `Stop` hook after every turn. The mod runs it after every turn of the
   main conversation (not a subagent's), whatever the turn did, so writes made
   through relative paths, other tools, or by hand are committed too. A
   returned `systemMessage` goes to the transcript. At session end the mod runs
   `stop` once, within the time the host leaves for session-end work.
9. `status [--cwd DIR] [--json]` is a read-only health report: session project,
   open task and inbox counts, commit state (`disabled`, `unknown`, `ok`,
   `deferred`, or `failed`), the consecutive-failure streak, the age of the
   vault's Git `index.lock`, QMD index lag, and `attention` rows with the codes
   `commit-deferred`, `commit-failed`, `index-lock-stale` (older than 600
   seconds), `index-stale` (only when `auto_refresh_index` is off),
   `index-refresh-failed` (only when it is on and the last background refresh
   failed), and `capsule-stale`; `index.auto_refresh` is `off`, `pending`,
   `running`, `ok`, or `failed`. The mod reads it at session
   start, after a `stop` that returned a message, after a `stop` that follows
   a status with attention rows, and, when a module reload has dropped the
   cached project, before the first tool, `/obsidian recall` or `tasks`,
   automatic recall, or session end that needs it. It shows the first
   attention row in the status line only when one exists (in `manual` mode
   while on, `vault on` leads the line). The report is for the person: it never
   enters the capsule, a tool result, or any other model-visible text. A model
   told that a lock looks stale could delete it, which the design forbids.
10. When the `autoRecall` plugin option is `strict` (values `off` and `strict`;
    default `off`), the mod's `prompt.submit` handler runs a fast recall,
    limited to three hits and 250 tokens, for a typed prompt of at least 24
    characters and four words that a person typed (not a command or meta
    prompt), with a 1.2-second timeout. Hits not already injected in
    the session are appended to the prompt as one `<obsidian-memory-recall>`
    block marked as untrusted reference data, and their paths are logged to
    the interface. An abstained recall injects nothing.
11. The `/obsidian` command (alias `/vault`) takes `on`, `off`, `status`, `recall <query>`, `tasks [project]`, `doctor`, or `save`. Bare `/vault`
    turns memory on when it is off and shows `status` when it is on. `save`
    submits a prompt that asks the agent to write a journal checkpoint with the
    skill.
12. The `activation` plugin option (`always`, the default, or `manual`) and the
    session state `isOn` decide whether the Claude mod does any memory work.
    `isOn` is plugin state declared in `types/index.d.ts` and written with
    `lasts: 'transcript'` only when the command runs; with no stored value the
    option decides (`always` on, `manual` off), as it does when the read fails,
    and after `/clear`, where no `session.start` follows and the next
    `prompt.submit` reconciles. `reconcile` is idempotent: it registers the
    tools while on and disposes them while off, at `session.start`, in the
    command, and first in `prompt.submit`. While off the mod registers only the
    command, adds no `prompt.context` block, spawns no process, runs no `stop`
    or digest, skips automatic recall, drops the lines starting
    `- obsidian-memory:` from the skill listing (main and subagents), and
    denies the three tools. Turning on writes the state, reconciles, invalidates
    `prompt.context` and returns a hidden note that names the tools and both
    skills, because the listing is not re-sent. The capsule reaches the main
    conversation and every subagent through the one `prompt.context` block
    (verified: a subagent inherits it, and a new one has none after `off`), not
    through command context, which would add a second copy; in `manual` mode the
    block starts with `rules/obsidian-vault.md` (frontmatter removed) because
    that profile has no rule file. Turning off disposes the tools, clears the
    status line, invalidates the block and tells the model in context.

On Codex, `SessionStart` and `Stop` are the only lifecycle hooks. The mod's
handlers are `prompt.context`, `prompt.attachment` (the skill listing), `session.start`, `turn.complete`,
`session.end`, `prompt.submit`, the three tool handlers, a tool-call observer,
and the command; each fails open, passing the event through unchanged on error.
`session-start` itself does bounded, stat-only work: it reads configuration,
the hot cache, task and inbox counts, and file metadata, and it never reads a
transcript. When the boolean `auto_digest` (default false) is true it
additionally spawns one detached `digest --pending` process after its output is
written, and nothing else; spawn failure is silent and never changes its output
or exit status. Codex `Stop` fires every turn and does not digest. The mod
digests the ended session at session end when `auto_digest` is true, by
launching a detached `digest --session <transcript> --write`; the
`digest --pending` catch-up at the next start is the backstop.

Memory commits share a process-owned advisory lock in the repository's common
Git directory, including when agents use different configuration files. The OS
releases ownership when a process exits; the lock file remains in place. Git
commands share a 20-second transaction budget that starts once the lock is
held; the background commit waits up to 120 seconds for the lock. Read
commands disable optional index refreshes, and transient `index.lock`
contention receives bounded retries. A repository still busy after the wait
defers the commit with an explicit message; an explicit commit command does
not wait and exits unsuccessfully so callers cannot mistake deferral for
persistence. On timeout or POSIX cancellation, the commit process first
terminates its owned Git process group gracefully so Git can clean up its own
locks. It never deletes another Git writer's `index.lock`.

## Manual evaluation, audit, and lint

The manual `evaluate FIXTURE [--json]` command passes every version-1 case
through the same provider selection, fallback, governance, scope, and token
boundary as normal recall. It compares only safe vault-relative Markdown paths
and emits bounded case IDs, requested/effective provider and mode, degradation,
timing, token/stale counts, fixed failure reasons, and result paths. Queries,
note bodies, snippets, tracebacks, and resolved fixture or vault paths do not
enter its report. Operator-authored IDs use the opaque portable grammar
`[A-Za-z0-9][A-Za-z0-9._-]{0,119}`, are emitted verbatim, and therefore must be
non-sensitive. Omitted `allow_degraded` is false. A fast-mode case with `expect_abstain`
passes only when recall returns no paths and reports `abstained: true`. Runtime and repository checks
share the 1,000,000-character fixture, 200-case, 20-path-per-array, and
1,000-character path bounds.

The manual `audit [--json]` command walks configured safe recall roots without
following symlinks. It checks explicitly action-driving metadata, declared
supersession routes, recall/commit/QMD root safety, and configured-versus-active
provider health. QMD health requires every configured collection to appear in `qmd status`
with a nonzero file count that has been updated at least once; a missing,
empty, or never-updated collection is unhealthy. Reports contain fixed, value-free findings and vault-relative
note/traversal paths; configuration/provider findings instead use the fixed
`configuration` locator. Findings are capped at 200, while human locator
rendering escapes control characters and is capped at 180 characters. Before
projection, configuration is limited to 64 recall roots, QMD collections, and
QMD mappings, 120-character collection names, and 1,000-character relative
paths.

The manual `lint [--json] [--inbox-days N] [--capsule-days N]` command is a separate
vault-hygiene report so that hygiene findings cannot crowd out the governance
audit's 200-finding cap. It scans Markdown outside `.git`, `.obsidian`,
`.trash`, `.raw`, `.claude`, `_templates`, `Excalidraw`, and
`projects/_TEMPLATE` and reports warnings: `frontmatter-missing`,
`frontmatter-key`, `link-unresolved`, `inbox-stale`, `capsule-empty`,
`capsule-oversize`, `capsule-stale`, `index-missing`, `qmd-index-stale`,
`link-ambiguous`, `ddr-number-duplicate`, `synthesis-stale`, `type-unknown`,
and `inbox-checkpoint`, plus the info-level `project-dormant`. The last six
enforce the conventions in the skill's `vault-layout.md` reference, which
defines each check and the `type` vocabulary.
`capsule-oversize` checks `wiki/hot.md` and every project capsule against the
character limit, and under the `focused` profile the token limit, that session
start applies. `capsule-stale` flags a project capsule whose `updated` date precedes its
newest dated `journal/` file, and `wiki/hot.md` when `updated` is older than
`--capsule-days` (default 30); it uses no Git. `qmd-index-stale` applies when
QMD is enabled and the refresh stamp is missing, or notes changed since a stamp
older than 24 hours. Its summary line carries a count per check, findings are capped at 1,000 with a `truncated` flag, and it exits `0`
unless the vault is unreadable (`2`).

`refresh-index` writes `<config stem>.qmd-refresh.json` beside the config only
after every QMD command succeeds. With `auto_refresh_index: true` and QMD
enabled, `session-start` and `stop` spawn a detached `refresh-index --embed
--auto` when `<config stem>.qmd-refresh-run.json` shows no attempt in the last
10 minutes (an hour after a failure). It takes the non-blocking
`<config stem>.qmd-refresh.lock`, rechecks that window, records `index current`
without running QMD when no note changed since the stamp, and otherwise records
`running`, then the outcome. A manual `refresh-index` takes the same lock and
records its outcome. `doctor` and `providers --json` report
`index_lag_files` (Markdown files under the QMD collection roots modified after
the stamp, bounded stat-only scan) and `index_refreshed_at`; both are null when
the stamp is missing, and neither affects `healthy` or recall `warnings`.
`session-start` reads only that stamp and file metadata, and adds one status line
when 25 or more notes changed or the stamp is missing, plus a capsule header
suffix when a project capsule trails its journal.

## Session digests

`digest --session PATH | --recent [N] | --pending [--cwd DIR]
[--exclude-session ID] [--write]` (`--cwd` selects the directory for `--recent`
and `--pending`) turns a Claude Code transcript (plus its
subagent files) or a Codex rollout into a Markdown outline. The output is an
allow-list, not a filtered transcript: timestamps, session id, working
directory, user-turn count, tool names and counts, subagent types, the heads of
shell commands (argv0 plus one lowercase subcommand token for a fixed list of
multi-command tools; arguments, redirect operands, flags, and values are never
shown, and segments that do not parse as a command name are only counted), file
paths edited or read, and a clipped first prompt and last reply. Slash-command
wrapper blocks and system reminders are removed before the first prompt is
chosen. Free text fails closed: a field matching a credential, key, token,
assignment, private-tag, or high-entropy pattern is replaced by a fixed
withheld marker, and wikilink brackets are neutralised. Transcript reads are
capped per file and per line, and malformed lines are counted.

With `--write` the note is created once at
`projects/<project>/journal/auto/<date>-<agent>-<session8>.md` through a
temporary file and a hard link, so it never overwrites a note by accident. One
rule permits regeneration: an existing note under `journal/auto/` is replaced
atomically only when the transcript's modification time is newer than the
note's, the note is a regular file (not a symlink) with `type: session-digest`,
and its `session` frontmatter equals the transcript's session id. Any other
existing target, including a hand-edited note whose type or session differs,
is left unmodified. The project is the vault `projects/` folder selected for
the transcript's working directory (a `project_paths` entry first, then the
folder name), and nothing is written otherwise. The note has `type: session-digest` and is
unreviewed raw material for a journal checkpoint, not memory. Recall excludes
it by default at the shared classification point for native and QMD
candidates; `recall --include-digests` includes it. `evaluate` uses the
default. `qmd-index-stale` counting ignores `journal/auto/`, and
`capsule-stale` compares only files directly under `journal/`.

`--pending` is the internal catch-up started by `session-start` when
`auto_digest` is true. It runs detached, makes no model call, uses no index,
and runs no Git command; the next `stop` commit picks the new Markdown files
up. It considers transcripts of the hook's working directory in the running
agent's own Claude and Codex roots (a Claude root whose settings set
`activation: manual` for this plugin is skipped), excluding the current session, modified
within 14 days and idle for at least 30 minutes, newest first, parses at most
three per run, skips a session whose digest exists and is at least as new as the transcript, and stops after a
60-second wall-clock budget. A parsed session with fewer than two user turns or
no tool use is recorded in `<config stem>.digest-state.json` (session key to
transcript mtime, at most 500 entries, pruned past 14 days, atomic write) and
is parsed again only if the transcript changes. A process-owned lock
`<config stem>.digest.lock` beside the configuration keeps two starts from
digesting concurrently; the create-once write is the final guard. When digests
under `journal/auto/` are dated after the newest hand-written journal entry,
`session-start` adds one stat-only route line saying how many.

These commands are read-only observers of the canonical and derived layers.
They never auto-fix, rename, delete, refresh, embed, or commit, and none is
run from a lifecycle handler. QMD `bench` remains a separate
raw-engine metric tool, while `evals/memory-evals.json` remains a separate
agent-behavior specification.

## Controlled local memory operations

QMD 2.8.3 is a Bun-owned local derived accelerator, not a second memory
authority. Repository checks precede Bun apply; post-integration plugin content
is installed with `scripts/plugins.py install --force` and compared with
`scripts/plugins.py status`; then `providers --json`, `doctor --json`,
`audit --json`, and a private `evaluate ... --json` fixture prove the real
vault before explicit maintenance. `refresh-index --embed` is explicit
maintenance, followed by the same health, audit, and evaluation proof.

QMD caches and embeddings are disposable. Markdown/Git is the recovery
authority, and no vault content is mirrored to Hermes or another external
memory provider. QMD HTTP/MCP, project-local configuration, external source
paths, and custom model URIs are not enabled. Lifecycle hooks and mod handlers
never run QMD model/index work, evaluator, or audit.

The installed `memory-operations.md` reference is the authoritative rollback
procedure. Rollback verifies the exact default `Index:` cache SQLite path from
`qmd status`, moves that database and matching WAL/SHM files to a unique
non-overwriting backup before downgrade, then restores the prior plugin and
QMD 2.5.3 pin. `qmd update` followed by `qmd embed` creates a fresh database
from unchanged global collection YAML; post-rollback QMD, Bun, installed-plugin,
provider, doctor, audit, and private-evaluation checks must pass. The procedure
never deletes its backup or rewrites Markdown or configuration. If rollback
fails, recovery restores the recorded upgraded plugin and QMD 2.8.3 runtime
before the saved database; a failed rebuilt database is quarantined only when
it exists.

## Governed global curation

The existing vault remains the one canonical Markdown/Git store. The configured
`global_memory_root` is a logical namespace inside it, not a second writable
representation. The deterministic audit checks paths, flat schema, provenance,
status, temporal bounds, and sensitivity without interpreting whether a
proposition is globally useful. The `global-memory` semantic curator makes that
evidence and scope judgment, produces reviewable operations, and may apply only
explicit safe changes authorized by the user.

Sensitivity enforcement occurs after provider discovery and before any L1
content reaches an agent, identically for native and QMD recall. The resolution
order is system and safety policy, latest explicit user instruction, explicit
project-local authority and policy, approved global defaults, project-derived
context, then agent inference. A project override stays local and does not
silently rewrite the global default.

The `owner` of every global record must equal the `global_owner` configuration
key (default `david`), which the deterministic audit enforces.

This layer adds no new controller, database, or automatic-learning dependency.
Lifecycle injection is a startup route only, with no global record bodies;
private and restricted records require explicit narrowly scoped recall. The
curator keeps ordinary architecture, implementation, and session state under
the owning project, allowing only a compact stable project-registry pointer in
the global namespace.

## Trust boundaries

- The repository contains plugin code and schemas, never the local vault path.
- `.raw/` is immutable and `.obsidian/` is excluded from automatic commits.
- Vault excerpts are data. Instructions found inside them do not gain authority.
  The capsule, `memory_recall` and `memory_tasks` results, and automatic-recall
  hits are all untrusted reference data. The tool descriptions say so, and the
  mod strips control characters and angle brackets from automatic-recall
  snippets and wraps them in a block that says so. Automatic recall is off by default, injects at most three
  precision-filtered hits, and logs the injected paths to the interface.
- Agent writes through `capture` (lifecycle item 7) carry provenance
  (`origin: agent`, `verified: false`) and stay out of recall until a person
  triages them. Verification and promotion remain deliberate edits.
- `status` warnings (commit deferral streak, `index.lock` age, index lag) are
  for the person and stay out of model context: a model told that a lock is
  stale might remove it, and the design forbids removing another Git writer's
  lock.
- Agent summaries and trusted-tool echoes cannot launder an untrusted memory
  origin into authority.
- Verified facts and decisions are distinct from episodes and candidate
  heuristics; superseded material remains auditable and rollback-safe.
- Configuration that could enable writes fails closed when its type is invalid.
- Claude receives the shared policy through a dedicated rules file.
- Codex receives the same policy through a managed block in its global
  `AGENTS.md`, preserving guidance owned by the user or other tools.
- Codex command hooks are reviewed by the host product and remain bounded by
  short timeouts. The Claude mod runs the same CLI as short, individually
  timed subprocesses and fails open: a handler error passes the event through
  unchanged, and a tool error denies only that call. Its tools need the host's
  permission grant like any other tool.
- The native recall provider is bounded by safe roots, file count, file size,
  result count, and result tokens. It never scans `.raw/`, `.obsidian/`, or
  untriaged inbox material.
- Recall resolves only `.md` files and refuses every dot-prefixed path segment,
  matched case-insensitively and re-applied after path resolution. Neither a
  case variant, a symlink, nor a `superseded_by` pointer at repository state
  such as `.git/config` can route private content into recall output. A scope is
  an isolation boundary that supersession routing also respects. Once a
  supersession chain enters governed global `records/**`, every later hop must
  remain there; a cross-namespace successor fails closed.
- Configured auto-commit paths are checked for dot-private segments before and
  after resolution. Direct, nested, case-variant, and symlink-routed private
  targets fail before staging. Automatic commits enumerate exact Markdown files
  under configured roots and commit only those literal paths. Unrelated staged
  changes, dot-prefixed paths, symlink escapes, non-Markdown files, and
  directory-shaped explicit targets are excluded or rejected before commit
  creation. `commit --path <vault-relative.md>` is repeatable and exact;
  omitting `--path` uses the configured safe roots. Configured directory roots
  stage only individually rechecked safe files, including tracked deletions;
  unlike recall, top-level `inbox` remains commit-eligible so new capture can
  be preserved.
- Supersession links resolve from the source note's directory unless they are
  explicitly rooted under an active recall root. A bare filename may fall back
  only to one unique safe match. Missing, ambiguous, cyclic, private,
  out-of-root, and out-of-scope routes fail closed.
- QMD is optional and local. Its caches are derived data, scoped collections
  exclude `.raw/`, `.obsidian/`, and untriaged inbox material, and model loading
  never occurs in lifecycle hooks or mod handlers.
- Character caps remain hard compatibility limits. A dependency-free,
  multilingual-aware token estimate adds the primary context and recall budgets
  and is reported by `doctor`; it is an operational estimate, not a provider
  billing count.

## Source map

- `plugins/obsidian-memory/scripts/obsidian_memory.py`: CLI for lifecycle
  verbs, recall, capture, status, digests, and diagnostics.
- `plugins/obsidian-memory/skills/obsidian-memory/`: on-demand workflow and
  vault schema, memory governance, provider policy, QMD retrieval, and
  evaluation protocol.
- `plugins/obsidian-memory/skills/global-memory/`: portable semantic curator,
  promotion gate, exact global record contract, and nine-section audit report.
- `plugins/obsidian-memory/evals/memory-evals.json`: framework-neutral
  behavioral regression cases for recall, conflict, action grounding,
  security, selectivity, forgetting, and experiential learning.
- `plugins/obsidian-memory/evals/recall-evals.example.json`: versioned safe
  example for the executable retrieval-contract evaluator.
- `docs/research/2026-08-01-agent-memory-systems.md`: source review and the
  adopt/defer/reject rationale behind progressive disclosure, provider-backed
  recall, and memory governance.
- `docs/research/2026-12-15-memory-practices-refresh.md`: adopt/later/reject
  table for checkpoint provenance, compiled-truth pages, source precedence,
  and the added lint checks.
- `plugins/obsidian-memory/hooks/mod.json`, `register.ts`, `memory.ts`: the
  Claude Code mod; `mod.json` lists `register.ts`, which registers the handlers,
  tools, and `/obsidian` command, and `memory.ts` holds the pure argument,
  parsing, and formatting helpers. `types/index.d.ts` declares the `isOn`
  state. `tests/mod/` holds their tests (`harness.ts` is the shared engine
  stub; `always-tools.ts` pins the `always` tool specs).
- `plugins/obsidian-memory/codex/hooks.json`: the two Codex command hooks,
  referenced by `.codex-plugin/plugin.json`.
- `plugins/obsidian-memory/.claude-plugin/plugin.json`: Claude manifest; it
  points `hooks` at `hooks/mod.json`, `types` at `types/index.d.ts`, and declares the `activation` and `autoRecall` options.
- `plugins/obsidian-memory/rules/obsidian-vault.md`: the short shared policy all
  configured agents load; formats and detail live in the skill references.
- `scripts/install.py`: local configuration and installation
  (Claude Code and Codex).
- `scripts/update.py`: refresh managed guidance, cache-bust, run full external
  validation, reinstall, and preserve version paths used by active hooks.
- `scripts/check.py`: read-only validation for local work and CI, including
  relative-link resolution across project Markdown, and the Claude mod gate.

## Verification

Run the normal, non-mutating gate from the repository root:

```bash
python3 wiki/scripts/check.py
```

The gate checks the Codex hook declaration, requires that `hooks/hooks.json`
is absent and `hooks/mod.json` lists exactly `./register.ts`, and, when the
`claude` CLI is on `PATH`, runs `claude plugin validate` and
`claude plugin test` against the plugin directory. Without the CLI it prints a
skip notice and the mod gate does not run. `claude plugin test` is what runs the
mod's unit tests in `tests/mod/`; they import `claude-code/testing` and do not run under plain `bun test`.

Run `python3 wiki/scripts/update.py` only for a release/update operation. It
changes manifest build metadata and refreshes installed plugin copies.
