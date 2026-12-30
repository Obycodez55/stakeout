# Stakeout — Design Doc

> **Status:** Draft v1 · **Date:** 2026-12-06 · **Scope:** v1 (first public iteration)
>
> *Stakeout: we stake out the stream for you.* "The system" below means Stakeout.

---

## 1. Summary

**Paste a live link. Walk away. We'll watch it for you.**

The system takes a link to a live stream (YouTube, Twitch or any HLS stream), watches it in real time, and turns it into a **structured, searchable timeline of moments**. Users get:

- alerts when things they care about happen (plain-English triggers),
- "Should I tune in?" alerts when the stream gets exciting,
- catch-ups ("What did I miss?"), answers to questions about the stream, and a recap at the end.

Every alert and moment links back to the exact second in the stream.

The core idea: **the timeline is the product.** Alerts, summaries, Q&A and recaps are all different ways of reading it.

---

## 2. Problem and users

**Users:** everyday viewers. Fans of creators, music, events, launches, podcasts, conferences: anyone who wants to follow a long live stream without sitting through all of it.

**Problem:** live streams are long, and the moments people care about are short and unpredictable. Today you either:
- watch the whole thing,
- miss the moment and find out later from social media, or
- rely on platform catch-up features that only work while you're actively watching, inside that one platform.

**What exists (as of Dec 2026):**

| Product | What it does | Gap |
|---|---|---|
| YouTube "Ask" on live streams, AI chat summary | Answers questions based on where you are in the stream | You must be watching; YouTube only |
| Twitch AI recaps (announced at TwitchCon 2026) | Text recap of earlier parts of a broadcast | Catch-up only, no alerts; Twitch only |
| TL;DR, Reka, other clipping tools | Real-time highlight clipping | Built for streamers, not viewers |
| "Live Notification"-type apps | Tell you when a stream starts | Nothing about what happens during it |

**The gap we fill:** watches *while you're away*, *across platforms*, on *your own terms*, and links you back to the exact moment.

---

## 3. Goals and non-goals (v1)

### Goals
1. Accept YouTube Live, Twitch and raw HLS links (server capture), and capture YouTube and Twitch through the browser extension as well.
2. Produce a live moments timeline with timestamps that deep-link into the stream.
3. Plain-English triggers with high accuracy, plus automatic key-moment alerts.
4. A hype meter and "Should I tune in?" alerts.
5. "What did I miss?" for any time range, ask-anything Q&A, and a post-stream recap.
6. Delivery through a live companion web app (PWA), web push and Telegram.
7. End-to-end latency under ~20 seconds (p90) from moment to alert.
8. Each stream processed once, shared by all its followers.
9. A replay harness that measures trigger accuracy and latency on recorded streams.

### Non-goals (v1)
- Native mobile apps (the PWA covers v1).
- WhatsApp delivery (per-message cost and template approval; later).
- External data feeds (sports scores, etc.). Those become **templates** later, not part of the core.
- Social features, monetization, public API.
- Video clip generation and redistribution (copyright risk; we deep-link instead).

---

## 4. Architecture overview

```
                ┌──────────────── Capture (pluggable) ────────────────┐
 link ─────────►│ ServerCapture   ExtensionCapture   FileReplayCapture │
                └───────────────────────┬─────────────────────────────┘
                                        │ MediaSegment (audio ~5s + frames)
 YouTube/Twitch official chat ──► ChatSource ─────────┐
                                        ▼             ▼
                              ┌──────── Perception ────────┐
                              │ Speech (STT + speakers)     │
                              │ Vision (frames → text)      │
                              │ Chat stats (rate, emotes)   │
                              │ Audio energy                │
                              └─────────────┬───────────────┘
                                            ▼
                              ┌──────── Understanding ─────┐
                              │ Moments timeline            │
                              │ Layered memory (min→seg→all)│
                              │ Hype meter                  │
                              └─────────────┬───────────────┘
                                            ▼
                              ┌──────── Trigger engine ────┐
                              │ cheap filters → Haiku → Sonnet│
                              │ new-or-same, limits, confidence│
                              └─────────────┬───────────────┘
                                            ▼
                      Delivery: companion web app (SSE) · web push · Telegram
```

