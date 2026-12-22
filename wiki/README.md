# Personal Wiki integration

This project is the canonical source for the Obsidian knowledge and durable
memory integration shared by Codex and Claude Code.

The marketplace itself is workspace-wide: this project owns
`plugins/obsidian-memory/` and nothing else about distribution. See
[`../README.md`](../README.md#one-marketplace-both-agents) and the root
`plugins.json`.

## Layout

- `ARCHITECTURE.md`: lifecycle, trust boundaries, and source map.
- `plugins/obsidian-memory`: cross-agent plugin source: the CLI, the skills, the
  Claude Code mod (`hooks/`), and the Codex hooks (`codex/hooks.json`).
- `scripts/check.py`: read-only local and CI validation.
- `scripts/install.py`: configure and install both agent integrations.
- `scripts/update.py`: validate, refresh, and reinstall updated plugin versions.

## Install

```bash
python3 scripts/install.py --vault "/absolute/path/to/Obsidian Vault"
```

The installer:

1. Creates the local vault configuration.
2. Symlinks the canonical policy into Claude Code's dedicated rules directory,
   maintains a marked policy block in Codex's global `AGENTS.md` (preserving
   unrelated personal guidance).
3. If the upstream `claude-obsidian` marketplace is present, symlinks its
   skill collection into Codex so upstream skill updates are shared live.
4. Removes the superseded legacy global Claude hooks after backing up settings.
5. Hands registration to the workspace installer (`../scripts/plugins.py
   install`), which registers the single `ai-workspace` marketplace and installs
   every catalogued plugin — this one included — in both agents.

Use `--skip-upstream-skill-link` when the upstream Claude plugin should remain
Claude-only. The link never copies or forks those skills: its target remains
the marketplace checkout managed by Claude Code.

Claude Code receives the plugin from the marketplace and runs its lifecycle as
a mod (`hooks/mod.json` lists `hooks/register.ts`); the installer's policy
symlink is the only other Claude-side piece. The plugin deliberately has no
`hooks/hooks.json`, because Claude Code would load it beside the mod. Edits to
the plugin reach the installed copy only after
`python3 scripts/plugins.py install --force` from the workspace root.

Codex requires a one-time review of new or changed command hooks. Open `/hooks`,
inspect the two `obsidian-memory` commands declared in `codex/hooks.json`, and
trust them. Trust is tied to the hook definition, so changed hooks require a new
review.

## Claude Code mod

The mod runs the same CLI verbs as the Codex hooks and adds:

- The session capsule, delivered as one named context block.
- Tools `memory_recall` (always listed in `always` mode), `memory_tasks`, and
  `memory_capture` (deferred), named `mcp__obsidian-memory__<name>`. Like any
  tool they need a permission grant: allow them when Claude Code asks, or add
  the three names to your Claude Code permission rules.
- The `/obsidian` command, also `/vault`: `/vault [on | off | status | recall
  <query> | tasks [project] | doctor | save]`. Bare `/vault` turns vault memory
  on when it is off and shows `status` when it is on; `save` asks the agent to
  write a journal checkpoint.
- Plugin option `activation`: `always` (default) starts every session with vault
  memory on, exactly as before. `manual` starts it off and `/vault` turns it on
  for that session and its subagents. While off, the mod registers no tools,
  adds no capsule, runs no CLI process (no `status`, `stop`, recall or digest),
  hides the two plugin skills from the skill listing, and denies stale tool
  calls; `/vault off` returns to that state. The on/off flag is kept with the
  conversation (it survives resume, `/clear` resets it to the option). In
  `manual` mode `/vault on` also delivers `rules/obsidian-vault.md`, which the
  `manual` profile does not install as a rule, and the status line starts with
  `vault on`.
- A status line that shows the first `status` attention row, for example a
  deferred commit or an `index.lock` older than ten minutes, and nothing
  otherwise. These warnings are not sent to the model.
- A commit after every turn of the main conversation, and once more at session
  end. Both run the `stop` verb, which commits only when `auto_commit` is
  enabled.
