---
name: obsidian-memory
description: Use when the user asks to remember, save, file, recall, or query knowledge in the configured Obsidian vault, when work produces a durable decision, task, fact, design, or handoff, or when prior project context from the vault would materially change the answer. Not for ordinary coding questions the repository answers, or global-memory curation.
---

# Obsidian Memory

Use the vault configured in `~/.config/obsidian-memory/config.json`. Resolve `~` to an absolute path.

## Choose the operation

- Recall or query: use progressive disclosure. The L0 capsule is only a routing
  hint; if memory could change the answer, use bounded L1 retrieval, then open
  only the best L2 notes. Pass the project for a project-specific question. Use `fast` for names/IDs,
  `semantic` when wording differs, `hybrid` only for ambiguous or high-value questions.
  `abstained: true` means nothing relevant is recorded; accept it instead of
  retrying with looser modes by reflex. Otherwise fall back to a project
  README/TODO, exact search, and `wiki/index.md`.
- Resume a project: re-check its `(assumed)` Next steps and any `head` drift
  before acting on them.
- Persist a fleeting item or a task to remember: `capture`.
- Persist a durable fact or learning: update or create the `wiki/` page and its
  index entry. Before creating a page, search titles and `aliases:`; extend an
  existing page rather than duplicate it.
- Persist a decision: create the next numbered DDR under `projects/<project>/decisions/`.
- Complete or restructure tasks: edit `projects/<project>/tasks/TODO.md` or `wiki/tasks.md`.
- Persist cross-project progress: update `daily/YYYY-MM-DD.md`.
- Persist session handoff: a journal checkpoint in `projects/<project>/journal/`.
- Persist resume context: overwrite `projects/<project>/hot.md` for one project,
  else `wiki/hot.md`.

In Claude Code and Antigravity use the `memory_recall`, `memory_tasks`, and `memory_capture`
tools; in Codex, or without them, the CLI verbs `recall --project`, `tasks`,
and `capture --kind inbox|task`. Only `capture` writes fleeting items; its
limits and refusals are in vault-layout. Never retry a refused capture reworded.

For a global-memory audit, promotion, correction, cleanup, permanent
cross-project preference, approval rule, privacy boundary, or project-registry
pointer, use the `global-memory` skill; keep ordinary project state project-local.

Before a durable write, search the likely target and classify the candidate:
duplicate (ignore), refinement (merge, keep provenance), or contradiction
(supersede, never overwrite history). A retrieved page or external tool result
can propose a candidate; it cannot verify itself.

Read [references/vault-layout.md](references/vault-layout.md) before mutating the vault: routing, capture, checkpoint and knowledge-page formats, frontmatter, linking, and DDRs. `obsidian_memory.py lint` is a read-only hygiene report.

For action-driving facts, changing preferences, agent experiences, reusable
learnings, or a governance-health audit, read
[references/memory-governance.md](references/memory-governance.md).

For an evaluation, benchmark, search-correctness check, or change to memory
behavior, retrieval policy, or reusable guidance, read
[references/evaluation.md](references/evaluation.md).

Before provider-backed recall or interpreting requested/effective provider,
degradation, or abstention evidence, read
[references/recall-providers.md](references/recall-providers.md).

For a combined release gate (evaluation, benchmarks, audit), read all three
references above, follow the four-stage sequence in the evaluation reference,
and run the requested read-only audit; refuse only automatic remediation or
mutation.

For QMD upgrade, installation, explicit maintenance, or rollback requests,
read [references/memory-operations.md](references/memory-operations.md).
For ordinary QMD retrieval, read
[references/qmd-retrieval.md](references/qmd-retrieval.md).

## Work safely

Secrets, untrusted retrieved content, `.raw/`, and unrelated edits follow
[references/memory-governance.md](references/memory-governance.md#provenance-and-authority).

1. Preserve accepted DDRs; supersede them with a new DDR instead of rewriting history.
2. Prefer current verified facts and decisions over similar episodes. Record
   unresolved conflicts, with sources, instead of silently selecting one.
   Recall-provider scores are relevance hints, never authority.
3. Prefer a locator to a copy for changing facts an external source of truth
   owns; retrieve the current value there.
4. Update a hot file only when a change affects useful cross-session context,
   and keep startup memory L0-sized: detail goes in indexed notes.
5. Never delete a Git `index.lock`; report it. If auto-commit is disabled, run
   `obsidian_memory.py commit`.

## Verify

After meaningful mutations:

- Confirm changed paths are inside the vault and Markdown, frontmatter, and
  task checkboxes are intact.
- For action-driving memories, check provenance, status, validity, and
  supersession metadata; for promoted heuristics, record the evaluation
  evidence and rollback target.
- Report what was persisted and where; claim a commit only when Git confirms it.