All stages communicate over **Redis Streams**, keyed by `stream_id`. Each stage is an independent worker that can be scaled or restarted on its own.

---

## 5. Capture layer

### 5.1 The contract

Every capture source emits the same thing:

```
MediaSegment {
  stream_id     // canonical ID: "yt:<videoId>", "twitch:<channel>/<broadcastId>", "hls:<hash>"
  source        // "server" | "extension" | "file"
  capture_id    // which capture session produced it
  seq           // monotonically increasing per capture session
  stream_time   // seconds from stream start (for deep links)
  wall_time     // capture time (UTC)
  audio         // ~5s, 16 kHz mono PCM / Opus
  frames[]      // 0..n JPEG keyframes (scheduled every ~20–30s, plus scene changes)
}
```

Downstream stages never know which source produced a segment. Contracts live in `packages/contracts` as JSON Schema, with Python (Pydantic) and TypeScript types generated from them.

Every source publishes through one **segment publisher** in `services/shared` (`stakeout_shared.segments`): it uploads the audio and frames to deterministic object keys, builds the `MediaSegment` and publishes it with a deterministic message id (`<stream_id>:<capture_id>:<seq>`). A source only produces chunks and calls it, so keys, ids and dedupe are identical whether a segment came from a replay, server capture or the extension ingest gateway, and republishing the same `seq` is harmless. Consumers dedupe on (`stream_id`, `capture_id`, `seq`): a restarted capture is a new session whose `seq` starts again at 0.

Segment media: audio is cut into exact 5.0 s chunks by sample count (80,000 samples at 16 kHz mono), so `stream_time = offset + seq × 5.0` with no drift; the last chunk may be shorter. Frames are JPEG, longest side 1280 px; a frame belongs to the segment whose `[stream_time, stream_time + duration)` contains it. All stored audio is `pcm_s16le` in WAV; the extension uploads Opus, which the API decodes before publishing.

### 5.2 Sources

**ServerCapture**
- One capture pipeline per active stream, all run by one capture worker: `streamlink` (YouTube, Twitch, HLS) → `ffmpeg` → segments. A dead pipeline or a restarted worker starts a new capture session ([RFC 0001](rfcs/0001-m2-server-capture-speech-timeline.md)).
- Shared by every user following that stream.
- **Per-platform kill switch:** defaults in settings (`CAPTURE__SERVER__YOUTUBE__ENABLED`), overridden at runtime in Redis (`just capture-switch youtube off`), so a risky platform can be turned off within seconds without a release or restart. Running captures on it stop and new ones are refused.

