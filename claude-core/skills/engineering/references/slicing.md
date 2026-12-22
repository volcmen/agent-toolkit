# Tickets and merge requests: one combined MR per feature

A reviewer's attention is the scarce resource, and every MR charges it a fixed
price: a notification, a context switch, a rebase, an approval the next push
resets. So work is combined, not scattered: one feature, one ticket, one
branch, one MR per repository, however large, with its steps as commits. A
feature is what is demonstrated and released together: an epic, or the part of
it that ships in one phase. David's decision of 2026-11-16. The model is
NoTraffic !18097: one ticket, 48 commits, 13,868 changed lines, reviewed by
increments.

## Where does this change go?

Stop at the first rung that holds.

1. An MR of mine for this feature is open in this repository: commit there.
2. Its MR merged and this is a finding from review, QA, or a walkthrough: the
   round's fix MR, one per repository per round, under one ticket. A round is
   everything one review pass, QA pass, or walkthrough produced.
3. New scope for a merged feature: its next phase, one ticket and one MR.
4. A new feature: one ticket per repository it touches (API, UI, end-to-end
   tests), one branch and one MR each.

A further MR needs one of these reasons, named in its description: it must
deploy first (a migration, infrastructure, a flag); it is a production hotfix
that cannot wait for the feature; it is unrelated to the feature; it is the
backport of a merged commit to a release branch; the reviewer asked for the
split; the diff would otherwise stop rendering.

## Tickets

- A ticket is one deliverable in one repository: one ticket, one branch, one
  MR. A feature across repositories is an epic with one ticket per repository,
  plus tickets with no MR for research, decisions, runbooks, and rollout.
- Parts of a deliverable (layers, components, endpoints, a contract, tests, a
  design pass) are a checklist in the ticket and commits in the MR, never
  tickets of their own.
- Tickets that already exist at a finer grain go out in one MR when the user
  says so: the branch carries the first key, the description lists the rest.
- Plan an initiative in one local note with its ticket and MR counts. Create
  tracker items only for the epic that starts now, in one batch the user has
  seen, and none for work that has already merged.
- A repository rule that caps MR size or asks for a split by layer does not
  split a feature. State the size in the description; preflight reports that
  rule as waived by this decision, not as a blocker.

## Inside a combined MR

- Commits are the reading path: one step each, titled `[TYPE] KEY: what
  changes`, tests in the commit of the code they cover. A refactor that keeps
  behaviour, a mechanical bulk (rename, formatter, generated code, lockfile),
  and a restyle are commits of their own, so a reviewer can skim them.
- Tests ship in the MR. Every new public function, endpoint, component, or
  setting has a caller in it.
- Unfinished or risky behaviour is dark behind its flag, so the MR can merge
  as soon as it is coherent and be switched off instead of reverted.
- The description is the map, in this order: what and why in one paragraph;
  "What changes for the user"; "Fixed along the way"; "Notes" (data and
  compatibility, merge order with the other repositories, known limits left
  for a follow-up); "Tests" (commands, counts, the tests ticket and MR). Past
  a few thousand lines add "Read first": the files and decisions that need a
  human.
- Open it when the first complete, tested version of the feature works: not
  at the first commit, and not after everything imaginable is in.
- After review starts, append commits and never rewrite reviewed ones. Rebase
  when the default branch moved under it, say so, and keep the reviewed
  commits patch-identical. One note per push: the range since the reviewed
  head, what it adds, and the commit that answers each finding.
- Fix every finding of a round before one push: each push is one version for
  the reviewer to compare, and it resets approvals.
- An MR open longer than about a week is reported to the user with a proposal:
  merge it dark at its last reviewed state and continue as the next phase.
- Keep the diff renderable. GitLab collapses a diff past 10,000 changed lines
  or 300 files and refuses it past 100,000 lines or 3,000 files. Near the
  first, say so and point to the commits; before the second, land in phases.

## Limits

- One open MR per feature per repository. At most three of my MRs wait on any
  one reviewer and six are open in total, drafts included, counted across
  every repository: `glab mr list --group <group> --author=@me`, and again
  with `--reviewer=<username>`. A production hotfix and the release-branch
  twin of a merged MR are outside the limits.
- At a limit, or while the queue is already above it, work waits on its
  branch and the queue is reported to the user. Nothing opens "just once".
- No chains: an MR targets the default or a release branch. One MR may sit on
  one open parent only when it cannot start from the default branch and the
  parent is in review. MRs of one feature in different repositories are not a
  chain; their descriptions state the merge order.
- One message per review round, naming at most three MRs and their order.
- A cross-cutting pass (restyle, rename, formatter, dependency bump) goes into
  the feature's MR as its own commits, or runs when the area has no open MR.

## Never

Split by layer. Send tests after their code. Number MRs "1/4". Open an MR per
step, per component, or per finding. Create a ticket to have something to
open an MR for.

## Automation

Agents work a ticket to its end on its one branch; they never add a branch or
an MR to the plan. A side improvement unrelated to the feature still goes to
its own ticket and waits its turn. Split parallel work by repository, or by
files that do not overlap and integrate on the feature branch, never by layer
into separate MRs. When output outruns review, the choices are less code, a
queue, a walkthrough, or another reviewer the user names. More MRs is not one
of them.
