# RFC 0001: Server capture, speech and the first timeline

> **Status:** Accepted · **Date:** 2026-12-08 · **Milestone:** M2 · **Features:** Server capture (#10), Model layer (#11), Speech to text (#12), Moments timeline (#13)

## Problem

M1 moves recorded video through the system as segments. M2 makes Stakeout watch a real stream: paste a live YouTube link and a timeline of moments builds up in the database and the API. That needs four things that don't exist yet:

- a way to turn a link into one canonical stream and capture it on the server;
- the provider-agnostic model layer ([ADR-0002](../adr/0002-provider-agnostic-models.md));
- speech to text for every segment;
- minute notes and a fuser that turns transcript into moments.

**For:** viewers (the first real timeline) and the people building Stakeout (real recorded streams for evals, and a measured cost per stream-hour).

**Out of scope:** chat and the hype meter (M3), triggers and alerts (M4), the web app and live SSE (M5), the extension, arbitration and gap marking (M6), vision, embeddings, layered summaries above minute notes, scheduled streams (M7), speaker labels (backlog), authentication (M4).

---

## 1. Streams and the registry (#10)

### Every stream has a row

Every stream, replays included, has a `streams` row. Every table about a stream has a real foreign key to it, so the timeline API reads replays and live streams the same way. The replay command registers its run's stream (platform `replay`) and capture session.

| Column | Notes |
|---|---|
| `id` | UUIDv7 primary key; the identifier in every API path |
| `stream_id` | canonical id (`yt:<videoId>`, `twitch:<channel>/<broadcastId>`, `hls:<hash>`, `replay:<set>:<run>`), unique |
| `platform`, `url`, `title` | from the resolver |
| `broadcast_started_at` | from platform metadata; null when unknown or older than 12 h (24/7 streams); set at registration and never replaced by a later resolve |
| `origin_stream_id`, `start_offset` | replays recorded from a live stream (§4) |
| `status` | `live`, `ended`, `error`, `capture_disabled` (an open set in code) |
| `created_at`, `updated_at` | |

`stream_id` contains `:` and `/`, which is why paths use the UUID. Bus messages keep carrying `stream_id`; workers look up the `id` once per stream and cache it.

### Resolution happens in the request

`POST /v1/streams {url}` resolves the link before it answers:

1. Parse what can be parsed offline: `youtube.com/watch?v=X`, `youtu.be/X`, `youtube.com/live/X`, `m.youtube.com/...` → `yt:X`; an `.m3u8` URL → `hls:<sha256 of the normalized URL, first 16 hex>`.
2. One metadata lookup (yt-dlp `--dump-json`, nothing downloaded) gets the canonical id for channel URLs (`/@handle/live`, `/channel/UC…/live`) and Twitch (`twitch.tv/<channel>` → current broadcast id), plus title, live status and broadcast start. About 1–3 s.

The resolver is one `resolve(url)` per platform in `stakeout_shared.platforms`; the API never calls yt-dlp directly. Responses:

| Case | Response |
|---|---|
| New live stream | `201` with the stream; publishes `CaptureRequested` |
| Already registered and capturing | `200` with the existing stream |
| Registered but not capturing, still live | `200`; publishes `CaptureRequested` |
| Not live | `409 STREAM_NOT_LIVE` (following scheduled streams is M7) |
| Platform's kill switch off | `503 CAPTURE_DISABLED` |
| Unrecognized URL | `422 STREAM_URL_UNSUPPORTED` |

`GET /v1/streams/{id}` returns the stream plus `capture: {state, capture_id, last_heartbeat_at}`, where `state` is `capturing`, `stalled` (heartbeat older than 30 s) or `none`. Errors use the global shape in [CONVENTIONS.md](../CONVENTIONS.md#api-when-it-lands). The M2 API is unauthenticated and local only; auth arrives with users in M4.

**Alternatives.** *Parse only and let capture resolve:* fast and offline, but channel and Twitch URLs can't produce a canonical id up front (one stream, two rows), and "not live" surfaces late as a capture failure. *`stream_id` as primary key and path parameter:* no lookup in workers, but URL-encoded paths and text foreign keys everywhere, against the UUIDv7 convention. *No rows for replays:* simpler replays, no integrity, and a special case in the timeline API.

---

## 2. Server capture (#10)

### Starting a capture

The API publishes `CaptureRequested` (`stream_id`, resolved media URL, `broadcast_started_at`) on `stakeout.capture.requested`, with a per-request message id. The capture worker consumes it on the shared runtime and starts a pipeline only when the stream has no active session. A partial unique index on `capture_sessions (stream_id) WHERE ended_at IS NULL` guarantees one capture per stream. The worker acks once the session row exists and the pipeline has started.

*Alternative:* the capture worker polls `streams` for live streams without a session. It recovers crashes for free, but adds seconds of delay and makes the database the channel between two stages.

### One worker, one pipeline per stream

One capture worker process runs one asyncio task per active stream. Each task owns a subprocess pipeline: streamlink (YouTube, Twitch, HLS) piped into ffmpeg; yt-dlp only resolves YouTube metadata. The heavy media work is in those subprocesses; Python reads pipes, cuts chunks and calls the M1 segment publisher. Exactly one capture worker runs in v1.

*Alternative:* a supervisor starting a Python process per stream. Better isolation and per-stream memory, but a process manager and an IPC channel for heartbeats and the kill switch, for isolation the subprocess boundary already mostly gives.

*Alternative for YouTube:* yt-dlp as the source. YouTube live streams now offer only split audio and video, and yt-dlp merges them to stdout through ffmpeg's HLS reader, which fetches playlists uncompressed. A one-hour DVR playlist is 0.9–4.4 MB uncompressed (30 KB gzipped) and is reloaded every segment, so on a 10 Mbit/s link a stream with 1 s segments arrived at 0.44× real time and took 21 s to start, against streamlink's 1.0× and 3 s.

### `capture_sessions`

| Column | Notes |
|---|---|
| `id` | the `capture_id`: UUIDv7 for live sessions; the run id for replay sessions |
| `stream_id` | foreign key to `streams.id` |
| `source` | `server`, `file` (open set; `extension` in M6) |
| `started_at`, `ended_at`, `ended_reason` | `ended_reason`: `stream_ended`, `pipeline_error`, `worker_lost`, `kill_switch`, `replay_done`, `no_followers` |
| `stream_time_offset` | §2 below |
| `last_heartbeat_at`, `last_seq` | updated every 10 s |
| `tool_versions` | yt-dlp, streamlink, ffmpeg versions (JSON) |

### Pipeline output

- **Audio:** ffmpeg writes 16 kHz mono `s16le` to a pipe; Python cuts exact 80,000-sample chunks, the same rule as the replay builder, so `stream_time = offset + seq × 5.0` with no drift. Chunks are `pcm_s16le` WAV.
- **Frames:** a second ffmpeg output writes one JPEG every 20 s of `stream_time` (the first keyframe after each boundary; only keyframes are decoded, about a tenth of the CPU of decoding every frame), longest side 1280 px, `reason = "scheduled"`, attached to the segment whose range contains it. Scene-change frames on live capture arrive in M3 with the audio and scene signals work.
- **Object keys:** `live/<streams.id>/<capture_id>/audio/<seq>.wav` and `live/<streams.id>/<capture_id>/frames/<stream_time_ms>.jpg`. Replays keep `replay/<set>/<run>`.

*Alternatives for frames:* audio only (strictly incremental, but every live recording made in M2 and M3 is useless for vision and scene evals, and a live stream can't be captured again); full replay-builder parity with live `scdet` (real work that M3 owns).

### `stream_time` when joining mid-broadcast

`stream_time_offset` = wall clock when the first audio sample is read − `broadcast_started_at`, worked out once per session. It ignores the delay behind the live edge and streamlink's startup burst of buffered media, so `stream_time` runs ahead of the video; the e2e run measured 20–25 s on one real link, and deep links lead by 30 s to cover it (§7). A start older than 12 h is treated as unknown, which keeps 24/7 streams from getting a `stream_time` of years. The bound applies only when the stream is registered: once a stream has a start on record, later resolves (a resume, a restart, a repeated `POST`) never replace it, and the capture worker uses the stored value, so a real 13 h broadcast that restarts keeps a continuous `stream_time`. When the start is unknown (24/7 streams, raw HLS), the offset is the first sample's wall clock minus the `started_at` of the stream's earliest server capture session, so `stream_time` keeps increasing across restarts and sessions of one stream never overlap. Replays use offset 0.

*Alternatives:* HLS `EXT-X-PROGRAM-DATE-TIME` tags (more accurate, but hard to surface from the media pipe and not always present; the upgrade if the measured error matters); offset 0 for everything (deep links wrong for every stream joined late).

### Restarts and recovery

The bus can't bring back a capture that died after its request was acked, so the worker does:

- **Pipeline dies:** end the session (`pipeline_error`) and start a new one after a backoff of 2 s, 5 s, 15 s, 30 s. After 5 sessions die within 10 minutes, mark the stream `error`. If the platform reports the broadcast ended, mark it `ended`.
- **Worker starts:** sessions with no `ended_at` and a heartbeat older than 30 s are ended (`worker_lost`), and new sessions start for streams still `live` that someone follows.

Every restart is a new session: fresh `capture_id`, `seq` from 0, offset worked out again from the same anchor, so sessions of one stream never overlap in `stream_time`. The uncaptured stretch is simply missing from `stream_time`; gap marking comes with failover in M6.

*Alternatives:* keep the session and continue `seq` (breaks `stream_time = offset + seq × 5.0` across the gap); no recovery (every deploy kills every capture).

### Dedupe key

Consumers dedupe segments on (`stream_id`, `capture_id`, `seq`), the message id the segment publisher already builds. After a restart the new session's `seq` 0 is a different key. *Alternative:* (`stream_id`, `stream_time`), a recomputed float that two sessions could nearly share.

### Ending a capture

Capture and replay playback publish `CaptureEnded` (`stream_id`, `capture_id`, `last_seq`, `reason`) on `stakeout.capture.ended` when a session ends, with message id `<stream_id>:<capture_id>:ended`. Minute notes and the fuser flush on it (§6, §7); stream lifecycle events in M4 build on it.

### Kill switch

- **Defaults** in settings: `CAPTURE__SERVER__YOUTUBE__ENABLED`, `CAPTURE__SERVER__TWITCH__ENABLED`, `CAPTURE__SERVER__HLS__ENABLED`, all `true`.
- **Override** in a Redis hash, `stakeout:capture:switches` (`youtube=off`), which wins over the defaults; set with `just capture-switch <platform> off|on|clear`. A flushed Redis falls back to the defaults.
- **Effect:** the capture worker reads it on every heartbeat. Running captures on a disabled platform stop within ~10 s; their sessions end with `kill_switch` and the stream becomes `capture_disabled`, so it can resume. The API returns `503 CAPTURE_DISABLED` for new requests.

*Alternatives:* settings only (one source of truth, but "instantly" becomes "after restarting the worker and the API"); a database table (durable, but a database read per heartbeat for what Redis already does).

---

## 3. Speech to text (#12)

- **Worker:** a perception worker (`stakeout_perception`) consumes `stakeout.capture.segment` with several chunks in flight, at most one per stream, so each stream's chunks are transcribed in order and the previous-chunk prompt holds. Measured on a busy M1 Pro, mlx-whisper takes ~1.9 s per 5 s chunk with speech plus ~1 s of handling; overlapping that handling across streams lets one Mac keep up with about 2–3 talk-heavy streams locally, since mlx calls still share one GPU. Groq is network-bound and scales with the in-flight limit. Silent chunks skip the model.
- **Over capacity:** when transcription can't keep up, the backlog grows and every chunk is still transcribed in order; the worker logs `stt.lagging` with the lag in seconds. More streams than a machine handles locally run on the cloud profile.
- **One call per segment** through the `stt` role, with the last ~200 characters of the previous chunk in the same session as the decoding prompt (`initial_prompt` for mlx-whisper, `prompt` for Groq). If the previous chunk isn't transcribed yet, the call goes without context and never waits. Words cut at chunk boundaries are accepted and measured by the replay eval; overlapping audio is the fix if it shows.
- **Silence and hallucinations:** Whisper turbo writes text over silence and noise ("you", "Thank you.") and reports `no_speech_prob` near 0 while doing it, so its own signals can't catch it. The worker runs Silero VAD (its ONNX model on onnxruntime, ~20 ms per chunk) before the model call; a chunk with under 0.5 s of speech is stored with empty text and `has_speech = false`, with no model call and no prompt for the next chunk. On recorded live audio this removed all 359 hallucinated chunks of an ambient feed and kept 104 of 109 spoken chunks of a commentated one. Adapters still request per-segment detail and drop Whisper segments with `no_speech_prob > 0.6` and `avg_logprob < -1.0`, or `compression_ratio > 2.4`.
- **No speaker labels** and no `speaker` column in M2 (a backlog issue under #12).

`transcript_chunks`: `id`, `stream_id` (foreign key), `capture_id` (foreign key to `capture_sessions`), `seq`, `stream_time_start`, `stream_time_end`, `text`, `has_speech`, `language`, `model_call_id` (foreign key), `created_at`; unique on (`stream_id`, `capture_id`, `seq`).

The handler inserts with `ON CONFLICT DO NOTHING`, then publishes `TranscriptChunk` (the same fields minus database ids) on `stakeout.perception.transcript` with id `<stream_id>:<capture_id>:<seq>:transcript`. On a redelivery the row exists, so it re-publishes the stored row without a model call.

*Alternatives:* several worker processes (a Whisper copy per process fighting for one GPU, and a stream's chunks out of order); batching streams into one mlx call (not cleanly supported); dropping stale chunks when behind (holes in the timeline); overlapping windows (fixes boundary words, but needs word timestamps from every provider and ~40% more audio); 30 s windows (best accuracy, breaks the latency budget); energy VAD (ambient feeds are as loud as speech); Whisper's own signals alone (confident hallucinations pass); the `silero-vad` package (requires torch); a known-phrase filter ("thanks for watching") on top of VAD (left for the replay eval to justify); pyannote diarization (heavy, and cross-chunk speaker identity is its own design problem); a thin `TranscriptReady` event (a database read per segment for every consumer).

---

## 4. Live recorder (#10)

`just replay-record <stream-uuid> <set-name> [--capture-id …]` is a one-shot export. It reads one capture session's `MediaSegment`s from bus history (`XRANGE` on `stakeout.capture.segment`, filtered by `stream_id` and `capture_id`, ordered by `seq`), downloads each chunk and frame from storage, and writes a normal replay set with the M1 format.

- One set holds one capture session (the format assumes contiguous chunks); the default is the stream's longest session.
- The set's `stream_time` starts at 0. Provenance records the origin URL, `origin_stream_id`, `start_offset` (the first segment's live `stream_time`) and the session's tool versions.
- Replay deep links use `origin_stream_id` + `start_offset` + `stream_time`.
- It must run within the bus retention window (48 h) and before media expires.

*Alternatives:* record while capturing (no retention limit, but a flag carried from the API through `CaptureRequested`, server capture only, and disk work in the capture loop); a long-running recorder worker (a process for a job run by hand).

---

## 5. Model layer v0 (#11)

### Interface

M2 builds `generate`, `generate_structured` and `transcribe`, the three methods with callers (minute notes, the fuser, STT). `see` and `embed` arrive with vision and Q&A in M7, as additive methods on the same role config, call log and fallback path:

```python
async def see(role, prompt, images: list[bytes], schema: type[M] | None = None, stream_id=None) -> ...
async def embed(role, texts: list[str], stream_id=None) -> list[list[float]]
```

### Where it lives

`stakeout_shared.models`, with each provider SDK as an optional extra of `stakeout-shared`: `[anthropic]`, `[ollama]`, `[groq]`, `[mlx]`. `[mlx]` carries the marker `sys_platform == 'darwin' and platform_machine == 'arm64'` so CI on Linux still installs. Each worker pulls only the extras its roles use; adapters import their SDK lazily, and a role configured for a provider whose extra isn't installed fails at startup, naming the extra.

*Alternative:* a separate `stakeout-models` package. A cleaner boundary, but it means changing the import rules, CLAUDE.md and CONVENTIONS for a split that can still happen later by changing one import path.

### Roles

Roles name a job, not a tier. M2 wires three:

| Role | Job | Local | Cloud |
|---|---|---|---|
| `stt` | Speech to text per segment | `mlx:whisper-large-v3-turbo` | `groq:whisper-large-v3-turbo`, then mlx |
| `notes` | Minute notes | `ollama:qwen3-vl:4b-instruct` | Haiku-class fast tier, then a Groq model |
| `fuser` | Moments from transcript windows | `ollama:qwen3-vl:4b-instruct` | Haiku-class fast tier, then a Groq model |

`verifier` keeps trigger yes/no checks and is configured when M4 wires it. `notes` and `fuser` start on the same model as the fast tier, so the split costs nothing; it lets the eval choose a model per job and lets `model_calls` show each job's cost.

### Config

A committed `stakeout_shared/models/models.toml`:

```toml
[profiles.local]
notes = ["ollama:qwen3-vl:4b-instruct"]
fuser = ["ollama:qwen3-vl:4b-instruct"]
stt   = ["mlx:whisper-large-v3-turbo"]

[profiles.cloud]
notes = ["anthropic:claude-haiku-5-5", "groq:<model>"]
fuser = ["anthropic:claude-haiku-5-5", "groq:<model>"]
stt   = ["groq:whisper-large-v3-turbo", "mlx:whisper-large-v3-turbo"]

[roles.notes]
timeout_seconds = 15

[roles.fuser]
timeout_seconds = 30

[prices."anthropic:claude-haiku-5-5"]
input_per_mtok = …          # from the provider's pricing page
output_per_mtok = …
cached_input_per_mtok = …
```

- `MODELS__PROFILE` picks the profile; the default is `local`, so development costs $0.
- `MODELS__ROLES__<ROLE>="provider:model,provider:model"` overrides one role, for evals.
- Prices sit in the same file; STT is priced per audio minute. A model with no price logs `cost_usd = null` and a warning rather than an invented number. Real prices are filled in by the slice from the providers' pages.
- Only roles that M2 wires appear.

*Alternative:* environment variables only (no committed record of what local and cloud mean, and nowhere for prices).

### Fallbacks

- Adapters set the SDK's `max_retries=0`, so a role's `timeout_seconds` really bounds latency.
- A call falls back to the next model on any provider failure: timeout, 429, 5xx or connection error, a structured answer that still fails validation after one retry with the error included ([AI_ENGINEERING.md §6](../AI_ENGINEERING.md)), and 4xx auth or bad-request errors. The last are logged at `error`, so a config problem is noticed, not hidden.
- When every model fails, the call raises `ModelUnavailableError`. Workers don't catch it, so the bus redelivers (up to 5 deliveries) and then dead-letters the message.

*Alternative:* fall back only on transient errors (fails fast on config bugs, but one expired key stops a role for every stream even with a healthy fallback).

### Call log

Every attempt writes a `model_calls` row in its own short transaction and a `model.call` log line with the same fields: `id`, `stream_id` (nullable foreign key), `role`, `provider`, `model`, `prompt_version`, `input_tokens`, `output_tokens`, `cached_input_tokens`, `audio_seconds`, `cost_usd`, `latency_ms`, `outcome` (`ok`, `fallback`, `error`), `error`, `created_at`. A failed log write is logged and never fails the call. Cost per stream-hour is one SQL query. Volume is about 720 STT calls plus 300 others per stream-hour.

*Alternatives:* structlog only (cost becomes log grepping); Langfuse now (another service and a hot-path dependency before anyone needs traces; still an option in M7).

### Prompts

Prompts are files next to the code that uses them, with a `version` in front matter, logged as `<name>@<version>`. Stream content is always delimited and labeled as untrusted, never placed in the system prompt ([AI_ENGINEERING.md §10](../AI_ENGINEERING.md)).

---

## 6. Minute notes (#13)

Minutes are `stream_time` buckets `[60k, 60k+60)` within one capture session. An understanding worker (`stakeout_understanding`) consumes `stakeout.perception.transcript` and `stakeout.capture.ended`.

- **Closing a minute:** STT is sequential and in order, so the first chunk of minute k+1 means minute k is complete. The handler reads minute k's chunks from `transcript_chunks`; if no `summaries` row exists for it, it calls the `notes` role and inserts. The check comes before the model call, so a redelivery costs nothing.
- **The last minute** is flushed on `CaptureEnded`, and also when the chunk whose `seq` equals an ended session's `last_seq` arrives (read from `capture_sessions`), so arrival order doesn't matter; the fuser flushes its partial last window the same way. If the transcript for `last_seq` doesn't exist yet, the handler raises a not-ready error and the bus redelivers it 30 s later (up to 5 tries, then dead-lettered and logged).
- **Silent minutes** (every chunk `has_speech = false`) get no model call and are stored with `text = ""`, `has_speech = false`.

`summaries`: `id`, `stream_id` (foreign key), `capture_id`, `level` (`minute`; segment and stream levels arrive in M7), `range_start`, `range_end`, `text`, `has_speech`, `model_call_id`, `created_at`; unique on (`stream_id`, `capture_id`, `level`, `range_start`), so a restart mid-minute writes its own note.

*Alternative:* flush on a wall-clock timeout (no new contract, but a timer per stream that doesn't survive restarts, wrong for fast replays, and the end-of-stream signal M4 needs would still be missing).

---

## 7. Moments v0 (#13)

### The fuser is off the trigger alert path

Plain-English triggers in M4 read transcript windows directly (prefilter, verifier, confirmation), within the ~20 s p90 budget. The fuser runs alongside, feeding the timeline and the automatic key-moment alerts, with a ~30 s p90 budget from the moment happening to it appearing. Recorded in [ADR-0005](../adr/0005-triggers-read-transcript-windows.md).

### Windows and context

- A window is three consecutive `seq`s in one capture session (`[3k, 3k+2]`, 15 s). The fuser handler (in the understanding worker) runs when the `TranscriptChunk` for `seq = 3k+2` arrives; a partial last window is flushed on `CaptureEnded`. Windows count `seq`, so a fast replay produces the same windows as live.
- Context, most stable first (for prompt caching): stream title and channel; moments from the last ~5 min (id, kind, title, start, end); the latest minute note; ~60 s of earlier transcript as lookback; the new 15 s window, marked as the only new part. Transcript is delimited and labeled untrusted.
- A window whose three chunks are all silent is recorded as run, with no model call.
- About 240 `fuser` calls per stream-hour.

### Actions

The model returns a structured list of actions:

- `create {kind, title, detail, evidence[], confidence, start_seq, end_seq}`
- `extend {moment_id, end_seq, title?, detail?, evidence+[], confidence?}`
- an empty list when nothing happened.

Code enforces:

- `extend` only applies to a moment of this stream that ended within the last 60 s of `stream_time`; anything older is closed, and an `extend` on it is dropped and logged.
- `start_seq` and `end_seq` lie inside the window plus lookback.
- Each evidence quote must appear in the transcript it cites; one that doesn't is dropped. A `create` with no matching quote left is dropped and logged.
- `kind` is an open set; unknown values are kept and logged.

### Safe to run twice

A `fuser_runs` row (`stream_id`, `capture_id`, `window_last_seq`, unique; `model_call_id`; `created_at`) is inserted in the same transaction as the window's moment writes. The handler checks for it before calling the model and skips if it exists; a race loses on the unique constraint and rolls back its moments. Moment ids stay random UUIDv7, since the run row and the moments commit together. Required tests: a redelivered window makes no second model call and no duplicate moments; a replay re-run with the same `--run-id` changes nothing.

### `moments`

`id`, `stream_id` (foreign key), `stream_time_start`, `stream_time_end`, `kind`, `title`, `detail`, `evidence` (JSONB: `{type: "transcript", capture_id, seq, stream_time, quote}`), `confidence` (0–1, uncalibrated until the eval harness calibrates it), `fuser_run_id` (foreign key), `created_at`, `updated_at`. Index on (`stream_id`, `stream_time_start`, `id`).

No `hype` column: once the hype meter exists, a moment's hype is worked out from `hype_points` over its range when read. No moment event on the bus yet; `MomentChanged` arrives with its first consumer (automatic alerts or SSE).

*Alternatives:* create-only with a later merge pass (moments flicker, and merging needs a similarity rule harder than extend); a fuser per segment (3× the calls, too little new speech to name a moment); per minute (moments 60+ s late); deterministic moment ids (unneeded once the run row commits with the moments); a stored `hype` column now (a backfill path later).

### Timeline API

`GET /v1/streams/{id}/timeline?cursor&limit`: ascending by (`stream_time_start`, `id`), opaque cursor, `limit` 1–100 (default 20), `{items, next_cursor}`, `404 STREAM_NOT_FOUND`. Items: `id`, `kind`, `title`, `detail`, `stream_time_start`, `stream_time_end`, `confidence`, `evidence[]`, `deep_link`.

`deep_link` is a pure function in `stakeout_shared`: YouTube `https://www.youtube.com/watch?v=X&t=Ns`; replays use `origin_stream_id` + `start_offset`, or `null` for synthetic and file sets; Twitch and raw HLS are `null` in M2. A stream with no known broadcast start gets the link without `t=`, and a replay whose `start_offset` is null (recorded from such a stream) does too. `t=` starts 30 s before the moment (never below 0): the M2 live run measured `stream_time` running 20–25 s ahead of the video, from the capture's startup burst and the live-edge delay, so a link set at the moment itself opened after it. Anchoring on HLS program date-time is the fix that removes the lead (open questions).

*Alternative:* newest first (suits a live view, but M5 uses SSE for that and a catch-up reads oldest to newest).

---

## Effects on other stages

- **Contracts (new):** `CaptureRequested`, `CaptureEnded`, `TranscriptChunk`, each added with its first producer.
- **Bus streams (new):** `stakeout.capture.requested`, `stakeout.capture.ended`, `stakeout.perception.transcript`.
- **Tables (new):** `streams`, `capture_sessions`, `model_calls`, `transcript_chunks`, `summaries`, `fuser_runs`, `moments`.
- **Workers (new):** capture, perception, understanding, each with an mprocs pane.
- **Settings (new groups):** `capture`, `models`.
- **Latency:** trigger alerts keep ~20 s p90; timeline and automatic alerts ~30 s p90 ([DESIGN.md §13.1](../DESIGN.md)).
- **Cost per stream-hour (cloud profile):** STT ~720 calls (~$0.02–0.05 on Groq), notes 60 calls and fuser ~240 calls on the fast tier, inside the §13.2 estimate. Local profile: $0.
- **M3–M7:** the hype meter reads `moments` but doesn't write them; M4's cascade reads `TranscriptChunk` windows; M6 adds `extension` sessions and gap marking on `capture_sessions`; M7 adds `see`, `embed` and higher summary levels.

## Testing

- **Unit:** URL parsing and canonical ids; resolvers against recorded yt-dlp JSON; chunk cutting and `stream_time`; kill-switch precedence; backoff and give-up; Whisper filtering; minute bucketing; fuser action validation; `deep_link`; cursor encoding.
- **Integration (Testcontainers):** server capture against a local HLS stream generated by ffmpeg and served over local HTTP (no network); dedupe on redelivery for STT, notes and the fuser; `fuser_runs` atomicity; replay re-run idempotency; migrations with `alembic upgrade head` then `alembic check`.
- **Contract (nightly):** real YouTube and Twitch resolution and capture; Anthropic and Groq adapters.
- **End to end:** a replay set and at least one real live YouTube stream through the API.

## Open questions

- Twitch deep links: a timestamp link needs the VOD id, which only exists after the broadcast.
- Live-edge error in `stream_time`: measured at 20–25 s ahead and covered by the deep-link lead for now; anchoring on HLS program date-time removes it.
- Scene-change frames on live capture (M3).
- Timeline gaps when capture restarts (M6).
- Spilling STT over to Groq when the local backlog passes a threshold, once multi-stream data shows it's worth it.

## Slices

Each slice is a sub-issue with its plan "Done when" check ([IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md)).

| | Slice | Feature | Builds | Needs |
|---|---|---|---|---|
| A | Stream registry | #10 | `streams`, `capture_sessions`; resolvers; `POST`/`GET /v1/streams`; global error shape; replays register their stream and session | — |
| B | Model layer v0 | #11 | `stakeout_shared.models`; `models.toml`; Anthropic and Ollama adapters; fallbacks; `model_calls` | A |
| C | Server capture | #10 | `CaptureRequested`, `CaptureEnded`; capture worker; pipeline; sessions, heartbeats, recovery; kill switch; live keys; replays publish `CaptureEnded` | A |
| D | Live recorder | #10 | `just replay-record` | C |
| E | Speech-to-text worker | #12 | mlx and Groq `transcribe` adapters; perception worker; `transcript_chunks`; `TranscriptChunk` | A, B |
| F | Minute notes | #13 | understanding worker; `notes` role; `summaries`; flush on `CaptureEnded` | E, C |
| G | Moments v0 | #13 | fuser; `fuser` role; `fuser_runs`, `moments`; timeline API; `deep_link` | F |

Waves: A alone; then B ∥ C; then E ∥ D; then F; then G. A slice running alone works in the main checkout on `m2-server-capture`; parallel slices each get a worktree. Parallel slices each autogenerate their migration on the feature branch head, and the second to merge is re-chained (`down_revision`) and re-checked with `alembic upgrade head` and `alembic check`.
