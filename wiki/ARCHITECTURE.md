# Architecture

The project has one canonical plugin implementation and two product-specific
manifests. Its purpose is deliberately narrow: make a configured Obsidian vault
available as bounded, durable memory without turning the vault into an
unconditional source of instructions.

## Lifecycle

1. `SessionStart` runs `scripts/obsidian_memory.py session-start`.
2. The script reads local configuration from
   `~/.config/obsidian-memory/config.json`.
3. It emits a token-bounded L0 capsule containing the current hot-cache item,
   aggregate task/capture counts, and routes to deeper notes. Detailed task
   bodies and older hot-cache history are not ambient context in the default
   `focused` profile. The hook's working directory selects the session's
   project: the nearest directory below home whose name matches a vault
   `projects/` folder. That project's `hot.md` replaces `wiki/hot.md`;
   otherwise `wiki/hot.md` sections owned by another project, through a
   `Project:` line or links into exactly one project, are left out. Matching
   is by folder name, so any directory named like a project selects it.
4. The excerpt is marked as untrusted reference data and control characters or
   nested context delimiters are neutralized.
5. Agents use the `obsidian-memory` skill on demand for targeted reads or
   durable writes.
6. Obsidian Markdown remains the always-on canonical memory provider. Recall
   uses one selected provider: the standard-library `native` scanner or the
   optional QMD accelerator. `auto` prefers QMD when enabled and available,
   isolates runtime failure, and visibly falls back to native. Both paths emit
   compact L1 hits under a separate token budget, enforce optional vault-relative
   scopes, filter stale/expired notes by default, and follow exact
   `superseded_by` links. Agents inspect only relevant L2 source notes; ranking
   never grants authority.
7. Action-driving memories retain origin, verification state, validity, and
   supersession metadata. Episodes become reusable heuristics only through an
   evaluation-gated promotion loop.
8. `Stop` emits valid hook JSON. It commits only configured vault paths when
   the user explicitly enabled `auto_commit`; the default is off. The commit
   runs in a detached `stop-commit` process; the hook waits at most
   `stop_wait_seconds` (default 0, at most 20, below the 30-second hook
   timeout) and reports that run's failure. A run still going when the hook
   returns records its result next to the configuration file, and the next
   `Stop` reports an unreported failure once.

`SessionStart` and `Stop` are the only lifecycle hooks. `SessionStart` itself
does bounded, stat-only work: it reads configuration, the hot cache, task and
inbox counts, and file metadata, and it never reads a transcript. When the
boolean `auto_digest` (default false) is true it additionally spawns one
detached `digest --pending` process after its output is written, and nothing
else; spawn failure is silent and never changes the hook's output or exit
status. `Stop` fires every turn and does not digest.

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
non-sensitive. Omitted `allow_degraded` is false. Runtime and repository checks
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
`projects/_TEMPLATE` and reports only warnings: `frontmatter-missing`,
`frontmatter-key`, `link-unresolved`, `inbox-stale`, `capsule-empty`,
`capsule-oversize`, `capsule-stale`, `index-missing`, and `qmd-index-stale`.
`capsule-stale` flags a project capsule whose `updated` date precedes its
newest dated `journal/` file, and `wiki/hot.md` when `updated` is older than
`--capsule-days` (default 30); it uses no Git. `qmd-index-stale` applies when
QMD is enabled and the refresh stamp is missing, or notes changed since a stamp
older than 24 hours. Its summary line carries a count per check, findings are capped at 1,000 with a `truncated` flag, and it exits `0`
unless the vault is unreadable (`2`).

`refresh-index` writes `<config stem>.qmd-refresh.json` beside the config only
after every QMD command succeeds. `doctor` and `providers --json` report
`index_lag_files` (Markdown files under the QMD collection roots modified after
the stamp, bounded stat-only scan) and `index_refreshed_at`; both are null when
the stamp is missing, and neither affects `healthy` or recall `warnings`.
`SessionStart` reads only that stamp and file metadata, and adds one status line
when 25 or more notes changed or the stamp is missing, plus a capsule header
suffix when a project capsule trails its journal.

## Session digests

`digest --session PATH | --recent [N] | --pending [--cwd DIR]
[--exclude-session ID] [--write]` turns a Claude Code transcript (plus its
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
temporary file and a hard link, so an existing note is never modified. The
project is the vault `projects/` folder matching the transcript directory, and
nothing is written otherwise. The note has `type: session-digest` and is
unreviewed raw material for a journal checkpoint, not memory. Recall excludes
it by default at the shared classification point for native and QMD
candidates; `recall --include-digests` includes it. `evaluate` uses the
default. `qmd-index-stale` counting ignores `journal/auto/`, and
`capsule-stale` compares only files directly under `journal/`.

`--pending` is the internal catch-up started by `SessionStart` when
`auto_digest` is true. It runs detached, makes no model call, uses no index,
and runs no Git command; the existing Stop commit picks the new Markdown files
up. It considers transcripts of the hook's working directory in the running
agent's own Claude and Codex roots, excluding the current session, modified
within 14 days and idle for at least 30 minutes, newest first, parses at most
three per run, skips a session whose digest already exists, and stops after a
60-second wall-clock budget. A parsed session with fewer than two user turns or
no tool use is recorded in `<config stem>.digest-state.json` (session key to
transcript mtime, at most 500 entries, pruned past 14 days, atomic write) and
is parsed again only if the transcript changes. A process-owned lock
`<config stem>.digest.lock` beside the configuration keeps two starts from
digesting concurrently; the create-once write is the final guard. When digests
under `journal/auto/` are dated after the newest hand-written journal entry,
`SessionStart` adds one stat-only route line saying how many.

These commands are read-only observers of the canonical and derived layers.
They never auto-fix, rename, delete, refresh, embed, or commit, and none is
declared in the `SessionStart` or `Stop` hook. QMD `bench` remains a separate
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
paths, and custom model URIs are not enabled. Lifecycle hooks never run QMD
model/index work, evaluator, or audit.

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
- Agent summaries and trusted-tool echoes cannot launder an untrusted memory
  origin into authority.
- Verified facts and decisions are distinct from episodes and candidate
  heuristics; superseded material remains auditable and rollback-safe.
- Configuration that could enable writes fails closed when its type is invalid.
- Claude receives the shared policy through a dedicated rules file.
- Codex receives the same policy through a managed block in its global
  `AGENTS.md`, preserving guidance owned by the user or other tools.
- Command hooks are reviewed by the host product and remain bounded by short
  timeouts.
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
  never occurs in lifecycle hooks.
- Character caps remain hard compatibility limits. A dependency-free,
  multilingual-aware token estimate adds the primary context and recall budgets
  and is reported by `doctor`; it is an operational estimate, not a provider
  billing count.

## Source map

- `plugins/obsidian-memory/scripts/obsidian_memory.py`: hook and diagnostics
  implementation.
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
- `plugins/obsidian-memory/hooks/hooks.json`: shared lifecycle declaration.
- `scripts/install.py`: local configuration and dual-product installation.
- `scripts/update.py`: refresh managed guidance, cache-bust, run full external
  validation, reinstall, and preserve version paths used by active hooks.
- `scripts/check.py`: read-only standard-library validation for local work and
  CI, including relative-link resolution across project Markdown.

## Verification

Run the normal, non-mutating gate from the repository root:

```bash
python3 wiki/scripts/check.py
```

Run `python3 wiki/scripts/update.py` only for a release/update operation. It
changes manifest build metadata and refreshes installed plugin copies.
