# Stakeout v1 — Implementation Plan

> **Status:** Draft · **Date:** 2026-12-06 · **Companion to:** [DESIGN.md](DESIGN.md)
>
> The v1 build, broken into small phases. Each phase is **1–3 days** of focused work and ends in something that runs, is tested and is merged to `main`.

---

## How to use this plan

- **Milestones** (M1–M7) match [DESIGN.md §16](DESIGN.md). Each milestone ends in a demo.
- **Phases** are the unit of work. One phase = one pull request (or a few small ones).
- Every phase has a **"Done when"** check. A phase isn't finished until that check passes and CI is green.
- Phases within a milestone mostly run in order. Where a phase can run in parallel, it's marked ∥.
- If a phase grows past ~3 days, split it before continuing.
- In GitHub, each milestone is a Milestone, and each phase becomes a sub-issue titled by what it builds (not its number), under a feature issue ([HOW_WE_WORK.md](HOW_WE_WORK.md)). The issues and the Project board are the live status; this doc is the plan.

**Estimated total:** 44 phases, roughly **13–16 weeks full-time** (about double part-time). This is more than the design doc's earlier 10–12 week estimate, now that the work is broken down.

---

## M1 — Foundations
**Demo:** a recorded video file flows through the system as segments, on the bus and in object storage (no database tables yet).

| # | Phase | Build | Done when |
|---|---|---|---|
| 1.1 | Repo tooling | uv workspace (Python), Ruff, mypy, pytest, import-boundary rules, pre-commit, `justfile`, GitHub Actions with path filters and the `ci` gate (secret scan, lint + type-check, tests), Dependabot. TypeScript tooling lands with the web app | CI runs green on the Python workspace; `just lint` and `just test` work locally |
| 1.2 | Contracts | `MediaSegment` made consumer-tolerant (open sets, no `stream_id` pattern, `replay` prefix); codegen to Pydantic; CI check that generated code is current. Other schemas land with their first producer or consumer | Generated models import; an old consumer parses a payload with an extra field, an unknown enum value and a new prefix; changing a schema without regenerating fails CI |
| 1.3 | Config and storage | Settings module, structured logging, async Postgres engine + Alembic setup (no revision until the first table), MinIO bucket bootstrap, Redis client, `/health` API endpoint, `mprocs.yaml` + `just dev` | `just infra-up` + `/health` reports all three services healthy |
| 1.4 | Bus and worker runtime | Redis Streams publish/consume with consumer groups, retries, dead-letter stream; shared worker runner; structured logging | A test worker consumes, fails, retries and dead-letters messages as expected |
| 1.5 | Replay format | Replay folder format (manifest, audio chunks, frames); tool to convert a local video file into a replay set; deterministic synthetic set for tests. Chat log and expectations join the format in 3.1 and 3.5 | A local `.mp4` becomes a valid replay set |
| 1.6 | FileReplayCapture | Shared segment publisher; one-shot replay command that plays a set as `MediaSegment`s at 1× or faster under its own `stream_id`; uploads media to MinIO | Replaying a set produces ordered segments on the bus with media in storage |

---

## M2 — Server capture, speech and the first timeline
**Demo:** paste a live YouTube link; a timeline of moments builds up in the database and API.

| # | Phase | Build | Done when |
|---|---|---|---|
| 2.1 | Stream registry | Resolve YouTube/Twitch/HLS URLs to canonical `stream_id`; `streams` table; `POST /streams`, `GET /streams/{id}` | Different URL forms of the same stream map to one `stream_id` |
| 2.2 | ServerCapture | yt-dlp / streamlink → ffmpeg segmenter worker; `capture_sessions`; heartbeats; per-platform kill switch | A live YouTube and a live Twitch stream produce segments; kill switch stops capture |
| 2.3 | Live recorder ∥ | Save any live capture as a replay set (for the test corpus) | A 30-minute live capture replays identically |
| 2.4 | Model layer v0 | Role interface (`generate`, `generate_structured`, `see`, `transcribe`, `embed`); Anthropic + Ollama adapters; role config with fallbacks; per-call logging (tokens, cost, latency) | Same call works against cloud and local by changing config; calls are logged with cost |
| 2.5 | Speech-to-text worker | `stt` role adapters: mlx-whisper (local), Groq (hosted); `transcript_chunks` table with `stream_time` | A replay produces an aligned transcript faster than real time |
| 2.6 | Minute notes | Fast-tier minute summaries stored in `summaries` (level = minute) | Each minute of a replay has a short, accurate note |
| 2.7 | Moments v0 | Fuser turns transcript + notes into `moments`; `GET /streams/{id}/timeline` | A replay produces a sensible timeline through the API |

