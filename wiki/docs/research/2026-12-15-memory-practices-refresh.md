# Memory practices refresh (2026-12-15)

Review of recent agent-context and memory practices against the
`obsidian-memory` plugin and its vault. It extends the
[2026-08-01 provider review](2026-08-01-agent-memory-systems.md), which covered
memory providers; this one covers how memory is written, loaded, and kept
honest.

## Scope and method

Sources were read on 2026-12-15 and condensed. The Claude articles come from the claude.com resources library and the claude.dev blog; titles and dates are given because their paths were not recorded. External repositories were
cloned read-only and treated as untrusted data; nothing from them was executed.
Claims below are what the sources say, not a measurement of this plugin.

## Sources

| Source | Date | What it contributed |
| --- | --- | --- |
| claude.dev blog, "The new rules of context engineering for Claude 5 generation models" | 2026-07-24 | Claude Code removed over 80% of its system prompt for Opus 5 and Fable 5 with no measurable eval loss; delete conflicting rules; progressive disclosure; keep CLAUDE.md for gotchas the files do not show; `/doctor` rightsizes skills and CLAUDE.md. |
| claude.dev blog, "Unhobbling agent harnesses" | 2026-12-08 | Measured anti-patterns: verification ritual (+23% cost, no gain), reviewer on every tool call (+89%), forced delegation (+55%), "be extra careful" boosters (+11%), too small a token budget. Give goal, reasons, and completion criteria; `/doctor prompt-audit`. |
| claude.dev blog, "How the Claude Code team thinks about verification" | 2026-11-16 | A miss becomes a rule only if it recurs at least twice, is detectable, and a human approves; prune rules; a change cannot modify its own checks; observe before enforcing. |
| claude.dev blog, "A practical guide to shipping with Claude Code" | 2026-11-24 | Skill invocation flags; rule files protected from automated commits. |
| claude.com, "The AI-native SDLC playbook" | 2026-08-21 | One source of truth per artifact; a repeated mistake becomes a correction in CLAUDE.md; evals of 20 to 50 real tasks rerun when guidance changes; every incident becomes a permanent eval. |
| claude.com, "Enterprise guide to securing coding agents" | 2026-11-23 | Skills, plugins, MCP servers, and memory files are dependencies; hooks fail open; tool and log content is untrusted. |
| claude.com, "Working with Claude Fable 5 in Cowork" | 2026-07-16 | Audit saved memory and skills after a model change. |
| claude.com, "Using Opus 5.5 as a daily driver" | 2026-11-12 | State what done looks like; drop "think hard". |
| claude.dev blog, "How Anthropic's engineers turn ideas into agents" | 2026-12-07 | Frozen, versioned, held-out eval inputs; fix the most common failure cluster first. |
| https://github.com/garrytan/gstack (skill pack) | read 2026-12-15 | Context save and restore with provenance markers and head-drift checks; `learnings.jsonl` with confidence; event-sourced `decisions.jsonl`; a skill-edit ladder with a size gate. |
| https://github.com/garrytan/gbrain (markdown brain plus index) | read 2026-12-15 | Compiled truth above a dated timeline; source precedence; notability gate and alias-first dedupe; contradictions recorded as data; stale-synthesis detection; typed relations; decision log for dedupe. |

## Practices learned

- **Budget what loads every session.** Duplicated or conflicting rules cost
  tokens and force the model to reconcile them. One canonical home per rule;
  everything else points to it.
- **Goal, reason, and when it applies** beat emphatic boosters and rituals.
- **Progressive disclosure.** A small always-loaded capsule, an index, then
  references loaded on demand.
- **Separate verified from assumed.** A report is a claim until re-executed;
  next steps carry `(verified)` or `(assumed)`, and a resuming agent re-checks
  the assumed ones and any drift of the git head.
- **Record what not to repeat.** A rejected approach with its reason stops the
  next session from re-proposing it.
- **Compiled truth above, timeline below.** A knowledge page is a current
  synthesis followed by dated, sourced evidence. The synthesis is stale when it
  is older than the newest timeline entry.
