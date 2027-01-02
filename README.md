# Stakeout

**Paste a live link. Walk away. We'll watch it for you.**

[![CI](https://github.com/Obycodez55/stakeout/actions/workflows/ci.yml/badge.svg)](https://github.com/Obycodez55/stakeout/actions/workflows/ci.yml)

Stakeout watches live streams (YouTube Live, Twitch, raw HLS, and almost any site through the browser extension) and turns them into a **structured, searchable timeline of moments**. Every moment links back to the exact second it happened in the stream.

The timeline is the product. Alerts, "Should I tune in?" nudges, catch-ups, questions and recaps are all different ways of reading it.

---

## Contents

- [What Stakeout does](#what-stakeout-does)
- [Capabilities](#capabilities)
- [Performance targets](#performance-targets)
- [How it works](#how-it-works)
- [Tech stack](#tech-stack)
- [Getting started](#getting-started)
- [Repository layout](#repository-layout)
- [API](#api)
- [Privacy, retention and terms](#privacy-retention-and-terms)
- [Beyond v1](#beyond-v1)
- [Documentation](#documentation)
- [Contributing](#contributing)

---

## What Stakeout does

Streams are long. The moments people care about are short and unpredictable. Today you either watch the whole thing, miss the moment and hear about it later, or rely on a platform's catch-up feature that only works while you're on that platform.

Stakeout does the watching for you:

1. **You paste a link** to a live stream. Stakeout resolves it to one canonical stream, so every follower shares the same timeline.
2. **It captures the stream** on its servers, or through your browser tab if you choose the extension.
3. **It listens and looks.** Speech becomes timestamped text. Sampled frames are read for on-screen text and who is on screen. Live chat, audio loudness and scene changes are measured.
4. **It builds a moments timeline.** Each moment has a title, a kind, a stream-time range, the evidence behind it and a confidence score.
5. **It tells you what matters.** Plain-English triggers you set, automatic key-moment alerts, and "Should I tune in?" alerts when the stream heats up.
6. **You can jump in any time.** Catch up on any range, ask questions with timestamped answers, or read the recap when the stream ends.

Example of one moment, as it appears in an alert or on the timeline:

```
41:12   Announced the price: $499
        "It's going to be four hundred and ninety-nine dollars"
        Hype 78 · confidence 0.86
        ▶ Watch from 41:12
```

Each stream is processed once and shared by everyone following it, so cost and load do not grow with the number of followers.

**Who it's for:** everyday viewers who follow creators, music, events, launches, podcasts and conferences, and want to know when something important happens without sitting through the whole broadcast.

---

## Capabilities

### 1. Capture: any live source

| Source | How it works | Notes |
|---|---|---|
| **YouTube Live** | Server capture (streamlink, then ffmpeg) | One capture per stream, shared by all followers |
| **Twitch** | Server capture | Same pipeline as YouTube |
| **Raw HLS** | Server capture | Any `.m3u8` URL |
| **Almost any site** | Chrome extension (Manifest V3) | Captures only the tab you choose, behind a visible "being watched" indicator |

- **Watch this for me:** from any stream tab, one click starts capture through the extension. Audio is re-routed so you keep hearing playback.
- **Quiet mode:** the extension can capture silently from a background tab or minimized window. Chrome's capture indicator and Stakeout's indicator stay visible. Quiet means out of your way, never hidden from you or the platform.
- **Failover:** each stream has one primary source. Server capture is preferred when healthy. If it goes silent, the healthiest extension session takes over within seconds, and any gap is marked on the timeline.
- **Per-platform kill switch:** any platform's server capture can be turned off at runtime, and running captures on it stop within seconds, with no release or restart.
- **Scheduled streams:** follow an upcoming stream and capture starts on its own when it goes live.

### 2. Understanding: the moments timeline

- **Speech:** every ~5-second segment is transcribed with timestamps. Transcription runs locally on Apple silicon or through a hosted provider.
- **Moments:** about every 10–20 seconds, a fuser merges recent speech, notes, chat and vision into candidate moments. Each moment carries a `kind` (statement, announcement, appearance, reaction, scene and more), a title, detail, evidence (transcript quotes, frame references, chat stats), a confidence score, and a start and end `stream_time`. A moment that runs over several windows is extended, not duplicated.
- **Vision:** frames are sampled every ~20 seconds, plus at scene changes. The vision model reads on-screen text (slides, scores, prices) and notes who or what is on screen.
- **Layered memory:** a short note for each minute, a summary for every ~10 minutes, and a rolling stream summary. Long streams stay accurate without re-reading hours of transcript.
- **Audio energy:** loudness is measured for every second of audio, so crowd noise, music and shouting stand out against the stream's own baseline.

### 3. Hype meter

A 0–100 score for every 10 seconds of the stream, shown as a live graph.

| Signal | What it measures |
|---|---|
| Chat rate | Messages per second |
| Chat burst | Sudden repetition of a word or emote, against that word's own history |
| Audio energy | Loudness against the stream's own baseline |
| Moment density | How many moments overlap the window |
| Speech intensity | Words per second (pace) |

- Each signal is scored against the stream's own previous 20 minutes, so a loud stream does not read as hype and one spike does not move the baseline.
- A signal that is unavailable (chat disabled, a capture gap) is dropped and the rest are re-weighted. It is never counted as zero, so a chat outage does not look like a lull.
- Rough reading: an ordinary window scores about 12, 50 is a clear lift, and 90+ is a spike worth tuning in for.
- A sharp rise above baseline sends a **"Should I tune in?"** alert, with cooldowns so it does not flood you.
- Tap any peak on the graph to jump to the moments behind it.

### 4. Triggers and alerts

**Plain-English triggers.** Write what you want to hear about in your own words, for example *"tell me when they reveal the price"* or *"tell me when my project comes up."* Stakeout compiles each one into:

- keywords and patterns for cheap prefiltering,
- a precise yes/no question for verification,
- a type (one-shot or repeating).

**Evaluation cascade.** Each transcript window passes through three stages, and most stop early:

1. **Prefilter** (no model): keyword match and hype threshold.
2. **Fast verifier**: "does this evidence satisfy the trigger?" with a confidence and a one-line reason.
3. **Strong confirmation**: only when the verifier is unsure or close to the threshold.

**Automatic key-moment alerts** for anyone who sets no triggers: high-confidence, high-hype moments, kept to a handful per stream rather than a flood.

**Lifecycle alerts:** stream started, and stream ended (with the recap).

**Dedupe:** one real event produces exactly one alert. Repeating triggers alert again only for something new.

**What an alert contains:** a title, one line of context, the quote or on-screen text as evidence, the stream time, a deep link to that second (for example YouTube's `?t=` or the Twitch DVR position), and 👍 / 👎 buttons.

### 5. Catch up, ask and recap

- **"What did I miss?"** Catch-up for any time range, such as the last 20 minutes or the whole first hour. It reads from the right memory layer, so it answers in about a second and matches the timeline.
- **Ask anything.** Ask a question about the stream and get an answer with timestamp citations. Every cited time is a deep link. Answers come from the transcript and moments, retrieved with semantic search.
- **Recap.** When a stream ends, you get a recap page: a summary, the top moments, and a searchable transcript. You also get a recap alert.

### 6. Where you read and get alerted

- **Companion web app (PWA).** Installable on your phone or desktop. Shows the live timeline, updated over Server-Sent Events with no refresh, the hype graph, moment cards with deep links, the catch-up slider, the ask box, trigger management, the recap page and notification settings.
- **Web push.** Alerts delivered to your browser or home screen through VAPID web push.
- **Telegram bot.** Link your account, follow streams by link, receive alerts, give 👍 / 👎 feedback and request catch-ups with `/missed 20m`.

### 7. Accounts, feedback and control

- **Sign-in:** Google or magic link through Auth.js. The API verifies JWTs.
- **Follows and triggers:** follow any stream, manage triggers in plain English, and set per-stream alert channels.
- **Feedback loop:** 👍 / 👎 on alerts and moments is stored and turned into labeled cases for the evaluation set, so the system measurably improves with use.
- **Your data:** you can delete your data. Raw media is kept for about 7 days. Transcripts and moments are kept for the life of the stream plus a set period (see [Privacy](#privacy-retention-and-terms)).

### 8. Measured, not guessed

Stakeout is built around replays. Every change to a prompt, model, threshold or weight is checked against recorded streams before it ships.

- **Replay sets.** A replay set is a recorded stream (audio, frames and chat) with hand-written labels, such as "price revealed at 00:41:12". Media is git-ignored and never redistributed. Only the manifest and labels are committed.
- **Record live streams.** Any live capture session can be saved as a replay set, so the test corpus grows from real streams.
- **Realistic playback.** The eval runner plays a set through the real pipeline, at realtime by default, so it sees the same late-arriving signals users do.
- **Scored results:** moment recall and precision, timing error (median and p90), duplicate moments, hype-peak recall and precision, trigger precision and recall, false-alert rate, end-to-end latency and cost per stream-hour.
- **Regression gates in CI:** a short replay set runs on every pull request and the full set runs nightly. CI fails when a metric drops below its threshold.
- **Full call log.** Every model call records its role, provider, model, prompt version, tokens, cost, latency and outcome. Cost per stream-hour is one query, not an estimate.

### 9. Provider-agnostic model layer

Code never calls a model provider directly. It asks for a **role**, and configuration maps each role to a provider and model, with fallbacks.

| Role | Job | Starting models |
|---|---|---|
| `notes` | Minute notes | Fast tier (Claude Haiku 5.5, or a Groq-hosted open model) |
| `fuser` | Moments from transcript windows | Fast tier |
| `verifier` | Trigger yes/no checks | Fast tier |
| `vision` | Read frames | Claude Haiku 5.5, Gemini Flash-class, or a small OpenAI model |
| `compiler` | Plain-English trigger to rules | Strong tier (Claude Sonnet 5.5, or equivalents) |
| `summarizer` | Segment and stream summaries, recaps | Strong tier |
| `qa` | Ask-anything answers with citations | Strong tier |
| `stt` | Speech-to-text | Local Whisper, Groq Whisper, Deepgram or OpenAI |
| `embed` | Embeddings for search | OpenAI, Voyage or a local embedding model |

- **Two profiles.** `local` runs every role on your own machine (Ollama and MLX) for $0 model cost during development. `cloud` runs hosted providers in production.
- **Swapping a model is a config change**, backed by the eval numbers for that role.

---

## Performance targets

These are the targets Stakeout is designed and tested against. The eval harness measures them on replays. The results of each run are the source of truth, not this table.

| Metric | Target | Where it comes from |
|---|---|---|
| Moment to **trigger alert** (p90) | Under ~20 s | Capture ~5 s, speech 2–4 s, prefilter ~1 s, verifier 1–2 s, strong confirmation 3–5 s (only some alerts), delivery ~1 s |
| Moment to **timeline or automatic alert** (p90) | Under ~30 s | Capture and speech as above, plus up to a 15 s fuser window and one fast-tier call |
| Chat hype point | ~40 s after its 10 s window ends | Scored once the inputs arrive, so a point is never rewritten |
| **"What did I miss?"** catch-up | ~1–2 s | Reads from summary layers, not raw transcript |
| **Scheduled stream pickup** | Within ~1 min of going live | Capture starts on its own once a followed scheduled stream goes live |
| Summary accuracy | Holds over a 3-hour replay | Layered memory, checked in the eval set |
| **Cost per stream-hour**, cloud profile | ~$0.30–1.00, shared by all followers | Fast tier ~$0.05–0.10, strong tier ~$0.20–0.40, speech $0 self-hosted or ~$0.45 hosted |
| Cost per stream-hour, local profile | $0 model cost | Limited by your machine's memory and speed |
| YouTube chat quota | ~1,800 units per stream-hour | Default 10,000 units a day covers ~5.5 stream-hours a day; a quota increase is requested before beta |
| Hype graph history | Up to ~5.5 hours per request | Server caps one request at 2,000 points |
| Trigger quality | Precision, recall and timing error reported per run | CI fails when a metric drops below its threshold |

---

## How it works

```
                ┌──────────────── Capture (pluggable) ────────────────┐
 link ─────────►│ ServerCapture   ExtensionCapture   FileReplayCapture │
                └───────────────────────┬─────────────────────────────┘
                                        │ MediaSegment (audio ~5 s + frames)
 YouTube / Twitch chat ───────► Chat ───┤
                                        ▼
                              ┌──────── Perception ─────────┐
                              │ Speech (STT)                 │
                              │ Vision (frames → text)       │
                              │ Chat stats (rate, emotes)    │
                              │ Audio energy                 │
                              └─────────────┬────────────────┘
                                            ▼
                              ┌──────── Understanding ──────┐
                              │ Moments timeline             │
                              │ Layered memory               │
                              │ Hype meter                   │
                              └─────────────┬────────────────┘
                                            ▼
                              ┌──────── Triggers ───────────┐
                              │ Prefilter → verifier → strong│
                              │ New-or-same, limits          │
                              └─────────────┬────────────────┘
                                            ▼
                    Delivery: web app (SSE) · web push · Telegram
```

- **Stages talk only through contracts and a bus.** Each stage is an independent worker that can be scaled, restarted or rewritten on its own. The bus is Redis Streams, keyed by stream.
- **One segment format for every source.** A replay, a server capture and an extension upload all produce the same `MediaSegment`, so nothing downstream knows where a segment came from.
- **`stream_time` is the clock.** Every perception output, moment and alert is stamped with seconds from the start of the stream. Wall-clock time is metadata only, so deep links are correct whatever the source.
- **Safe to run twice.** Every message has a deterministic ID, and every worker checks state before it writes or sends. A redelivered message after a crash or deploy never produces a duplicate alert.
- **Storage:** Postgres 16 with pgvector for relational data and semantic search, object storage for short-lived media (MinIO locally, Cloudflare R2 in production).

The design, in full, is in [docs/DESIGN.md](docs/DESIGN.md). The reasons behind key decisions are in [docs/adr/](docs/adr/).

---

## Tech stack

| Area | Choice |
|---|---|
| Pipeline and API | Python 3.12, FastAPI, asyncio workers |
| Web app | Next.js (App Router), TypeScript, Tailwind, shadcn/ui, PWA |
| Browser extension | WXT (Manifest V3), TypeScript, Chrome first |
| Media | ffmpeg, yt-dlp, streamlink |
| Speech-to-text | mlx-whisper or faster-whisper locally; Groq Whisper, Deepgram or OpenAI hosted |
| Models | Anthropic, OpenAI, Groq, Google and local models (Ollama, MLX) behind one interface |
| Contracts | JSON Schema, with generated Pydantic and TypeScript types |
| Bus and cache | Redis Streams |
| Database | Postgres 16, pgvector, SQLAlchemy 2, Alembic |
| Object storage | MinIO (local), Cloudflare R2 (production) |
| Notifications | Telegram Bot API (aiogram), Web Push (VAPID) |
| Auth | Auth.js (Google and magic link), JWTs verified by the API |
| Local infrastructure | Docker Compose for Postgres, Redis and MinIO; our services run natively under mprocs |
| Monorepo tooling | uv (Python workspace), pnpm (JS workspaces), `just` for commands |
| Quality | Ruff, mypy, import-linter, pytest, Vitest, Playwright, GitHub Actions |
| Observability | Sentry for errors, structured logs, latency and cost per stage |
| Hosting (v1) | One VPS running Docker Compose, Cloudflare for DNS and R2 |

---

## Getting started

Stakeout is a monorepo. The Python services are in a uv workspace, and the web app and extension are in a pnpm workspace.

**Prerequisites:** Docker, Python 3.12, [uv](https://docs.astral.sh/uv/), [just](https://just.systems), [mprocs](https://github.com/pvolok/mprocs), ffmpeg, streamlink and yt-dlp. Node.js 24 and pnpm are needed for the web app and extension; `corepack enable` provides the pinned pnpm.

### Run it locally

```bash
uv sync                  # Python packages
pnpm install             # web app packages
cp .env.example .env      # fill in the keys you use; never commit .env
just infra-up            # Postgres, Redis and MinIO in Docker
just db-upgrade          # apply migrations
just dev                 # API, every worker and the web app, under mprocs
```

The API listens on `http://127.0.0.1:8000`. Check it with `curl localhost:8000/health`. The web app is at `http://localhost:3000`.

To sign in to the web app, set `AUTH_SECRET` and `AUTH__JWT_SECRET` in `.env`. Sign-in emails land in Mailpit at `http://localhost:8025`.

### Connect the browser extension

With `just dev` running:

```bash
just build-extension
```

In Chrome, open `chrome://extensions`, turn on **Developer mode**, choose **Load unpacked** and pick `apps/extension/.output/chrome-mv3`. Click the Stakeout icon, then **Connect**, and confirm on the page that opens. **Settings** in the web app lists connected browsers and disconnects them.

The extension is built for `http://localhost:3000` and `http://localhost:8000`. For other addresses, set `AUTH_URL` and `NEXT_PUBLIC_API_URL` and build it again. Its id is the same on every machine, fixed by the public key in `apps/extension/wxt.config.ts`.

### Follow a live stream

Paste the link into the web app, or use the API. In the API, following a stream needs a signed-in user. Set `AUTH__JWT_SECRET` (at least 32 bytes) in `.env` and restart `just dev`. Then create a user and a token, which lasts an hour:

```bash
USER_ID=$(docker compose -f infra/docker-compose.yml exec -T postgres \
  psql -U stakeout -Atqc "INSERT INTO users (id) VALUES (gen_random_uuid()) RETURNING id")
TOKEN=$(just token "$USER_ID")
```

Follow the stream with that token:

```bash
curl -X POST localhost:8000/v1/streams \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.youtube.com/watch?v=VIDEO_ID"}'
```

Several URL forms for the same stream resolve to one `stream_id`, so followers share one timeline.

### Create triggers and get alerts

Triggers use the same token. To receive alerts, also set in `.env`:

- `TELEGRAM__BOT_TOKEN`, from [@BotFather](https://t.me/BotFather), for the Telegram bot.
- `TELEGRAM__BOT_USERNAME`, the bot's username without the @, for connecting Telegram to a web account.
- The `PUSH__VAPID_` settings, for web push. `just vapid-keys` prints a key pair. Turn alerts on for a browser under Settings in the web app.

The `bot` pane exits if the Telegram token or the secret is missing, and `delivery` exits if neither Telegram nor push is set up.

### Try it without a live stream

Replay a deterministic synthetic set through the whole pipeline:

```bash
just replay-synth        # build the synthetic set (git-ignored media)
just replay _synthetic   # play it at realtime pace, onto the bus
```

### Other commands

| Command | What it does |
|---|---|
| `just lint` | Ruff, mypy and import-linter, plus the web app's lint, format and type checks |
| `just fmt` | Auto-fix and format |
| `just test` | Unit and integration tests (Testcontainers for Postgres, Redis and MinIO) |
| `just test-unit` | Unit tests only, no containers |
| `just test-contract` | Contract tests against real platform APIs (nightly) |
| `just build-extension` | Build the Chrome extension into `apps/extension/.output` |
| `just web-e2e` | Browser tests; run `just web-e2e-install` once first |
| `just gen-api-client` | Regenerate the web app's API types after an API change |
| `just gen-contracts` | Regenerate Python models and TypeScript types from `packages/contracts` |
| `just replay-build <video> <name>` | Turn a local video file into a replay set |
| `just replay-record <stream-id> <name>` | Save a live capture session as a replay set |
| `just eval <set>` | Replay a set through the pipeline and score it against its labels |
| `just capture-switch <platform\|browser> on\|off\|clear` | Turn server capture for a platform, or all browser capture, on or off at runtime |
| `just bus-tail <stream>` | Follow one stream's bus messages |

### Configuration

Settings come from environment variables, and `.env.example` shows every one.

- **Models:** `MODELS__PROFILE` (`local` or `cloud`) and per-role overrides such as `MODELS__ROLES__NOTES`.
- **Providers:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GROQ_API_KEY`, `GOOGLE_API_KEY`, `DEEPGRAM_API_KEY`.
- **Chat:** `YOUTUBE_API_KEY` (read-only public chat).
- **Auth:** `AUTH__JWT_SECRET`, and for the web app `AUTH_SECRET`, `AUTH_GOOGLE_ID` and `AUTH_GOOGLE_SECRET`.
- **Delivery:** `TELEGRAM__BOT_TOKEN`, `TELEGRAM__BOT_USERNAME`, `PUSH__VAPID_PUBLIC_KEY`, `PUSH__VAPID_PRIVATE_KEY`, `PUSH__VAPID_SUBJECT`.
- **Capture:** `CAPTURE__SERVER__<PLATFORM>__ENABLED` sets the default per platform. The runtime switch overrides it.

Keys come only from the environment or a secret manager. None are committed.

---

## Repository layout

```
apps/
  web/                  Next.js companion app (PWA)
  extension/            WXT browser extension (Chrome, then Firefox and Safari)
services/
  api/                  FastAPI: REST, SSE, extension WebSocket ingest
  evals/                Eval runner: plays replay sets, scores them against labels
  shared/               Settings, bus, storage, database, model layer, segment publisher
  workers/
    capture/            Server capture, replay playback, replay build and record
    perception/         Speech, vision, chat, audio energy
    understanding/      Moments fuser, minute notes, memory, hype meter
    triggers/           Trigger compiler, evaluation cascade, dedupe
    delivery/           Telegram, web push
packages/
  contracts/            JSON Schemas, with generated Python and TypeScript types
  testing/              Shared test fixtures and plugins
replays/                Replay manifests and labels (media stays local)
infra/                  Docker Compose and deploy scripts
docs/                   Design, plan, roadmap, conventions, ADRs and RFCs
justfile                Every command: dev, test, lint, replay, eval
mprocs.yaml             Local processes started by `just dev`
```

---

## API

The REST API is served under `/v1`. Every error response has the same shape: a stable `code`, a human-readable `message` and `details`.

| Method | Path | What it does |
|---|---|---|
| `GET` | `/health` | Checks Postgres, Redis and object storage |
| `POST` | `/v1/streams` | Follow a stream by link. Any URL form of the same stream resolves to one canonical stream |
| `GET` | `/v1/streams/{id}` | Stream details and status (scheduled, live or ended) |
| `GET` | `/v1/streams/{id}/timeline` | Moments in a `stream_time` range, each with its deep link and hype score |
| `GET` | `/v1/streams/{id}/hype` | Hype points over a `stream_time` range, at most 2,000 per request |

The rest of v1 is served by the same API, with the routes specified in the API reference as each surface ships:

- **Live updates** over Server-Sent Events for the timeline, hype graph and alerts.
- **Catch-ups** ("What did I miss?") for any range, and **Ask anything**, whose answers cite timestamps.
- **Triggers, follows and alert feedback** (👍 / 👎), and the **recap** of an ended stream.
- **Extension ingest** over an authenticated, rate-limited WebSocket.

Every request except `/health` needs an authenticated user (JWT from Auth.js).

---

## Privacy, retention and terms

- **No stream media is redistributed.** Audio and frames are kept briefly, only to be processed. Stakeout shows text, timestamps and deep links, never clips.
- **Retention:** raw media about 7 days. Transcripts and moments for the life of the stream plus a set period. Users can delete their data.
- **Chat privacy:** chat is read from official APIs. Usernames are never stored. Authors are hashed in memory to count unique viewers.
- **The extension only captures the tab you choose**, with a visible indicator, and only while you keep it on.
- **Server capture** of YouTube and Twitch runs under each platform's terms. Each platform can be switched off at runtime, and extension capture and creator partnerships are the routes for public launch.
- **Rate limits** apply per user and per stream.
- **Secrets** come from the environment or a secret manager and are never committed.

---

## Beyond v1

The full plan is in [docs/ROADMAP.md](docs/ROADMAP.md). The main steps after v1:

**v1.x: harden after beta.** Tune trigger accuracy from feedback and grow the replay set. Add a cost-per-stream-hour dashboard. Identify speakers by name, not just "Speaker 2". Ship a Firefox extension. Add sample streams and trigger suggestions to onboarding. Set free-tier limits.

**v2: mobile and reach.** A native mobile app (Expo) with native push, lock-screen and home-screen widgets showing what's on now, WhatsApp delivery including group chats, shareable moment cards for WhatsApp, X and Instagram, voice-note recaps, alert tone modes (neutral, hype, funny), spoiler mode, low-data mode, and multilingual transcription, summaries and alerts.

**v3: more sources.** Server capture for Kick, X live and Facebook Live. Extension coverage for TikTok Live and Instagram Live. Audio-only live (Spaces-style rooms, radio, live podcasts). A Safari extension. Scheduled watching of a whole channel. **Meetings:** a visible Stakeout bot that joins Zoom, Google Meet or Teams calls and feeds the same timeline, triggers and catch-ups, with consent handling.

**v4: event templates and data fusion.** Each event type gets its own state, moments and default alerts, with a generic template as fallback. The football template comes first: live-score data for goals, cards and VAR, "should I tune in?" from chances and crowd noise, team and player follows, fantasy football ("your captain scored") and matchday recaps. Then basketball, combat sports and esports, concerts and festivals, product launches and keynotes, debates and government sessions, and earnings calls.

**v5: social.** Follow with friends, reactions on moments, shared watch parties with shared triggers, public moment pages to link to, and trending moments.

**v6: creators, partners and business.** Opt-in creator partnerships with official access and a "Follow on Stakeout" button. A creator dashboard showing a stream's hype curve and what viewers asked for. A public API and webhooks. Brand-mention alerts across live streams. Clips where rights holders allow it.

**Monetization (alongside v2–v6):** a premium tier with more stream-hours, triggers and voice recaps, sponsored templates clearly labeled, and business plans for the API.

**Infrastructure, when real load calls for it:** a Go ingest gateway and capture workers, GPU workers or hosted speech at scale, horizontal worker scaling, multi-region deployment for lower alert latency, and personalized importance learned from each user's feedback.

**Ideas under consideration:** a desktop menu-bar app, a smart-TV companion, calendar integration, one-page highlight reels for a whole stream, live captions for viewers on platforms without good ones, and SMS alerts for people without smartphones.

---

## Documentation

- [Design doc](docs/DESIGN.md): what v1 is, how it works, budgets and the data model
- [Roadmap](docs/ROADMAP.md): everything after v1
- [AI engineering](docs/AI_ENGINEERING.md): model layer, prompting, tools, retrieval, evals and cost
- [Local models](docs/LOCAL_MODELS.md): running every role on a development machine for $0
- [Conventions](docs/CONVENTIONS.md): code, contracts, testing and CI standards
- [How we work](docs/HOW_WE_WORK.md): issues, branches, pull requests and reviews
- [Architecture decisions](docs/adr/): one record per decision with real alternatives

---

## Contributing

Work is tracked in [GitHub Issues](https://github.com/Obycodez55/stakeout/issues) and the Stakeout project board. Every issue has one `area:` label and one `type:` label. Branches carry the issue number, and pull requests say `` `Fixes #123` `` to close their issue.

- A feature whose design isn't settled in [docs/DESIGN.md](docs/DESIGN.md) starts with an RFC in `docs/rfcs/`, reviewed before any code.
- A change that alters a decision gets an ADR. Anything else doesn't.
- No change merges without its replay evals passing, and every stage runs end to end against a replay set and at least one real live stream before it is called done.
- Contracts only ever change additively, and every migration keeps the version already running working.

See [docs/HOW_WE_WORK.md](docs/HOW_WE_WORK.md) and [docs/CONVENTIONS.md](docs/CONVENTIONS.md) before opening a pull request.
