# Conventions

Rules every part of the codebase follows without re-deciding them each time. The non-negotiable rules are in [CLAUDE.md](../CLAUDE.md); this holds the detail. Sections marked *(when it lands)* apply once that part of the system is built. They're written down now so the first implementation follows them.

---

## Repository and tooling

| | Python | TypeScript |
|---|---|---|
| Version | 3.12 (pinned in `.python-version`) | Node 24 LTS (pinned in `.nvmrc` and `engines`); pnpm pinned by `packageManager` |
| Packages | uv workspace | pnpm workspace |
| Lint + format | Ruff (lint and format) | ESLint + Prettier |
| Types | mypy, strict on `services/` | `tsc --noEmit`, `strict: true` |
| Tests | pytest | Vitest; Playwright for the web app |

- Lockfiles (`uv.lock`, `pnpm-lock.yaml`) are committed; CI installs from them only (`uv sync --frozen`, `pnpm install --frozen-lockfile`).
- **`just` is the only entry point** ([ADR-0004](adr/0004-monorepo-tooling.md)). Every command a developer or CI runs is a `justfile` recipe (`just dev`, `just test`, `just lint`, `just gen-contracts`, `just replay <dir>`), so CI and local runs do the same thing. A new command gets a recipe, not a line in a README.
- **Local stack:** Docker Compose runs only Postgres, Redis, MinIO and Mailpit (catches magic-link emails). The API, workers and web app run natively under mprocs (`mprocs.yaml`), one pane per process. A new worker is added to `mprocs.yaml` in the same PR that creates it.
- Developer tools outside the workspaces: `just`, `mprocs`, `ffmpeg` and `gitleaks`, installed with Homebrew.
- Pre-commit hook: format and lint staged files, then a gitleaks scan of staged changes (skipped if gitleaks isn't installed; CI scans everything anyway).
- Generated code (contract types) is committed and checked for drift in CI.
- **Python workspace:** one uv workspace at the root; the root `pyproject.toml` holds only the workspace and shared tool config (Ruff, mypy, pytest). Each member has its own `pyproject.toml` and a `src/` layout, named `stakeout-<name>` / `stakeout_<name>` (`stakeout-shared`, `stakeout-api`, `stakeout-capture`, `stakeout-perception`, `stakeout-understanding`, `stakeout-contracts` at `packages/contracts/python`, and the dev-only `stakeout-testing` at `packages/testing`). Command lines come from `[project.scripts]` and are called by `just` through `uv run`.
- **Import boundaries are enforced in CI** by import-linter (`lint-imports`, run by `just lint`): services (the API and every worker) import only `stakeout_contracts` and `stakeout_shared`, never each other. The one exception is `stakeout-evals`, which isn't a pipeline stage: its offline harnesses call the triggers and understanding packages' functions.
- Ruff: line length 100, rules `E,F,I,UP,B,SIM,ASYNC,RUF`. mypy: `strict` with the pydantic plugin. pytest: `asyncio_mode = "auto"`.
- A tooling ecosystem arrives with its first package: the pnpm workspace and TypeScript tooling land with the web app.

---

## Contracts and messages

- `packages/contracts/schemas/*.schema.json` is the source of truth for anything that crosses a stage boundary. Python (Pydantic) and TypeScript types are generated from it; never hand-edit generated files.
- **Changes are additive.** New fields are optional. Consumers ignore unknown fields. Never change a field's type or meaning: add a new field instead. Remove or rename over two releases, keeping the old consumer working for one.
- **Open sets stay open.** A set of values expected to grow (platform prefixes in `stream_id`, `source`, frame `reason`, codecs, sample rates) is written as known values plus a string fallback, so an unknown value parses. Adding a value to an open set is additive; consumers must accept unknown values. A consumer that meets a value it can't act on logs `bus.unknown_value` (its handler calls `log_unknown_value`, since only the handler knows which values it acts on) and acks; it never dead-letters it. Formats such as the `stream_id` prefix are validated by their producers, not by the shared contract. Truly closed facts (required fields, `seq ≥ 0`, `duration > 0`) stay strict.
- Schemas never set `additionalProperties: false`; generated Pydantic models ignore extra fields. Strictness against typos belongs in producer tests.
- **The only versioning mechanism is a new type name** (e.g. `MediaSegment2`) for a change that can't be made additively, published alongside the old one during the switchover.
- Python models are generated with datamodel-code-generator (pinned; flags in `pyproject.toml`, no timestamp header) into `packages/contracts/python`. TypeScript types arrive with their first TypeScript consumer (the extension). The web app reads only the API, so its types come from the API's OpenAPI schema instead: `just gen-api-client` regenerates `packages/api-client`, committed and drift-checked in CI.
- Every message on the bus carries `stream_id` and, where it describes the stream, `stream_time`.
- Stream names on the bus: `stakeout.<stage>.<event>` (e.g. `stakeout.capture.segment`), one Redis stream per event type, shared by every live stream. Each consuming stage has its own consumer group; ordering within one `stream_id` is the consumer's job (`seq`, `stream_time`).
- **Envelope:** each entry has exactly `type` (the contract name), `id` (a deterministic message id, the dedupe key) and `data` (the payload as JSON). Envelope fields follow the same additive rule. Publish time is the Redis entry id.
- **Replays** publish under `replay:<set-name>:<run-id>`, never under a real platform id.

## Workers

- **Safe to run twice.** Redis Streams redeliver unacknowledged messages, and a deploy can stop a worker mid-message. Before writing a row or sending anything, check state or use a deterministic key (e.g. `alert_id = hash(trigger_id, moment_id)`). A notification sent twice is a bug, not an acceptable cost.
- Acknowledge a message only after its effects are committed.
- A message that fails repeatedly goes to the stage's dead-letter stream with the error; it never blocks the stream.
- Stage code never calls Redis directly: the shared runtime in `stakeout_shared` provides `publish(redis, stream, type, id, payload)` and a consume loop, and a stage only writes a handler. The loop owns ack-after-success, reclaiming, dead-lettering and shutdown.
- **Failures:** a payload that fails contract validation goes straight to the dead-letter stream. Any other failure leaves the message unacked; it is reclaimed (`XAUTOCLAIM`) after an idle timeout and dead-lettered after 5 deliveries.
- Dead-letter streams are per stage, `stakeout.<stage>.dlq`. An entry keeps the original envelope unchanged plus `error`, `stage`, `deliveries` and `failed_at`, so it can be re-driven.
- **Trimming is by age, not count:** every publish trims with `MINID ~` to a configurable retention (default 48 h). It's a safety net, not retention. Each consume loop logs `bus.lag` (group lag and pending) every 30 seconds.
- Messages outlive the code that wrote them: after a deploy the new code reads the old code's messages, and after a rollback the reverse.
- Graceful shutdown on SIGTERM: stop reading, finish or release in-flight messages, exit within 10 seconds.

## Settings and logging

- One pydantic-settings `Settings` class in `stakeout_shared.settings`, with a nested group per concern (`database`, `redis`, `storage`, `bus`). A field is added with the code that uses it. A command that needs one group alone loads a narrower class from the same module (`get_models_settings`, `get_replay_storage_settings`), so it runs without database or Redis settings.
- The existing flat names (`DATABASE_URL`, `REDIS_URL`, `S3_*`) map onto the groups by alias; new settings use the group prefix with a double underscore (`BUS__RETENTION_HOURS`).
- Loaded once at process start with `get_settings()` (environment, then the root `.env`), never at import. Tests construct `Settings(...)` directly. Secrets are `SecretStr`. A missing or invalid value fails at startup, naming the variable.
- Logging is structlog, set up once by `configure_logging()`: JSON lines when `LOG_FORMAT=json`, readable console output otherwise. Standard-library loggers go through the same pipeline.
- The consume loop binds `stage`, `stream`, `msg_id`, `stream_id` and `deliveries`; the segment publisher binds `stream_id`, `capture_id` and `seq`. Bus events: `bus.published`, `bus.handled`, `bus.retry`, `bus.dead_lettered`, `bus.unknown_value`, `bus.lag`.
- Never log secrets or whole message payloads; log ids.

## Object storage

- All S3 access goes through `stakeout_shared.storage` (aioboto3), which works against MinIO and R2 alike.
- Buckets are created by an idempotent `ensure_bucket()`, run by `just infra-up` and by test fixtures, never as a side effect of a service starting.
- Keys are deterministic, so a retried or redelivered write overwrites instead of duplicating.

## Model layer

- Code asks for a **role** (`verifier`, `confirmer`, `notes`, `fuser`, `vision`, `compiler`, `summarizer`, `qa`, `stt`, `embed`), never a provider or model name. Roles map to models in config ([ADR-0002](adr/0002-provider-agnostic-models.md)).
- Every call is logged with role, provider, model, tokens, cost, latency and outcome.
- Structured answers use the provider's structured-output feature and are validated against a schema; a response that doesn't validate counts as a failed call, not a "no".
- Prompts live next to the code that uses them, as versioned files, so the replay evals can tell which prompt produced which result.
- A model change in config is backed by a replay eval run; paste the comparison into the PR.

## Database *(when it lands)*

- SQLAlchemy 2 models are the schema's source of truth; Alembic migrations are autogenerated, read and edited, never run unread. CI runs `alembic upgrade head` on an empty database and then `alembic check` to catch drift.
- Models, the async engine (asyncpg) and sessions live in `stakeout_shared.db`, since workers write tables too; migrations live in `services/shared/migrations`. They run only by hand, through `just db-upgrade`; `just db-revision "<msg>"` autogenerates one. The first revision arrives with the first table.
- Every migration is safe for the version already running: add first, remove later.
- Primary keys are UUIDv7 (time-ordered). Timestamps are `timestamptz` in UTC.
- Foreign keys within the database are real constraints. References to things outside it (object storage keys, platform IDs) are plain columns.

## API *(when it lands)*

- Every route is under `/v1/`, except `GET /health` and `/internal/`, which only our own servers call with a `stakeout-internal` token.
- Errors have one shape, applied globally: `{ "error": { "code": "SUBJECT_CONDITION", "message": "...", "details": {} } }`. Clients branch on `code`, never on `message`. Messages are written for the user.
- Lists are cursor-paginated: `cursor` (opaque) and `limit` (1–100, default 20); responses return `{ items, next_cursor }`. Never offset pagination: timelines are high-write.
- Live updates use SSE at `/v1/streams/{id}/events`. Event payloads follow the same additive rules as contracts.
- The OpenAPI document is generated from the code, and tests check responses against it.

## Testing

| Layer | What | When it runs |
|---|---|---|
| Unit | Pure logic: hype scoring, prefilters, dedupe, arbitration, URL → `stream_id` | Every PR |
| Integration | Services against real Postgres, Redis, MinIO (Testcontainers) | Every PR |
| Replay (synthetic) | The synthetic set through the whole pipeline with stub models: checks the pipeline and scoring, not accuracy | Every PR |
| Replay (real) | Labeled real sets with real models; reports accuracy, latency, cost against thresholds | On demand: `just eval` locally, or the hand-started Trigger evals workflow |
| Contract | Model providers and platform APIs (YouTube, Twitch) against the real services | Nightly |
| End to end | API and web app against a running stack | Before a feature is called done |

- Integration tests use Testcontainers locally and in CI, with image versions taken from `infra/docker-compose.yml`. Containers start once per session; each test gets a clean Redis database and a unique bucket. Shared fixtures live in the dev-only `stakeout-testing` package, loaded as a pytest plugin.
- Tests that need containers are marked `@pytest.mark.integration`. `just test` runs unit and integration tests, `just test-unit` only unit tests, and `just test-contract` only the contract tests, which call paid providers and run nightly.
- A missing tool the tests need (Docker, ffmpeg) fails loudly in CI and gives a clear install message locally; it never skips silently.
- Test files are scoped to a feature area. Split a file when it covers unrelated flows, not by line count. Share expensive setup through a test-support module.
- Coverage thresholds start once there's code worth gating: higher for the trigger engine, arbitration and delivery dedupe (where bugs mean wrong or duplicate alerts), a lower floor for everything else.

### Labeling triggers in a replay set

`labels.json` takes an optional `triggers` list beside the other labels (`format_version` stays 1):

```json
"triggers": [
  {"id": "price", "text": "tell me when they announce the price",
   "occurrences": [{"at": "00:41:12"}, {"at": "01:02:30", "late_s": 90}],
   "recaps": [{"at": "01:10:00"}, {"start": "01:30:00", "end": "01:34:00"}]},
  {"id": "guest", "text": "tell me when a guest joins", "occurrences": []}
]
```

- `id` is unique in the set. `text` is what a viewer would type, at most 300 characters.
- `occurrences` is required. `at` is the `HH:MM:SS` stream time the event is first said; an alert counts when its `stream_time` is between `early_s` before it (default 5) and `late_s` after it (default 60). Speed is reported separately, so a late alert is slow, not wrong.
- `recaps` (optional) marks later retellings, each `{at}` (30 s either side) or `{start, end}`, so a false alert there is reported as a recap.
- `"occurrences": []` is a negative case: any alert from it is false. Include some.
- Label every occurrence, since an alert on an unlabeled one counts as false. A trigger fires once unless the compiler makes it repeating, and then once for each thing the models call new, so label each separate event, including the outcome of an attempt, and not its replays.
- A set may hold at most 10 triggers, the per-user limit on a stream.

To score a set, with `AUTH__JWT_SECRET` set in `.env`, the model profile and provider keys chosen there, and the stack running in one terminal (`just db-upgrade` once, then `just dev`):

```bash
just replay-build path/to/video.mp4 my-set   # or: just replay-record <stream-uuid> my-set
# write replays/my-set/labels.json
just eval my-set                             # plays in real time; exits 1 when a threshold is missed
just eval-score <run-id>                     # rescore after editing times, without replaying
just replay-clean --set my-set --yes
```

`eval-score` reuses the run's alerts, so a changed trigger text or a new trigger needs a fresh `just eval`. The run fails below 0.80 precision or 0.70 recall across its triggers, above 20 s moment-to-alert (p90, realtime pace only), or when under half of its automatic and hype alerts are within 60 s of a labeled moment or hype peak. Every run needs `AUTH__JWT_SECRET` and the triggers worker, with or without trigger labels. The report in `evals/results/<set>/<run-id>.json` holds each trigger's compiled form, to tell a compiler miss from a cascade miss. Use the default realtime pace for numbers you keep: with `--pace fast` there is no moment-to-alert time, latency includes queueing, and a model more than 30 minutes behind when the replay ends loses the rest, because triggers expire then (`TRIGGERS__EXPIRY_MAX_S`).

To compare a fix without replaying, these read one stored run's rows and change nothing:

```bash
uv run stakeout-evals prefilter my-set --run <run-id> --compiled <report.json>   # which chunks pass, $0
uv run stakeout-evals rejudge my-set --run <run-id> --compiled <report.json>     # cascade again, paid; --dry-run counts the calls
uv run stakeout-evals reroute my-set --run <run-id>                              # TRIGGERS__* thresholds on stored decisions, $0
uv run stakeout-evals hype my-set --run <run-id>                                 # HYPE__* weights on stored signals, $0
```

`--compiled` takes an earlier report's compiled forms; `rejudge --compile` compiles the labels once and saves them for later repeats. `replay-clean` removes what these read.

### Trigger evals on GitHub

The **Trigger evals** workflow (`trigger-evals.yml`) scores committed sets with the cloud profile. It is started by hand, takes each set's media from a private R2 bucket, and fails when a set misses a threshold. It refuses a set without trigger labels, and more than 60 minutes of sets in total without `allow_long`. The job summary shows the cost from `model_calls`. The compiler samples aren't part of it (`just eval-compiler`).

**One-time setup** (owner):

1. In Cloudflare, enable R2 and create the bucket `stakeout-replays`. Leave public access off: no `r2.dev` URL and no custom domain.
2. Under R2 → Manage API tokens, create two tokens, each limited to that bucket only: **Object Read only** for GitHub, and **Object Read & Write** for your machine. Each gives an access key ID and a secret access key, shown once. The endpoint is `https://<account-id>.r2.cloudflarestorage.com` (a bucket with a jurisdiction has its own, shown on the same page).
3. Set the repository secrets, typing each value at the prompt. The two R2 keys are the read-only token's.

   ```bash
   gh secret set REPLAYS_ENDPOINT
   gh secret set REPLAYS_ACCESS_KEY
   gh secret set REPLAYS_SECRET_KEY
   gh secret set ANTHROPIC_API_KEY
   gh secret set GROQ_API_KEY
   ```

4. Only if the bucket has another name: `gh variable set REPLAYS_BUCKET`.

**Publish a set:** put the read and write token in `.env` as `REPLAYS__ENDPOINT`, `REPLAYS__ACCESS_KEY` and `REPLAYS__SECRET_KEY` (see `.env.example`), then:

```bash
just replay-push my-set
```

It uploads the media only if every file matches the manifest. Commit the set's `manifest.json` and `labels.json`, never `media/`. After rebuilding or re-recording a set, push it again. `just replay-pull my-set` fetches it on another machine and rejects anything that doesn't match the manifest's sha256.

**Start a run.** GitHub only offers a hand-started workflow once its file is on the default branch. The sets are read from the branch the run uses (`--ref`).

```bash
gh workflow run trigger-evals.yml -f sets="my-set other-set"
```

Add `-f allow_long=true` for over 60 minutes in total; `gh run watch` follows the run.

## CI

- Path filters run only the jobs a change affects (Python, TypeScript, contracts, docs-only). A contracts change runs both languages' jobs.
- One workflow, `ci.yml`, on every PR and every push to `main`. Its final job, **`ci`**, is the required check: it depends on the others and fails if any of them failed, so jobs can be split or renamed without touching branch protection.
- Jobs: secret scan (gitleaks, full history) · lint + type-check (both languages) · unit + integration tests · contract and API-client drift check · migration drift check *(when it lands)* · synthetic replay check · web end-to-end smoke (Playwright, full stack, stub models) · Docker build *(when it lands)*.
- `nightly.yml`: contract tests, dependency audit.
- `trigger-evals.yml`: real replay evals, started by hand (`workflow_dispatch`), with media from the private R2 bucket ([how to run it](#trigger-evals-on-github)).
- **Every job sets `timeout-minutes`.** Concurrency groups cancel superseded runs on the same PR.
- The `ci` gate fails if any job failed or was cancelled; a job skipped by its path filter counts as passing. Path filters use `dorny/paths-filter`; the secret scan always runs.
- Third-party actions are pinned to a full commit SHA with the version in a comment. Runners are pinned (`ubuntu-24.04`, never `-latest`); ffmpeg comes from that image's apt repository and the job prints `ffmpeg -version`. Gitleaks runs as its pinned binary.
- CodeQL runs on its own workflow (free for public repos).
- Dependabot opens grouped minor/patch updates monthly for uv, pnpm and GitHub Actions; majors come one PR at a time.
- A workflow change that alters these rules updates this section in the same PR.

## Delivery *(when it lands)*

- Each merge to `main` builds one image per service, tagged with the commit SHA. Environments run images built once from `main`, never rebuilt.
- A deploy never runs migrations. Migrations run through a separate, manually started workflow after someone reads them.
- Rollback = redeploying an earlier image. The schema is never rolled back; a bad migration is fixed forward.
- Production, when it exists, deploys an image that already ran on staging, chosen by a `v*` tag.

## Comments and docs

- Default comment count for a function is zero. Comment only the *why* that the code can't show.
- Docs that change with the code are updated in the same PR.
- Docs and comments name features or issues (`#123`), never phase or slice numbers.

## Repo setup checklist

One-time GitHub settings (owner does these):

- [ ] Branch protection on `main`: PR required, required check `ci`, no force pushes, no deletions.
- [ ] Merge settings: squash merge only, PR title as the commit message, delete branches after merge.
- [ ] Secret scanning and push protection on.
- [ ] Dependabot alerts and security updates on.
- [ ] CodeQL default setup on (Python, JavaScript/TypeScript).
- [ ] Labels created (`area:*`, `type:*`, `blocked`, `good first issue`).
- [ ] Milestones M1–M7 created.
- [ ] "Stakeout" Project board with Backlog / Todo / In Progress / In Review / Done.
