# How we work

How Stakeout is planned, tracked, reviewed and shipped. Engineering rules for the code itself live in [CLAUDE.md](../CLAUDE.md) and [CONVENTIONS.md](CONVENTIONS.md).

> Adapted from the Cliqpay process, with one big difference: **we track work in GitHub, not Linear.** Everything that lived in Linear there (issues, projects, planning docs, runbooks) lives in GitHub Issues, the GitHub Project, or this repo's `docs/`.

---

## Where things live

| What | Where |
|---|---|
| Tasks, bugs, ideas and the discussion about them | GitHub Issues |
| Status of work (Backlog → Done) | The **Stakeout** GitHub Project board |
| v1 milestones (M1–M7) | GitHub Milestones |
| The design, decisions, plans, roadmap, conventions, runbooks | This repo's `docs/` |
| RFCs for features not already designed | `docs/rfcs/`, reviewed as a PR |
| Local setup | `README.md` |
| Rules for Claude sessions | `CLAUDE.md` |

Since there is no Linear, docs that Cliqpay kept outside the repo (process, onboarding, ops runbooks) live in `docs/` here. The test for anything else: if a PR could make the doc wrong, it belongs in the repo, where the PR can fix it.

---

## How work is organised

- **Milestone:** a stage of a release with a demo at the end (v1's M1–M7 in [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)). Later releases (v1.x, v2…) get their own milestones from [ROADMAP.md](ROADMAP.md). A milestone is never a bucket like "future" or "misc".
- **Feature issue:** one issue per feature, named after the feature ("Server capture", "Trigger evaluation cascade"), never "Phase N". Its description says what the feature is, the questions its design must answer, and the done-when list. If an RFC exists, the design lives only there.
- **Sub-issue:** one buildable slice of a feature, small enough to review as one change. The phases in the implementation plan become sub-issues, titled by what they build ("Redis Streams bus and worker runtime"), not by number.
- **Backlog:** unscheduled ideas are plain issues with no milestone. Related ones sit under one parent issue.

### Labels

- **Area** (exactly one per issue): the part of the system that owns the work.
  `area: capture` · `area: perception` · `area: understanding` · `area: triggers` · `area: delivery` · `area: web` · `area: extension` · `area: models` · `area: evals` · `area: platform` (repo, CI, infra, deploys)
- **Type** (exactly one): `type: feature` · `type: improvement` · `type: bug`
- **`blocked`:** waiting on something outside our control (a platform API answer, a paid test, a decision). Say what in the description.
- **`good first issue`:** for future contributors (the repo is public).

### Statuses (Project board)

Backlog → Todo → In Progress → In Review → Done. Closing as "not planned" or duplicate ends an issue without doing it. Move an issue to In Progress when you start it, not when you open the PR.

---

## From issue to merged code

1. Assign the issue to yourself and move it to **In Progress**.
2. Create the branch from the issue (`gh issue develop 123 --checkout`, or "Create a branch" on the issue page), so its name starts with the issue number: `123-redis-streams-bus`.
3. Open a PR with `Fixes #123` in the description. GitHub links it and closes the issue when the PR merges.
4. CI must pass. The required check is `ci` (see [CONVENTIONS.md](CONVENTIONS.md#ci)).
5. Review:
   - The repo owner can merge their own PR once CI passes.
   - Anyone else needs one approval from someone other than the last person who pushed. New pushes dismiss earlier approvals.
   - Reviewers read the diff, not the summary.
6. Merge with **squash**, so `main` has one commit per PR with the PR title as the message.

Keep each PR to one sub-issue, reviewed and merged on its own. Never pile several sub-issues into one PR or let them pile up unreviewed on a long-lived branch.

### Branching: trunk-based

- `main` is the only permanent branch and changes only through PRs that pass CI. No environment branches.
- **Now (no deployed environment yet):** each sub-issue's PR merges straight to `main`.
- **Once staging deploys automatically from `main`** (implementation plan phase 7.7): a multi-slice feature gets a feature branch cut from `main`, named from the feature issue. Slices stack on it: the first slice branches from the feature branch, each later one from the previous slice's branch, so each PR shows only its own diff. When a slice merges, retarget the next PR onto the feature branch. When every slice is in, one PR takes the feature to `main`, so staging deploys it once, not half built. Merge `main` into the feature branch to keep it current; never rebase it.

---

## Building a feature

1. **Design first, if it isn't designed yet.** Most v1 features are already designed in [DESIGN.md](DESIGN.md); build them from there. For anything new or a change to the design: grill the idea (the `grilling` skill), check it against `DESIGN.md` and the code, then write an RFC in `docs/rfcs/NNNN-<feature>.md`, opened as a PR. It states:
   - the problem, who it's for, and what's out of scope;
   - the proposed design, with exact numbers (cooldowns, thresholds, limits, latencies), since "the design doc covers it" isn't a decision;
   - alternatives considered and why each lost;
   - effects on other stages, contracts, costs and latency;
   - open questions and the proposed breakdown into slices.

   PR comments are the review. Nothing is sliced or built until it's merged. A choice with real alternatives that outlives the feature also becomes an ADR.
2. **Slice vertically.** Each sub-issue is a whole working flow that can be reviewed alone, not a horizontal layer ("all the tables, then all the workers"). Create sub-issues only once the breakdown is agreed, each with its own done-when check and one area label.
3. **One slice at a time** (the `tdd` skill for test-first work). Branch and PR as above. Review your own diff before committing. Don't start the next slice on a boundary that's still in question; put review findings on the issue.
4. **Stop on an architectural smell** (`codebase-design`, `domain-modeling`). Name what's overloaded and why it'll get worse, weigh real alternatives, record the decision as an ADR, and fold the refactor into the work in flight.
5. **Audit the whole feature when its slices are merged** (`code-review`) with fresh eyes. Verify every finding yourself before acting on it, and fix critical findings first, with a test for the gap.
6. **Housekeeping before calling it done:** comments that restate code or point at an issue instead of giving the reason, test files covering unrelated flows, and decisions that only exist in a PR comment instead of the docs.
7. **Run it end to end**, once, on a replay set and on at least one real live stream (`e2e-test-local` for the API). Say what was skipped.
8. **After merging, watch the CI run on `main`** to green.

---

## Architecture decisions

An ADR records one decision that had real alternatives, in under about 600 words, using [docs/adr/template.md](adr/template.md). See [ADR-0003](adr/0003-record-architecture-decisions.md) for what belongs in one and what doesn't. A slice that doesn't change a decision doesn't touch an ADR. Never append a "decisions made building X" section: edit the ADR, or supersede it and delete the old one.

---

## Working with Claude Code

Claude sessions follow `CLAUDE.md` and use the `gh` CLI for issues, PRs and the Project board. Two rules apply to everyone:

- Nothing is committed until a person has read the diff.
- A session's summary of its own work is not a review. Read the code.

Skills that map onto this process:

| Step | Skill |
|---|---|
| Sharpening a design before the RFC | `grilling` |
| Writing a feature spec / RFC | `product-management:write-spec` |
| Test-first implementation | `tdd` |
| Module and interface design | `codebase-design` |
| Terms and hard-to-reverse decisions (ADRs) | `domain-modeling` |
| Reviewing a diff or a whole feature | `code-review` |
| A bug that resists a first look | `diagnosing-bugs` |
| Running the API end to end | `e2e-test-local`, `e2e-test-remote` |

---

## Secrets and access

- Never paste a secret into an issue, PR, commit or chat. **This repo is public**: a key that appears anywhere counts as leaked and is rotated immediately.
- Develop with your own provider keys in `.env` (git-ignored); production secrets stay with the repo owner.
- GitHub secret scanning with push protection, Dependabot alerts and CodeQL are free for public repos, and should all be on (see the repo setup checklist in [CONVENTIONS.md](CONVENTIONS.md#repo-setup-checklist)).
