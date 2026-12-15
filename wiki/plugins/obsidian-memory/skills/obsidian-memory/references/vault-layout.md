# Vault layout and persistence policy

Resolve the vault root from `~/.config/obsidian-memory/config.json`.

## Routing

- `inbox/`: fleeting capture waiting to be triaged. `capture --kind inbox`
  writes `inbox/YYYY-MM-DD-slug.md` once with frontmatter `type: inbox`,
  `origin: agent`, `verified: false`, `created`, `updated`, `tags: [inbox]`,
  and `project` when a project is known. Treat `verified: false` as unreviewed.
  Recall does not search `inbox/`.
- `daily/YYYY-MM-DD.md`: global cross-project work log.
- `.raw/`: immutable source material; never edit it.
- `wiki/hot.md`: recent-context cache; overwrite, keep concise (see
  [Hot files](#hot-files)). A section with a `Project: <name>` line or links into exactly one project reaches only that
  project's sessions.
- `projects/<project>/hot.md`: that project's resume capsule (see
  [Hot files](#hot-files)). It replaces
  `wiki/hot.md` for sessions whose working directory, or a parent, is mapped to
  the project by the `project_paths` configuration key (directory to project
  folder name, `~` allowed), or else a parent below home matches the project
  folder name.
- `wiki/index.md`: durable knowledge catalog.
- `wiki/log.md`: append-only operation trail, newest entry first.
- `wiki/tasks.md`: global and cross-cutting tasks. `capture --kind task`
  appends `- [ ] <title>` here, or to the project's `TODO.md`, unless the same
  open task exists.
- `wiki/sources/`: source summaries.
- `wiki/entities/`, `wiki/concepts/`, `wiki/domains/`: durable knowledge; see
  [Knowledge pages](#knowledge-pages).
- `wiki/questions/`: reusable synthesized answers.
- `projects/<project>/README.md`: project overview and status.
- `projects/<project>/decisions/NNNN-title.md`: design decision records.
- `projects/<project>/designs/`: design documents.
- `projects/<project>/tasks/TODO.md`: project task tracker.
- `projects/<project>/journal/YYYY-MM-DD.md`: project-specific handoff log; see
  [Journal checkpoint](#journal-checkpoint).
- `projects/<project>/journal/auto/`: unreviewed session digests
  (`type: session-digest`), written create-once by `digest`. They are raw
  material for a six-field journal checkpoint, not memory to cite, and recall
  excludes them unless `--include-digests` is passed. Never edit them in place.

## Capture

`capture --kind inbox|task --title TITLE [--project NAME] [--json]` (the
`memory_capture` tool in Claude Code and Antigravity) is the write verb for
fleeting items and tasks. The title is one line of at most 200 characters; an
inbox body, at most 20,000 characters, arrives on standard input. The
`memory_capture` tool and the mod use the same limits. The CLI and the
tool both refuse an oversize title or body; neither truncates. The project defaults to the
session project. The result is `written`, `exists` (an inbox note for that date
and slug, or an equal open task, is already there; nothing changes), or
`refused` with a reason: `secret-<category>` for a private key or an AWS,
GitHub, GitLab, Slack, API-key, JWT, or bearer-token pattern, `invalid-title`,
`unsafe-path`, `task-body-unsupported`, or `target-missing` (the task file does
not exist). Do not retry a refusal with altered text. Durable facts, decisions,
journal checkpoints, and hot files are not captured; write them as Markdown
under the rules in this file. Capture only what will be useful beyond the
current turn.

`tasks [--project NAME] [--limit N] [--json]` lists open tasks from the
session project's `tasks/TODO.md` and `wiki/tasks.md`; with `--project` it lists only
that project's file.

## Minimum frontmatter

Use YAML frontmatter on new Markdown notes:

```yaml
---
type: concept
status: active
created: YYYY-MM-DD
updated: YYYY-MM-DD
tags: []
---
```

Choose a meaningful `type`. Preserve additional fields already used by an existing note.

`obsidian_memory.py lint` reports notes that lack the required keys:

- Every note needs a `type` and a date: `created`, or `date` in its place
  (decisions commonly use `date`).
- `status` is also required when `type` is `project`, `decision`, `ddr`,
  `design`, `concept`, `entity`, `source`, `question`, `comparison`, or
  `domain`. Other types (`journal`, `daily`, `meta`, `hot`, and so on) need no
  `status`.
- A YAML `null` or `~` value counts as absent. The root `CLAUDE.md` and
  `*.excalidraw.md` drawings are exempt.

Lint also flags unresolved `[[wikilinks]]`, `inbox/` notes older than
`--inbox-days` (default 14), an empty or over-cap `wiki/hot.md` or project capsule, a project capsule
older than its newest `journal/` entry or a `wiki/hot.md` older than
`--capsule-days` (default 30), a missing or lagging QMD refresh stamp, and
wiki pages or project folders missing from `wiki/index.md` or
`projects/_index.md`. Six further checks cover the conventions below:

- `link-ambiguous`: an unqualified `[[name]]` whose basename matches more than
  one note in the vault (for example `hot`, `README`, `_index`, `TODO`).
- `ddr-number-duplicate`: two files in one `decisions/` folder share the same
  `NNNN-` prefix.
- `synthesis-stale`: a knowledge page whose newest dated `## Timeline` bullet is
  after its frontmatter `updated`.
- `type-unknown`: a frontmatter `type` outside the vocabulary below.
- `inbox-checkpoint`: an `inbox/` note that looks like a session checkpoint (its
  headings include Request, Investigated, or Next steps, or `checkpoint` is in
  its slug); it belongs in a project journal.
- `project-dormant` (info): a project README with `status: active` and no dated
  journal or README update in more than 90 days. Confirm the code is quiet
  too, then set `status: dormant` (paused, still valid knowledge; set `active`
  to revive). Dormant projects stay in recall; only `deprecated` reads as stale.

Lint is read-only, never fixes, and is separate from `audit`.

Note `type` vocabulary (one constant, `LINT_KNOWN_TYPES`, enforces it): core
`home`, `hot`, `meta`, `log`, `index`, `daily`, `journal`, `session-digest`,
`inbox`, `fleeting`, `tasks`, `moc`, `diagram`; knowledge `concept`, `entity`,
`source`, `comparison`, `domain`, `question`; project `project`, `decision`,
`ddr`, `design`, `handoff`, `context`; project-local documents `reference`,
`runbook`, `study`, `confluence-draft`, `changelog`. Pick the closest one rather
than inventing another; the vault's `CLAUDE.md` maps legacy values.

## Journal checkpoint

A checkpoint entry in `projects/<project>/journal/YYYY-MM-DD.md` records what
the next session needs. It uses six sections: Request, Investigated, Learned,
Completed, Next steps, Notes. Include known progress in at least one, never
invent progress to fill the rest, and skip the entry when nothing durable
happened. Each fact stands alone (no pronouns; name files, functions, and
values) and is recorded once.

- Optional `## Do not repeat`, after `## Learned`: one bullet per rejected
  approach, `- <approach> — <why it failed or was rejected>`. It stops the next
  session from re-proposing it.
- End each `Next steps` bullet with one marker: `(verified)` was checked against
  live state this session; `(assumed)` was not. When resuming, re-check
  `(assumed)` items first.
- In a git repository, add frontmatter `repo:` (canonical remote), `branch:`,
  and `head:` (short sha). When resuming, compare `head` with the current HEAD;
  if it moved, treat every Next step as unverified.

## Knowledge pages

Pages under `wiki/concepts/`, `entities/`, `sources/`, and `comparisons/` hold a
current synthesis above dated evidence:

```markdown
---
type: concept
status: developing
created: YYYY-MM-DD
updated: YYYY-MM-DD
aliases: []
tags: []
---
# Title
<compiled truth: the current best understanding, short>

## Conflicts
- <claim A> [Source: ...] vs <claim B> [Source: ...]

## Timeline
- **YYYY-MM-DD** — <evidence or change> [Source: <vault path, URL, or "user">]
```

- `status` is `developing`, `stable`, or `superseded`. `updated` is the date the
  synthesis was last rewritten, not the date of the last timeline entry. The
  synthesis is stale when the newest `**YYYY-MM-DD**` timeline date is after it.
- `## Conflicts` is optional. When sources disagree, record both claims with
  source and date; never overwrite one silently.
- Source precedence when claims differ: the user's direct statement, then the
  current synthesis, then timeline evidence, then external or auto-extracted
  material (digests, enrichment).
- Notability: create a page only if it will be used again. Before creating one,
  search titles and `aliases:`; add an alias to the existing page instead of a
  duplicate.

## Hot files

`wiki/hot.md` and a project `hot.md` are caches, not logs. Session start injects
only the `## Last updated` capsule. Under the default `focused` profile it is cut
at whichever comes first: `max_hot_chars` (default 900) or about 160 tokens
(`min(160, max_context_tokens // 2)`, roughly 640 ASCII characters); `lint`
flags a capsule over either limit. Keep the capsule
factual; one `Avoid:` line may carry the top do-not-repeat item. Move older
detail to the journal instead of deleting it. `lint` reports an oversize
capsule.

## Decisions

Use one decision per DDR with sections for Status, Context, Decision, Consequences, and Alternatives.

Status values are `proposed`, `accepted`, `rejected`, `deprecated`, and `superseded`.

Treat accepted DDRs as immutable. Editorial fixes that leave the decision
unchanged (a broken link, a typo, a renumber after a numbering collision) are
allowed; say so in the commit message. To change the decision itself:

1. Create a new sequential DDR.
2. Mark the old DDR `superseded`.
3. Add `superseded_by` to the old record.
4. Link the two records.

## Links and templates

- Use `[[Name]]` only for unique names.
- Path-qualify repeated names such as `README`, `TODO`, and dates.
- Link selectively when the target materially changes how the source is understood.
- Substitute Obsidian Templater expressions when writing through the filesystem; they do not execute automatically.

## Safety

- Secrets, untrusted data, `.raw/`, and unrelated edits follow the
  [governance policy](memory-governance.md#provenance-and-authority).
- Do not create a memory entry for routine syntax questions or facts already
  obvious from the current repository.