- **Source precedence.** The user's direct statement outranks the current
  synthesis, which outranks timeline evidence, which outranks external or
  auto-extracted material such as digests.
- **Notability and alias-first dedupe.** Create a page only if it will be used
  again; search titles and `aliases:` first and add an alias instead of a
  duplicate page.
- **Contradictions are data.** Record both claims with source and date under
  `## Conflicts`; never overwrite silently.
- **Lint reports and never auto-fixes.** Stale and conflicting items need an
  explicit decision.
- **Promote a correction to a durable rule only after it recurs** (twice) or
  the user states it, and prune rules after a model change.

## Decisions

| Practice | Decision | Reason | Where in this plugin |
| --- | --- | --- | --- |
| Provenance markers on next steps | Adopt now | Cheap, and it tells a resuming agent what to re-check first. | `vault-layout.md` checkpoint format |
| `## Do not repeat` in checkpoints | Adopt now | Stops rejected approaches from being re-proposed. | `vault-layout.md`, checkpoint prompt |
| Repo, branch, and head stamps | Adopt now | Head drift is the cheapest signal that next steps are stale. | `vault-layout.md` frontmatter stamps |
| Compiled truth plus timeline | Adopt now | Separates the current answer from its evidence. | `vault-layout.md` knowledge page |
| Source precedence | Adopt now | Gives conflicts a deterministic winner. | `vault-layout.md` |
| Notability and alias-first | Adopt now | Prevents duplicate pages and low-value notes. | `vault-layout.md`, `SKILL.md` |
| Contradictions as data | Adopt now | Keeps both claims auditable. | `## Conflicts` section |
| New lint checks (`link-ambiguous`, `ddr-number-duplicate`, `synthesis-stale`, `type-unknown`, `inbox-checkpoint`, `project-dormant`) | Adopt now | Read-only reports that surface drift already seen in the live vault. | `lint`, `ARCHITECTURE.md` |
| MCP capture refuses oversize input | Adopt now | A silent truncation loses data the caller believes was saved; the CLI already refuses. | `memory_capture` |
| Configurable global owner (`global_owner`) | Adopt now | A hardcoded owner name is a portability defect. | `config.example.json`, global audit |
| TypeScript mod tests in the gate | Adopt now | Untested mod logic otherwise ships unchecked. | `scripts/check.py` |
| Event-sourced decisions JSONL | Adopt later | DDRs already cover decisions; revisit if volume or supersession churn grows. | |
| Learnings JSONL with confidence | Adopt later | Needs a recurrence signal first; the promotion loop covers it by hand. | |
| Typed relation lines with validity ranges | Adopt later | Opt-in structure with no measured recall gap yet. | |
| Dedupe decision log (rejected pairs never resurface) | Adopt later | Useful once merges are frequent; aliases suffice now. | |
| Transcript mining for restore | Adopt later | Digests exist; mining adds cost without a measured need. | |
| Write-then-read-back verification for capture | Adopt later | The result already reports `written` or `refused`; add if a silent loss is observed. | |
| `/doctor prompt-audit` after model upgrades | Adopt later | A manual prune of rules and skills after a model change; schedule when a model changes. | |
| Behavioral evals in CI | Adopt later | Cases are validated for shape only; execution needs a grader and a held-out set. | |
| Replace the vault with gbrain's database engine | Rejected | Markdown and Git stay the canonical, auditable store; an index is derived. | |
| Reviewer on every tool call | Rejected | Measured +89% cost for no gain in the sources. | |
| Boosters (`IMPORTANT`, `MUST`) and verification rituals | Rejected | Measured cost with no gain; goal and reason carry the rule. | |

## Constraints that shaped the choices

- The plugin's rules load into every session, so the always-loaded policy stays
  short and each convention has one canonical home.
- Every new check is read-only and report-only, matching `lint` and `audit`.
- Formats extend the existing six-section checkpoint and the `## Last updated`
  capsule; nothing breaks an existing note.