---

## M3 — Chat and the hype meter
**Demo:** a hype graph that rises at the right moments on real replays.

| # | Phase | Build | Done when |
|---|---|---|---|
| 3.1 | YouTube chat | Official Live Chat API (`streamList`) source → per-window stats in `chat_windows`; chat saved into replay sets | Live YouTube chat produces stats every window |
| 3.2 | Twitch chat ∥ | Official Twitch chat source → `chat_windows` | Live Twitch chat produces stats every window |
| 3.3 | Audio and scene signals ∥ | Audio energy per segment; ffmpeg scene-change detection (frames flagged `scene_change`) | Energy curve and scene changes stored for a replay |
| 3.4 | Hype meter v0 | Combine chat, audio, speech and moment density into `hype_points` (0–100, per ~10s, relative to the stream's baseline) | Hype peaks line up with known big moments in 3+ replays |
| 3.5 | Eval harness v0 | Labeled expectations format; runner reporting moment hits/misses, timing error and hype-peak alignment | One command scores a replay set against its labels |


Design and slices: [RFC 0002](rfcs/0002-m3-chat-hype.md). Twitch chat follows YouTube chat rather than running beside it, since it reuses the chat process YouTube chat builds; the fix for fuser extends (#24) joins M3 before the hype meter; where real replay media lives for CI moves to 4.8.

---

## M4 — Triggers and alerts
**Demo:** a plain-English trigger fires a Telegram alert at the right moment, with a deep link.

| # | Phase | Build | Done when |
|---|---|---|---|
| 4.1 | Users and follows | `users`, `follows`, `triggers` tables; API auth (JWT verification); follow/unfollow endpoints | An authenticated user can follow a stream |
| 4.2 | Trigger compiler | Strong-tier call turning plain English into keywords/patterns, a verifier question, type and cooldown | 20 sample triggers compile into sensible rules |
| 4.3 | Evaluation cascade | Prefilter → fast-tier verifier → strong-tier confirmation; confidence thresholds | Triggers fire on the right windows in replays |
| 4.4 | Dedupe and alerts | Dedupe, cooldowns, one-shot vs. repeating; `alerts` table; deep links (`stream_time` → platform URL) | One real event produces exactly one alert with a working deep link |
| 4.5 | Automatic and hype alerts | Key-moment alerts for users with no triggers; "Should I tune in?" on hype spikes, with cooldowns | Replays produce a handful of well-timed automatic alerts, not a flood |
| 4.6 | Telegram bot | Link account, follow a stream by link, receive alerts, 👍/👎 feedback stored in `feedback` | Full flow works from Telegram on a live stream |
| 4.7 | Web push ∥ | VAPID keys, subscription storage, delivery worker | A browser receives an alert push |
| 4.8 | Trigger evals | Precision/recall/latency for triggers in the eval runner; synthetic check on every PR; real sets on demand, locally or by a hand-started workflow | An eval run fails when trigger accuracy drops below the set threshold |

Design and slices: [RFC 0003](rfcs/0003-m4-triggers-alerts.md). Telegram creates accounts in M4 (web sign-up is M5); Twitch alerts link to the live channel, with VOD links in M7; real evals run on demand rather than per PR or nightly; the work is tracked as thirteen sub-issues, with the trigger cascade, alerting and trigger evals each split in two.

---

## M5 — Companion web app
**Demo:** watch a stream's timeline and hype graph update live in the browser.

| # | Phase | Build | Done when |
|---|---|---|---|
| 5.1 | Web scaffold | pnpm workspace and TypeScript tooling (ESLint, Prettier, Vitest, TypeScript CI job), Next.js app, Tailwind, shadcn/ui, Auth.js (Google + magic link), layout, PWA manifest | Sign in works and the app installs as a PWA |
| 5.2 | Add and follow | Paste a link, see stream status, follow, manage triggers in plain English | A user goes from link to active triggers in under a minute |
| 5.3 | Live timeline | SSE endpoint in the API; timeline view with moment cards and deep links | New moments appear within seconds, no refresh |
| 5.4 | Hype graph | Live hype chart across the whole stream; tap a peak to jump to its moments | Graph updates live and links to moments |
| 5.5 | Notification settings | Web push opt-in, Telegram linking from the web app, per-stream alert settings | Users control which alerts go where |

Design and slices: [RFC 0004](rfcs/0004-m5-companion-web-app.md). Accounts stay in the API (Auth.js uses a custom adapter over internal endpoints); the browser calls the API directly with 10-minute tokens; reads now need a token; 👍/👎 on moment cards joins M5; the work is tracked as fourteen sub-issues, with the API pieces (accounts, stream preview, live events, alert channels, Telegram linking) built apart from the screens that use them.

---

## M6 — Browser extension and source handover
**Demo:** switch server capture off mid-stream; the extension takes over and the timeline keeps going.

Design: [RFC 0006](rfcs/0006-m6-browser-extension-handover.md).

| # | Phase | Build | Done when |
|---|---|---|---|
| 6.1 | Extension scaffold | TypeScript contract types (generated, with any runtime validation), WXT (Chrome, Manifest V3), sign-in pairing with the web app, detect stream page, URL and player time | The extension shows the right `stream_id` and time on YouTube and Twitch |
| 6.2 | Tab capture | `tabCapture` + offscreen document; audio re-routed so playback continues; quiet mode (no re-routing, background tab or minimized window); Opus encoding | Audio captured with playback unaffected; in quiet mode, capture keeps going silently from a background tab, with any pausing or quality drop on YouTube and Twitch measured |
| 6.3 | Ingest gateway | Authenticated WebSocket endpoint; extension segments become standard `MediaSegment`s | An extension-captured stream produces a timeline like a server capture |
| 6.4 | Arbitration and failover | One primary source per stream, standby heartbeats, promotion on silence, hand-back to the server, gaps marked on the timeline | Killing the capture worker hands over to the extension within 20 s, and the server takes back after 2 steady minutes |
| 6.5 | Trust and limits | Per-user and per-stream rate limits; loudness check against the server; demote sources that disagree | Fake or mismatched uploads are rejected or demoted |

---

## M7 — Full experience, hardening and beta
**Demo:** the complete v1 experience, running on a server, with real beta users.

| # | Phase | Build | Done when |
|---|---|---|---|
| 7.1 | Vision | `vision` role on frames → `frame_notes`, merged into moments (on-screen text, who's on screen) | Slides and on-screen text show up in moments |
| 7.2 | Layered memory | Segment summaries (~10 min), on top of the running story designed in [RFC 0005](rfcs/0005-stream-understanding.md) | Summaries stay accurate over a 3-hour replay |
| 7.3 | "What did I miss?" | Catch-ups for any range, in the API, web app and Telegram (`/missed 20m`) | Catch-ups return in ~1–2 seconds and match the timeline |
| 7.4 | Ask anything | Embeddings (pgvector) over transcript and moments; answers with timestamp citations | Answers cite correct timestamps on a labeled question set |
| 7.5 | Recaps | Post-stream recap: summary, top moments, searchable transcript page | Every ended stream gets a recap page and alert |
| 7.6 | Scheduled streams ∥ | Follow an upcoming stream; capture starts automatically when it goes live | A scheduled YouTube stream is picked up within ~1 minute of going live |
| 7.7 | Production deploy | VPS with Docker Compose, Cloudflare DNS + R2, Sentry, backups, data-retention jobs | Stakeout runs on the server and survives a restart |
| 7.8 | Beta | Invite testers, cost dashboard per stream-hour, feedback review loop | 20+ testers using it on real streams; feedback flowing into evals |

---

## After v1

See [ROADMAP.md](ROADMAP.md) for everything that comes next.