- Optional automatic recall. The plugin option `autoRecall` is `off` by
  default. With `strict`, a typed prompt of at least 24 characters and four
  words starts a fast recall and the mod appends at most three precision-filtered hits, marked as
  untrusted reference data, beside the prompt. Injected paths are logged to the
  interface. `autoRecall` is a user option declared in the Claude plugin manifest.
- With `auto_digest` enabled, a digest of the ended session at session end
  (the whole session, even when `/vault` turned memory on late); the
  `digest --pending` catch-up at the next start is the backstop, but the Claude
  catch-up skips a profile whose `activation` is `manual`, so a session that
  crashes while on gets no catch-up digest there.

Inspect memory health from any shell:

```bash
python3 plugins/obsidian-memory/scripts/obsidian_memory.py status [--cwd DIR] [--json]
```

`status` reports the session project, open task and inbox counts, commit state
with its consecutive-failure streak, the age of the vault's `index.lock`, QMD
index lag with the auto-refresh state, and attention codes (`commit-deferred`,
`commit-failed`, `index-lock-stale`, `index-stale` when `auto_refresh_index` is
off, `index-refresh-failed` when it is on, `capsule-stale`). It is read-only and always
exits 0 once the configuration loads. `tasks [--project NAME] [--limit N]
[--json]` lists open tasks, and `capture --kind inbox|task` writes one inbox
note or task line; its limits and refusals are in the
[vault layout reference](plugins/obsidian-memory/skills/obsidian-memory/references/vault-layout.md#capture)
and the design in [the architecture](ARCHITECTURE.md#lifecycle).

To map a working directory to a vault project whose folder name differs from
the directory name, add `project_paths` to the local configuration:

```json
{ "project_paths": { "~/code/example-service": "example" } }
```

The nearest listed directory (the session directory or a parent) wins when the
target project folder exists; otherwise the folder-name match applies.

Auto-commit is disabled by default for new installations. Pass `--auto-commit`
to preserve the current personal behavior. When enabled, changed Markdown notes
under `wiki/`, `projects/`, `daily/`, and `inbox/` are committed; dot-private,
non-Markdown, and unrelated paths remain untouched.

For an explicit, one-off commit of exactly selected Markdown notes, repeat
`--path`; the `stop` verb remains driven only by configured commit paths:

```bash
python3 plugins/obsidian-memory/scripts/obsidian_memory.py commit \
  --path wiki/hot.md \
  --path projects/acme/decision.md
```

Parallel memory writers coordinate through a repository-local advisory lock.
The `stop` verb (the Codex `Stop` hook, or the Claude mod after a vault-writing
turn and at session end) commits in a background process that waits for the
lock; if the repository stays busy or the commit fails, the next `stop` reports
it once, and any later `stop` or explicit `commit` retries. The explicit command does not
wait and returns nonzero when deferred. Notes remain on disk.

If `index.lock` remains after an interrupted Git operation, first check whether
any Git process still owns it. Never remove an active lock or decide it is stale
from age alone. Once the lock is confirmed abandoned, preserve a backup before
removing it, then retry the commit. The hook does not remove Git-owned locks
automatically.

Session digests are off by default. `digest --session PATH|--recent [N]` prints a
deterministic, allow-list outline of a Claude Code or Codex
transcript, and
`--write` stores it under `projects/<project>/journal/auto/`, create-once; an
existing digest is regenerated only when its transcript is newer and the note
is a `session-digest` of the same session. `--cwd DIR` selects the directory
for `--recent`. Setting `"auto_digest": true` in the local configuration makes
`session-start` spawn a detached, model-free catch-up that digests up to three
finished sessions of the current project; the spawn is all it does. The Claude
catch-up skips a config root whose settings set `activation: manual` for this
plugin. Digests are
excluded from recall unless `recall --include-digests` is passed.

Start new Claude Code and Codex threads after installation.

For an existing local configuration, refresh only the project-owned guidance
without rewriting `config.json`:

```bash
python3 scripts/install.py --reuse-config
```

Inspect the guidance links and managed block without changing them:

```bash
python3 scripts/install.py --status
python3 scripts/install.py --status --json
```

At the workspace level, `python3 scripts/plugins.py install --force` refreshes
live plugin bytes and, when memory is configured, both global policy surfaces.
`python3 scripts/plugins.py status` reports plugin-content health separately
from guidance health; an absent local memory configuration is a healthy “not
configured” state. Newly started Claude Code and Codex sessions are required
to load updated guidance.

## Validate

Run the non-mutating gate during development:

```bash
python3 scripts/check.py
```

It checks Python syntax, manifests, marketplace metadata, the Codex hook
declaration and the Claude mod layout, safe configuration defaults, memory-governance invariants, the
behavioral and retrieval-contract evaluation schemas, relative documentation
links, and the unit suite using only the Python standard library. The Claude mod tests in `plugins/obsidian-memory/tests/mod` import
`claude-code/testing`, so they run only through `claude plugin test` (below), not plain `bun test`. CI runs the same command. When the `claude` CLI is installed it also runs
`claude plugin validate` and `claude plugin test` on the plugin; without it the
gate prints a skip notice. The checked recall-eval example is validated, not executed. The
behavioral cases in `plugins/obsidian-memory/evals/memory-evals.json` are also
validated for shape, never executed; running them is a manual review activity
described in
[the evaluation reference](plugins/obsidian-memory/skills/obsidian-memory/references/evaluation.md).

The plugin deliberately keeps Obsidian Markdown as the always-on, auditable
memory provider. Action-driving memories carry provenance and validity, while
raw episodes must pass evaluation before becoming reusable guidance. Recall is
provider-backed: dependency-free `native` lexical search is always available;
optional QMD adds local BM25, vector, and hybrid discovery. `auto` prefers QMD
when enabled and available, isolates query failures, and reports its fallback
to native rather than making memory unavailable. No QMD server or model work
runs in hooks.

## Governed global memory

The vault remains the one canonical Markdown/Git store. Its configured
`global_memory_root` is a logical namespace for a small cross-project layer,
not a second store. Use the installed
[`global-memory` skill](plugins/obsidian-memory/skills/global-memory/SKILL.md)
for a global audit, promotion, correction, or cleanup. The deterministic audit
enforces path, schema, temporal, provenance, and sensitivity invariants; the
semantic curator decides whether sourced knowledge is genuinely durable and
cross-project.

Sensitivity is enforced after provider discovery and before native or QMD hits
reach the agent. The resolution order keeps system and safety policy first,
then the latest explicit user instruction, explicit project-local authority and
policy, approved global defaults, project-derived context, and agent inference.
Project architecture and current session state remain project-local; a global
project-registry entry is only a compact stable pointer.

This feature adds no new controller, database, or automatic-learning dependency.
Session startup receives a startup route only, with no global record bodies.
Private and restricted records stay excluded unless the user requests a narrow,
explicit sensitive recall. Each global record's `owner` must equal the
configuration key `global_owner` (default `david`); set it in the local
configuration when the vault belongs to someone else.

QMD 2.8.3 is a Bun-owned, local derived accelerator. Its caches and embeddings
are disposable: Markdown and Git are the recovery authority. No vault content
is mirrored to Hermes or another external memory provider. QMD HTTP/MCP,
project-local configuration, external source paths, and custom model URIs are
not enabled.

Memory is progressively disclosed:

1. **L0 — session capsule:** the current hot-cache item, aggregate task/capture
   counts, and routes to deeper memory. The default `focused` profile does not
   inject task bodies or historical `Prior:` paragraphs.
2. **L1 — recall hits:** compact snippets, paths, scores, and governance state,
   bounded by `max_recall_tokens`. Superseded hits follow a bounded,
   cycle-checked chain to their first non-hidden successor; stale, expired, and
   not-yet-valid notes stay hidden unless `--include-stale` is explicit.
   Private and restricted records are excluded unless sensitive recall is
   explicitly authorized with a narrow scope.
3. **L2 — source notes:** agents open only relevant Markdown files and verify
   provenance before acting.

Automatic commits enumerate exact Markdown files under configured roots and
commit only those literal paths. Unrelated staged changes, dot-prefixed paths,
symlink escapes, non-Markdown files, and directory-shaped explicit targets are
excluded or rejected before commit creation. `commit --path <vault-relative.md>`
is repeatable and exact; omitting `--path` uses the configured safe roots.

Supersession links resolve from the source note's directory unless they are
explicitly rooted under an active recall root. A bare filename may fall back
only to one unique safe match. Missing, ambiguous, cyclic, private,
out-of-root, and out-of-scope routes fail closed.

The default provider works without setup. Restrict a query to a known project
when possible, or pass `--project NAME` to rank that project's notes first
without excluding others:

```bash
python3 plugins/obsidian-memory/scripts/obsidian_memory.py recall "project registry" --scope wiki/global/records/project-registry
python3 plugins/obsidian-memory/scripts/obsidian_memory.py recall "private rule" --scope wiki/global/records/privacy --include-sensitive
```

The second form is the only sensitive path: `--include-sensitive` must be
combined with a scope below a broad recall root. The roots `wiki`, `projects`,
and `daily`, the configured global-memory root, and its `records` directory are
rejected as too broad. Native and QMD results pass through the same final
filter, so QMD ranking cannot override sensitivity policy. If `auto` falls back
from QMD to native, `filtered_sensitive` describes only the returned native
result set rather than summing discarded provider attempts.

Inspect the canonical store, provider selection, capabilities, and health:

```bash
python3 plugins/obsidian-memory/scripts/obsidian_memory.py providers --json
```

Run retrieval-contract evaluation and governance audit manually from the
`wiki/` project root:

```bash
python3 plugins/obsidian-memory/scripts/obsidian_memory.py \
  evaluate path/to/recall-evals.json --json
python3 plugins/obsidian-memory/scripts/obsidian_memory.py audit --json
```

`evaluate` returns 0 when every case passes, 1 when a valid suite has failed
cases, and 2 when the fixture or configuration is invalid. Its report contains
case IDs, requested and effective provider/mode, degradation, elapsed time,
result-token, stale-filter, and sensitive-filter counts, and vault-relative
result paths. It never emits fixture queries, note bodies or snippets,
tracebacks, or resolved fixture and vault paths. Operator-authored IDs must match
`[A-Za-z0-9][A-Za-z0-9._-]{0,119}` and are emitted verbatim, so use only
non-sensitive opaque labels. Omitted `allow_degraded` and `include_sensitive`
both default to `false`; sensitive evaluator cases require the same narrow
scope as interactive recall.

`audit` returns 0 when no errors are present, 1 when findings include errors,
and 2 when configuration prevents the audit. Its bounded findings use fixed
codes and never note bodies or frontmatter values. Note and traversal findings
use vault-relative paths; configuration/provider findings use the fixed
`configuration` locator. Human output escapes controls and truncates each
displayed locator to 180 characters; JSON preserves the exact safe locator
inside the 200-finding report bound. Configuration admits at most 64 projected
recall roots, QMD collection names, and QMD root mappings, with 120-character
names and 1,000-character relative paths.

Both commands are read-only, manual operations and are absent from the
lifecycle hooks and mod handlers. They never fix or rename notes, delete history,
refresh or embed QMD, or commit changes. The framework-neutral
`evals/memory-evals.json` remains the separate agent-behavior suite and is not
automatically graded by `evaluate`. Use QMD's `qmd bench` for raw engine
precision, recall, MRR, and F1; the wrapper evaluator instead checks governed
paths, provider fallback, scope, and token behavior.

## Controlled local QMD operations

Use this sequence for a versioned QMD or local plugin change. It separates
repository validation, the Bun installation, changed-plugin integration,
read-only proof, explicit maintenance, and recovery. The installed plugin's
[memory operations reference](plugins/obsidian-memory/skills/obsidian-memory/references/memory-operations.md)
is the authoritative exact command sequence, including rollback guards.

1. Validate repository behavior from the workspace root:

   ```bash
   python3 wiki/scripts/check.py
   python3 scripts/plugins.py check
   ```

2. Apply the exact Bun-owned QMD 2.8.3 pin, then prove the installed CLI and
   Bun manifest state:

   ```bash
   python3 bun-global-tools/sync.py apply
   qmd --version
   qmd status
   qmd doctor
   python3 bun-global-tools/sync.py check --deep
   ```

3. Only after the repository change is integrated, install the changed local
   plugin content for both agents and compare every live copy:

   ```bash
   python3 scripts/plugins.py install --force
   python3 scripts/plugins.py status
   ```

4. Before changing a derived index, collect read-only proof from the `wiki/`
   project root. Keep the evaluator fixture private and non-sensitive:

   ```bash
   python3 plugins/obsidian-memory/scripts/obsidian_memory.py providers --json
   python3 plugins/obsidian-memory/scripts/obsidian_memory.py doctor --json
   python3 plugins/obsidian-memory/scripts/obsidian_memory.py audit --json
   python3 plugins/obsidian-memory/scripts/obsidian_memory.py \
     evaluate path/to/private-recall-evals.json --json
   ```

5. Run `refresh-index --embed` only as explicit maintenance, then repeat the
   health, audit, and evaluation proof from step 4:

   ```bash
   python3 plugins/obsidian-memory/scripts/obsidian_memory.py refresh-index --embed
   ```

Lifecycle hooks never run QMD model/index work, evaluator, or audit inline.
The single exception is `auto_refresh_index: true`, where `session-start` and
`stop` start a detached, locked, throttled `refresh-index --embed --auto`; keep
it `false` for the whole upgrade or rollback procedure.

To roll back, first use the authoritative operations reference to verify the
exact default `Index:` SQLite path reported by `qmd status` and move that one
database plus matching WAL/SHM files into a unique non-overwriting backup.
Only then restore the prior plugin commit, re-pin/apply QMD 2.5.3, and
force-install the prior plugin. Build a fresh database from the unchanged
global collection YAML with `qmd update` followed by `qmd embed`; do not use the
incremental `refresh-index --embed` command as the rollback rebuild. Finish
with QMD version/status/doctor, Bun deep state, installed-plugin status, and
provider/doctor/audit/private-evaluation checks. Never delete the backup or
rewrite Markdown or configuration. Failed-rollback recovery first restores the
recorded upgraded plugin and QMD 2.8.3 runtime, quarantines a failed rebuilt
database only when it exists, and only then restores the saved database and
matching sidecars.

Enable QMD in the local configuration after creating safe collections:

```json
{
  "context_profile": "focused",
  "max_context_tokens": 420,
  "recall_provider": "auto",
  "recall_roots": ["wiki", "projects", "daily"],
  "qmd_enabled": true,
  "qmd_collections": ["obsidian-wiki", "obsidian-projects", "obsidian-daily"],
  "qmd_top_k": 5,
  "max_recall_tokens": 900
}
```

Then inspect overall health or refresh QMD's derived index:

```bash
python3 plugins/obsidian-memory/scripts/obsidian_memory.py doctor
python3 plugins/obsidian-memory/scripts/obsidian_memory.py refresh-index --embed
```

`doctor --json` reports the focused and comparable full-context token
estimates plus the reduction percentage. The portable estimate uses a
conservative ASCII/non-ASCII heuristic and has no tokenizer dependency; the
character limit remains a second hard cap. Recall has its own result budget;
native scans are additionally bounded by file count and per-file characters.
Each JSON response names the requested and actual provider/mode, any
degradation, scope, governance filtering, and scan diagnostics.

The `full` compatibility profile is intentionally opt-in; raise
`max_context_tokens` explicitly when selecting it because the focused default
budget otherwise still applies.

See [the 2026-08-01 research review](docs/research/2026-08-01-agent-memory-systems.md)
for the Hermes Agent provider architecture, Hindsight, OpenViking, and other
systems that informed the design. Their concepts were adapted to the existing
local-first Markdown trust model; no external runtime or database became
canonical. The
[2026-12-15 practices refresh](docs/research/2026-12-15-memory-practices-refresh.md)
records which checkpoint, knowledge-page, and lint conventions were adopted,
deferred, or rejected.

## Update

Edit the canonical source, then run:

```bash
python3 scripts/update.py
```

The updater refreshes the managed Codex policy block, validates the plugin and
skill, adds a cache-busting build suffix, and refreshes both installed copies.
It keeps compatibility links for hooks already loaded by running Codex threads.
It is intentionally mutating; use `scripts/check.py` for routine validation.

Local vault configuration remains outside this repository at:

```text
~/.config/obsidian-memory/config.json
```
