# Stakeout

Stakeout watches live streams for people and turns them into a live timeline of moments, alerts, catch-ups and recaps. Python (FastAPI + async workers), Next.js, a WXT browser extension, Postgres + pgvector, Redis Streams. Design: [docs/DESIGN.md](docs/DESIGN.md). Read it before touching capture, triggers or the model layer. This file holds the operating rules, not the design.

## Git — hard rules

- **Never put Claude's name anywhere**: not in commit authorship, commit messages, code comments or docs. No `Co-Authored-By: Claude`, no attribution lines.
- **Never commit without the user reviewing the diff first.** Stage and prepare changes, show what would be committed, and wait for an explicit go-ahead before `git commit`. Every time, not once per session.
- Never push, force-push, or amend published commits without explicit instruction.

## Work tracking

Work is tracked in **GitHub** (Issues, sub-issues, Milestones and the Stakeout Project board), not Linear: [docs/HOW_WE_WORK.md](docs/HOW_WE_WORK.md). Every issue has exactly one `area:` label and one `type:` label. Branches carry the issue number and PRs say `Fixes #123`. All docs live in this repo. Name a feature or its issue in docs and comments, never a phase or slice number.

When a feature's design isn't already settled in `docs/DESIGN.md`, write an RFC first (`docs/rfcs/`), reviewed and settled before any slicing or code.

An ADR records one decision that had real alternatives ([ADR-0003](docs/adr/0003-record-architecture-decisions.md)). A feature that doesn't change a decision doesn't touch an ADR, and an ADR never gets a "decisions made building X" section: edit it or supersede it.

## Workflow

- **Present a plan before implementing anything non-trivial or structural**: new dependencies, restructuring modules, schema or contract changes, new architectural patterns. Wait for an explicit go-ahead before writing code. Small, obviously scoped fixes in one file don't need this.
- **Run a feature end to end before calling it done**: against a replay set and at least one real live stream (the `e2e-test-local` skill for the API).
- Each issue's "Done when" check, from [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md), must pass before the PR is opened.

## Build incrementally, not upfront

`docs/DESIGN.md` describes the full v1 target. It's a design reference, not a build order. Nothing in it gets scaffolded until the task in front of you needs it:

- **Schema:** create a table or migration only when the code being built in that change needs it. Building capture doesn't mean also creating `alerts`.
- **Config:** a setting or model role is added in the change that wires it up, never ahead of it.
- **Contracts:** a schema in `packages/contracts` is added when its first producer or consumer is built.
- **The tell:** if the reason for adding something is "the design doc mentions it eventually" rather than "what I'm building now needs it", stop and check whether it belongs in this change.

## Non-negotiable engineering rules

- **Stages talk only through contracts and the bus.** Workers never import each other's code; they share `packages/contracts` and `services/shared` only.
- **Every worker is safe to run twice.** A message can be redelivered after a crash or deploy. Check state or reuse a reference before writing or sending anything. A duplicate alert is a bug.
- **Message and contract changes are additive.** New fields are optional, consumers ignore fields they don't know, never change a field's type or meaning. Remove or rename over releases.
- **`stream_time` is the timeline's clock.** Every perception output, moment and alert carries it; wall-clock time is metadata only.
- **Provider-agnostic.** No model, STT or platform provider is called outside its adapter. Code asks for a model **role** (ADR-0002), and capture platforms sit behind capture sources.
- **No stream media is redistributed.** Store short-lived audio and frames for processing; show text, timestamps and deep links.
- **No secrets committed.** Keys come from environment config only; `.env.example` holds the shape.

## Migrations

- SQLAlchemy models are the schema's source of truth. Change the model, **autogenerate** the Alembic migration, read the SQL, add any hand-written parts, run it, then run `alembic check`. Never run a generated migration unread, never auto-run one in any environment.
- Renames are hand-written, never accepted as a generated drop + add.
- Every migration keeps the version already running working (expand, then contract), because migrations go live before the code.

## Testing

- **Unit:** pure logic (hype scoring, trigger prefilters, dedupe, arbitration rules). Co-located `tests/` per package.
- **Integration:** real Postgres, Redis and MinIO (Testcontainers), not mocks.
- **Replay evals:** recorded streams with labeled expectations, run on demand (locally or by a hand-started workflow), never automatically. Every PR runs only the $0 synthetic check with stub models.
- **Contract:** model providers and platform APIs (YouTube, Twitch) against the real services, nightly, not per commit.

Details: [docs/CONVENTIONS.md](docs/CONVENTIONS.md).

## General conventions

- Don't add abstractions, error handling or config beyond what the current task needs.
- **Minimal comments; the default for a function is zero.** Comment only where the *why* isn't obvious from the code (a workaround, a non-obvious invariant, a race being guarded). Never restate what the code does. Don't cite an issue, ADR or doc as a stand-in for the reason: either the why is worth one sentence inline, or it needs no comment.
- **Don't create a new module or worker for what is really one more function on something that exists.** Reserve new modules for a genuinely distinct responsibility.