**ExtensionCapture** (Chrome first, Manifest V3)
- The user clicks "Watch this for me" on a stream tab.
- `chrome.tabCapture` plus an offscreen document captures the tab's audio. It is re-routed so the user still hears playback, and encoded to Opus. Frames come with vision, because tab capture sees the whole page. Details in [RFC 0006](rfcs/0006-m6-browser-extension-handover.md).
- **Quiet mode** (the user's choice): audio isn't re-routed, so the user hears nothing while capture continues, and the stream can sit in a background tab or minimized window. Chrome's capture indicator and our "being watched" indicator stay visible. Quiet means out of the user's way, never hidden from the user or disguised from the platform.
- A content script reads the canonical stream URL and player position (for `stream_time`).
- While the server is watching, the extension is on standby: it keeps the last 60 s in memory and sends heartbeats, but uploads no audio.
- Segments go to the backend over an authenticated WebSocket.
- A clear "being watched" indicator; only the chosen tab is ever captured.

**FileReplayCapture**
- Replays a recorded stream in real time or faster.
- Powers the replay harness and local development.
- A one-shot command (`just replay <set>`) and a library function, not a long-running worker; the eval runner calls the same function.
- `--pace realtime` (default: one segment per 5 s of wall time) or `--pace fast` (no wait between segments, bounded only by upload time).
- Each run publishes under its own `stream_id`, `replay:<set-name>:<run-id>`, with `source = "file"` and `capture_id` = the run id. Replays never share a timeline with live data or with each other; `--run-id` re-runs into an existing one on purpose.

**Replay sets**
- A folder `replays/<set-name>/` with a committed `manifest.json` and git-ignored `media/` (`audio/<seq>.wav` with `seq` zero-padded to six digits so files sort in order, `frames/<stream_time_ms>.jpg`). The repo holds only the manifest; media is never committed or redistributed.
- The manifest records: integer `format_version`; name and duration; audio codec, sample rate, chunk length and count; a frames index (`stream_time`, `reason`); a sha256 per media file; provenance (origin URL or file, start/end offsets, `origin_stream_id` when it came from a live stream, ffmpeg, yt-dlp and streamlink versions); build parameters (scheduled frame interval, plus scene threshold and minimum frame gap for sets built from a file). Readers ignore unknown fields and refuse a newer `format_version` than they know.
- Built once by `just replay-build`: decode to 16 kHz mono, chunk by sample count, a scheduled frame every 20 s of `stream_time`, scene-change frames from ffmpeg `scdet` (threshold 0.3) kept at least 2 s apart, and a scheduled frame dropped when a scene frame lies within 2 s of it. Playback only reads, uploads and publishes; it never runs ffmpeg.
- Anyone can rebuild a set from its provenance; a sha256 mismatch on rebuild is a warning, not a failure, since labels are keyed by relative `stream_time`. Playback warns on changed media and refuses only when a file is missing.
- Deep links for a replay use `origin_stream_id`, the set's `start_offset` and `stream_time` when present. `just replay-record <stream-uuid> <set-name>` turns one live capture session (the longest unless `--capture-id` names one) into a replay set, from bus history and stored media, so it must run within bus retention; the set's `stream_time` starts at 0 and `start_offset` is the session's first live `stream_time`.
- `just replay-synth` generates a deterministic synthetic set (fixed ffmpeg `lavfi` tone and test patterns, with scene cuts) into a git-ignored path, for tests and CI. Tests assert on structure, never on media hashes.
- A set may carry its chat log (`media/chat.jsonl`, git-ignored, with an optional manifest `chat` field) and committed hand labels (`labels.json`); playback publishes the chat a whole 10 s window at a time ([RFC 0002](rfcs/0002-m3-chat-hype.md)).

### 5.3 Arbitration (several sources, one stream)

- A link resolves to one `stream_id`, so all users share one timeline.
- **One primary source per stream,** chosen by a separate arbiter process ([ADR-0009](adr/0009-a-separate-arbiter-chooses-the-capture-source.md)). Server capture is preferred when it's enabled and healthy; extensions on the same stream send heartbeats only.
- **Failover:** if the primary sends nothing for 15 s, or server capture is switched off, a standby takes over from where the sound ended. The server takes back after 2 steady minutes. Coverage gaps of 10 s or more are marked on the timeline. Details in [RFC 0006](rfcs/0006-m6-browser-extension-handover.md).
- **Timestamps** always use `stream_time`, so deep links are right regardless of source.
- **Trust:** extension uploads need an authenticated user, are rate-limited, and are checked by comparing their loudness, second by second, with the server's. Sources that don't match are demoted, and ones that can't be checked are labelled on the stream page.

### 5.4 Chat (separate from capture)

- **YouTube:** official Live Chat API (`liveChatMessages.streamList`, server streaming), falling back to polling `liveChatMessages.list` when streaming keeps failing.
- **Twitch:** official chat over anonymous IRC (read-only, no token).
- Always runs server-side, in both capture modes: a chat process in the perception package, one task per stream, started by the stream's capture sessions whatever their source.
- Produces per-window stats (message rate, top emotes and tokens, a sample of messages with no author names) for 10 s `stream_time` windows in `chat_windows`. Bursts are worked out by the hype meter against the stream's baseline. Details in [RFC 0002](rfcs/0002-m3-chat-hype.md).

---

## 6. Perception

| Signal | How | Output |
|---|---|---|
| Speech | `stt` role in the model layer (§11.1): local `mlx-whisper`/`faster-whisper` in dev; hosted (Groq Whisper, Deepgram, OpenAI) as adapters | Timestamped transcript chunks (speaker labels later) |
| Vision | `vision` role in the model layer: a fast multimodal model on sampled frames | On-screen text, scene description, who/what is on screen |
| Scene change | ffmpeg scene detection / frame diff | Extra frames at visual changes |
| Audio energy | RMS/loudness over each segment | Energy curve (crowd noise, music, shouting) |
| Chat | Chat stats from §5.4 | Rate, emotes, bursts, sample messages |

Every perception output is stored with `stream_id` and `stream_time`.

---

## 7. Understanding

### 7.1 Moments timeline
Every ~10–20 seconds, a **fuser** merges recent perception outputs into candidate moments:

```
Moment {
  id, stream_id, stream_time_start, stream_time_end,
  kind        // "statement" | "announcement" | "appearance" | "reaction" | "scene" | ...
  title       // "Announced the release date: March 3"
  detail
  evidence[]  // transcript quotes, frame refs, chat stats
  confidence  // 0..1, uncalibrated until the eval harness calibrates it
}
```

### 7.2 Layered memory
- **Minute notes** (fast tier): a short summary of each minute.
- **Segment summaries** (strong tier): every ~10 minutes, built from the minute notes.
- **Stream summary** (strong tier): rolling, built from the segment summaries.

"What did I miss?" for any range picks the right layer, so it answers in about a second instead of re-reading hours of transcript.

### 7.3 Hype meter
A 0–100 score per ~10-second window, combining (with weights tuned on replays):
- chat rate relative to the stream's own baseline,
- emote and keyword bursts,
- audio energy relative to baseline,
- speech intensity (pace),
- moment density.

Each signal is a robust z-score against the stream's previous 20 minutes. Chat rate counts different people, not messages, takes the higher of that comparison and one with the last minute when enough people are chatting, counts a slow chat over 60 s, and is left out with chat bursts when almost nobody has chatted ([RFC 0005](rfcs/0005-stream-understanding.md) §3). An unavailable signal is dropped rather than counted as zero, and the weighted sum is mapped onto 0–100 ([RFC 0002](rfcs/0002-m3-chat-hype.md) §4). Scene changes aren't a hype signal.

A sharp rise above baseline triggers "Should I tune in?" (with cooldowns).

---

## 8. Trigger engine

### 8.1 Trigger types
- **Plain-English** user triggers: "tell me when they reveal the price".
- **Automatic** key moments: high-confidence, high-hype moments, for users who set nothing.
- **Hype** triggers: "Should I tune in?"
- **Lifecycle:** stream started, stream ended (with recap).

### 8.2 Compilation
When a user creates a trigger, a strong-tier call compiles it into:
- keywords/synonyms and patterns for cheap prefiltering (transcript, on-screen text, chat),
- a precise yes/no question for the verifier,
- the trigger's type (one-shot or repeating).

### 8.3 Evaluation cascade (per transcript window)

Plain-English triggers read transcript windows directly, not moments; the fuser is off this path ([ADR-0005](adr/0005-triggers-read-transcript-windows.md)).

1. **Prefilter** (no model): keyword/pattern match and hype threshold. Most windows stop here. Every 30 s all word-based triggers go through anyway, for events nobody names.
2. **Fast-tier verifier:** "Does this evidence satisfy the trigger? Answer yes/no/unsure with a confidence and a one-line reason."
3. **Strong-tier confirmation** only when the result is unsure or close to the threshold.
4. **New or the same:** the verifier and confirmer see the trigger's alerts from the last 30 minutes (at most 10) and say whether this is a different result, a next stage or another instance, or the same event again ([ADR-0008](adr/0008-the-model-decides-what-is-new.md)). For 300 s after an alert both have to say it is new, and the trigger is judged at most once every 30 s; a match in between is judged at the next check, while its words can still be read, or when the capture ends.
5. **Conversations:** for mention and excitement triggers, one conversation is one event. It lasts until 120 s of stream time pass without the subject: a "yes" from the verifier or the confirmer for a mention, or an "unsure" of at least 0.5 that calls it not new, hype at the trigger's level for excitement. Code measures this from saved verdicts and hype points. While it is open, only a different point alerts, both models have to say it is new, and the 30 s spacing still applies. A mention also stays silent for 60 s after its last alert, because the next sentence of one explanation can pass for a different point. After it ends, a mention's subject alerts again whatever the models say about new. An excitement trigger goes back to step 4, so a replay or recap the models call the same event stays silent.
6. **Limits:** code drops a second alert from one trigger within 15 s, and saves quietly past 3 notifications per trigger in 5 minutes or 20 per person per stream in an hour. A one-time trigger's alert always notifies, because no later one can ([RFC 0005](rfcs/0005-stream-understanding.md) §1–§2).

When a stream ends, its triggers stay active until its queued speech is checked, for at most 30 minutes. Anything still unchecked then is logged.

### 8.4 Alert payload
Title, one-line context, a quote or on-screen text as evidence, stream time, a deep link (e.g. YouTube `?t=` / DVR position), and 👍/👎 buttons for feedback.

---

## 9. Delivery and the companion app

- **Companion web app (Next.js PWA):** live timeline (via SSE, one bus reader per API process, [ADR-0007](adr/0007-one-bus-reader-per-api-process-for-live-events.md)), hype graph over the whole stream, moment cards with deep links, "What did I miss?" slider, ask-anything box with timestamped answers, trigger management, and a recap page after the stream.
- **Web push** (VAPID) for alerts.
- **Telegram bot:** connect your account, follow streams, receive alerts, 👍/👎 feedback, `/missed 20m` catch-ups.
- **Feedback** from every channel feeds the evaluation dataset.

---

## 10. Data model (Postgres)

| Table | Purpose |
|---|---|
| `users` | Accounts: Telegram identity and web email |
| `auth_identities` | Sign-in identities per user (Google) |
| `auth_verification_tokens` | Magic-link tokens, single use |
| `telegram_link_codes` | One-time codes linking Telegram to a web account |
| `streams` | Canonical `stream_id`, platform, URL, title, status (scheduled/live/ended) |
| `capture_sessions` | Source type, owner (for extension), health, primary/standby |
| `segments` | Segment metadata (audio and frames live in object storage) |
| `transcript_chunks` | Text, `stream_time`, speech flag, embedding (pgvector) |
| `frame_notes` | Vision output per frame |
| `chat_windows` | Chat stats per 10 s window |
| `audio_energy` | Loudness per second of each segment |
| `moments` | The timeline (§7.1), with embedding |
| `summaries` | Layered memory: level (minute/segment/stream), range, text |
| `fuser_runs` | One row per fused transcript window, so a redelivered window is never fused twice |
| `model_calls` | Every model call: role, provider, model, tokens, cost, latency, outcome |
| `hype_points` | Hype score time series |
| `follows` | User ↔ stream, with alert kinds and channels |
| `triggers` | User triggers + compiled form |
| `trigger_evaluations` | Cascade decisions per transcript chunk, so a redelivered chunk is never re-evaluated |
| `alerts` | Fired alerts, latency |
| `alert_deliveries` | Delivery status per alert, channel and target |
| `push_subscriptions` | Web push endpoints per user |
| `feedback` | 👍/👎 on alerts and moments |

Media (audio chunks, frames) goes to S3-compatible object storage with short retention (e.g. 7 days), except replay recordings, which are kept for testing.

---

## 11. Tech stack

| Area | Choice | Why |
|---|---|---|
| Pipeline and API | **Python 3.12**, **FastAPI**, `asyncio` workers | Best ecosystem for media, STT and the Anthropic SDK |
| Python tooling | **uv** workspace, Ruff, mypy, pytest | Fast, modern, simple |
| Web app | **Next.js** (App Router) + **TypeScript**, Tailwind, shadcn/ui, Framer Motion | Polished UI fast; PWA support |
| Charts | uPlot | Small canvas chart built for live time series |
| Browser extension | **WXT** (Manifest V3) + TypeScript | Modern extension framework with hot reload |
| JS tooling | **pnpm** workspaces | Monorepo for web, extension, generated types |
| Monorepo commands | **`just`** (root `justfile`) over the uv and pnpm workspaces ([ADR-0004](adr/0004-monorepo-tooling.md)) | One entry point for both languages, no build system to learn |
| Local process orchestration | **mprocs**: API, workers and web app natively, one pane each, started by `just dev` | Fast reloads; native access to the GPU for STT and local models |
| Contracts | JSON Schema → Pydantic + TS types | One source of truth across languages |
| Bus and cache | **Redis Streams** | Simple, fast, also gives pub/sub for live updates |
| Database | **Postgres 16 + pgvector**, SQLAlchemy 2, Alembic | Relational data and semantic search in one place |
| Object storage | MinIO locally, **Cloudflare R2** in production | S3-compatible, no egress fees |
| Media | ffmpeg, yt-dlp, streamlink | Standard tools for capture and segmentation |
| Speech-to-text | **mlx-whisper** (Apple Silicon) / faster-whisper locally; Groq Whisper, Deepgram and OpenAI as hosted adapters | Free during development; pluggable for scale |
| AI models | **Provider-agnostic model layer** (§11.1): Anthropic, OpenAI, Groq, Google and local models behind one interface; each job picks its model by replay evals | No lock-in; best price/quality per job |
| Live updates | SSE (web app), authenticated WebSocket (extension ingest) | Simple and reliable |
| Notifications | Telegram Bot API (aiogram), Web Push (pywebpush) | Free, instant |
| Auth | Auth.js in the web app (Google sign-in + magic link over SMTP: Mailpit locally, Resend in production), minting short-lived JWTs the API verifies ([ADR-0006](adr/0006-web-app-calls-the-api-with-short-lived-tokens.md)) | Minimal custom auth code |
| Local infrastructure | Docker Compose (Postgres, Redis, MinIO, Mailpit) only | Containers for stateful services; our code runs natively |
| Hosting (v1) | One VPS (e.g. Hetzner) running Docker Compose; Cloudflare for DNS and R2; web app on Vercel or the same VPS | Low cost (~$5–20/mo) |
| Observability | Sentry (errors), structured logs, latency metrics per stage | Find and fix problems fast |
| CI | GitHub Actions: lint, type-check, tests, replay regression suite | Every change checked against replays |

### 11.1 Model layer (provider-agnostic)

Code never calls a provider directly. It asks for a **role**, and config maps each role to a provider and model, with fallbacks:

| Role | Job | Needs | Starting candidates |
|---|---|---|---|
| `notes` | Minute notes | Fast, cheap | Same fast-tier model as `verifier` to start |
| `fuser` | Moments from transcript windows | Fast, structured output | Same fast-tier model as `verifier` to start |
| `verifier` | Trigger yes/no checks | Very fast, cheap, structured output | Claude Haiku 5.5, Groq-hosted open models, small OpenAI models |
| `vision` | Read frames | Image input, cheap | Claude Haiku 5.5, Gemini Flash-class, small OpenAI models |
| `confirmer` | Confirm borderline trigger decisions | Strong reasoning, structured output | Claude Sonnet 5.5, OpenAI and Gemini equivalents |
| `compiler` | Turn plain-English triggers into rules | Strong reasoning, structured output | Claude Sonnet 5.5, OpenAI and Gemini equivalents |
| `summarizer` | Segment/stream summaries, recaps | Strong writing, long context | Claude Sonnet 5.5, OpenAI and Gemini equivalents |
| `qa` | Ask-anything answers with timestamps | Strong reasoning, long context, citations | Claude Sonnet 5.5, OpenAI and Gemini equivalents |
| `stt` | Speech-to-text | Low latency, accuracy | Local Whisper, Groq Whisper, Deepgram, OpenAI transcription |
| `embed` | Embeddings for search | Cheap, good retrieval | OpenAI / Voyage / local embedding models |

Design rules:
- **One small internal interface** (`generate`, `generate_structured`, `see`, `transcribe`, `embed`) with one adapter per provider: Anthropic, OpenAI, Groq, Google, Ollama/MLX (local). Each adapter uses that provider's official SDK.
- **Config per role**, e.g. `verifier: [groq:<model>, anthropic:claude-haiku-5-5]`: the first is primary, the rest are fallbacks on errors, rate limits or timeouts.
- **Evals decide, not opinions:** the replay harness (§14) runs every role against candidate models and reports accuracy, latency and cost, so switching a model is a config change backed by numbers.
- **Per-call logging:** provider, model, tokens, cost, latency, outcome. This makes the cost per stream-hour real, not estimated.
- **Local mode:** every role can run on local models (Ollama/MLX), so development can cost $0. Machine limits, memory budget and model picks are in [LOCAL_MODELS.md](LOCAL_MODELS.md).

Prompting patterns, tool use, retrieval, evaluation, safety and how the models improve over time are in [AI_ENGINEERING.md](AI_ENGINEERING.md).

### 11.2 Why Python and not Go (for now)

Go was considered for the capture workers and the extension ingest gateway, where many concurrent connections and long-lived processes are its strength. For v1, everything stays in Python because:
- ffmpeg, yt-dlp and streamlink do the heavy media work, so Go's speed gains would be small;
- one backend language is much faster for a solo builder;
- the STT, model SDKs and evaluation tooling are strongest in Python.

The capture and ingest services only talk through the contracts in `packages/contracts`, so either can be rewritten in Go later without touching the rest. The trigger to do it: the ingest gateway struggling with concurrent extension WebSockets, or capture workers using too much memory per stream.

---

## 12. Repository layout

```
<repo>/
├── apps/
│   ├── web/                # Next.js companion app (PWA)
│   └── extension/          # WXT browser extension
├── services/
│   ├── api/                # FastAPI: REST, SSE, extension WebSocket ingest
│   ├── evals/              # eval runner: plays replay sets, scores them against labels
│   └── workers/
│       ├── capture/        # server capture, arbitration
│       ├── perception/     # STT, vision, chat, audio energy
│       ├── understanding/  # fuser, memory, hype meter
│       ├── triggers/       # compiler, cascade, dedupe
│       └── delivery/       # Telegram, web push
├── packages/
│   └── contracts/          # JSON Schemas + generated Python/TS types
├── replays/                # recorded streams + labeled expectations
├── infra/                  # docker-compose, deploy scripts
├── justfile                # every command: dev, test, lint, gen-contracts, replay
├── mprocs.yaml             # local processes started by `just dev`
├── docs/
│   ├── DESIGN.md
│   └── adr/                # architecture decision records
└── README.md
```

---

## 13. Budgets

### 13.1 Latency (p90)

Trigger alerts (under ~20s from moment to alert):

| Stage | Budget |
|---|---|
| Capture + segmenting | ~5s (segment length) |
| STT | ~2–4s |
| Prefilter | ~1s |
| Fast-tier verifier | ~1–2s |
| Strong-tier confirmation (only some alerts) | ~3–5s |
| Delivery | ~1s |

Timeline and automatic alerts (under ~30s from moment to timeline): capture and STT as above, then up to 15s of fuser window and one fast-tier fuser call. The fuser is off the trigger path ([ADR-0005](adr/0005-triggers-read-transcript-windows.md)).

### 13.2 Cost per stream-hour (estimates, shared by all followers)

| Item | Estimate |
|---|---|
| Fast tier (e.g. Haiku 5.5 or Groq): verifiers, minute notes, vision frames | ~$0.05–0.10 |
| Strong tier (e.g. Sonnet 5.5): compilation, summaries, Q&A, recaps | ~$0.20–0.40 |
| STT | $0 self-hosted / ~$0.45 hosted |
| **Total** | **~$0.30–1.00** |

Free tier: a cap of a few stream-hours per user per week for streams nobody else is following.

**Monthly cash while building:** ~$20–50 (VPS, LLM usage during testing, domain).

---

## 14. Testing and evaluation

- **Replay harness:** recorded streams (audio, frames, chat log) with labeled expectations ("price revealed at 00:41:12", "guest appears at 01:03:40").
- **Metrics per run:** trigger precision and recall, timing error, false-alert rate, end-to-end latency, cost per stream-hour.
- **Regression evals on demand:** every pull request runs the synthetic set with stub models ($0, structure only); real labeled sets run when someone starts them, locally or by a hand-started workflow ([RFC 0003](rfcs/0003-m4-triggers-alerts.md) §9).
- **Live feedback loop:** 👍/👎 from users flows into new labeled cases.
- **Unit and integration tests:** pytest (services), Vitest and Playwright (web app, extension). Every PR runs a full-stack Playwright smoke of the web app with stub models ($0) ([RFC 0004](rfcs/0004-m5-companion-web-app.md)).

---

## 15. Security, privacy and legal

- **Server capture** of YouTube and Twitch is against those platforms' terms. Acceptable for a private beta; for public launch, rely on per-platform kill switches, extension capture, and creator opt-in partnerships.
- **Extension capture** only processes the tab the user chose, with a visible indicator, and only while they keep it on.
- **No redistribution of stream media:** we store short-lived audio/frames for processing and show text, timestamps and deep links, not clips.
- **Data retention:** raw media ~7 days; transcripts and moments for the stream's lifetime plus a set period; users can delete their data.
- **Auth:** all extension uploads and API calls authenticated; rate limits per user and per stream.
- **Secrets** in environment variables / a secret manager; never in the repo.

---

## 16. Build plan (v1, ~13–16 weeks full-time)

The milestones below are broken into 44 small phases (1–3 days each) in **[IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)**.

| # | Milestone | Done when |
|---|---|---|
| 1 | Core: contracts, FileReplayCapture, Redis bus, Postgres, MinIO, Compose | A recorded stream flows through as segments |
| 2 | ServerCapture (YouTube/Twitch/HLS), STT, moments timeline | A real live stream produces a timeline |
| 3 | Chat sources + hype meter | Hype graph tracks real moments on replays |
| 4 | Trigger compiler + cascade + Telegram/web push | A plain-English trigger fires correctly on replays |
| 5 | Companion web app | Live timeline, hype graph, deep links working |
| 6 | Browser extension + arbitration + failover | Stream continues seamlessly when server capture is switched off |
| 7 | Vision, "What did I miss?", Q&A, recap, polish | Full v1 experience; beta with real users |

---

## 17. After v1

The full list of future iterations and features is in **[ROADMAP.md](ROADMAP.md)**. Highlights:

- Native mobile app (Expo).
- More capture adapters (Kick, X live, Facebook) and extension support for Firefox/Safari.
- WhatsApp delivery and group-chat alerts.
- **Event templates** with optional external data: sports (live-score feeds, fantasy), music, launches, debates.
- Shareable moment cards, voice-note recaps, alert tone modes.
- Creator partnerships (opt-in, official access), premium tier.

---

## 18. Open questions

1. Product name and domain.
2. Hosted STT provider for production (Deepgram vs. alternatives) once self-hosting stops scaling.
3. Free-tier limits and what premium unlocks.
4. Data retention periods.
5. Which creators/communities to recruit for the beta.
