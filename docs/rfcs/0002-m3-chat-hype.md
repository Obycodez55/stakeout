# RFC 0002: Chat and the hype meter

> **Status:** Draft · **Date:** 2026-12-09 · **Milestone:** M3 · **Features:** Chat sources (#35), Audio and scene signals (#36), Hype meter (#37), Eval harness (#38)

## Problem

M2 turns a live stream into a timeline of moments from speech alone. M3 adds the signals that say *how exciting* a stretch of stream is, and the first way to measure whether any of it is right:

- live chat from YouTube and Twitch, as per-window stats;
- audio energy per segment, and scene-change frames on live capture;
- a hype meter combining them into a 0–100 score per 10 s;
- an eval harness that scores a replay against hand labels.

**For:** viewers (the hype graph in M5, "Should I tune in?" in M4) and the people building Stakeout (numbers for every model, prompt and weight choice from here on).

**Out of scope:** hype alerts and every other trigger (M4), the hype graph UI (M5), vision on scene frames (M7), real replay media in CI (4.8), EventSub, YouTube OAuth, chat in prompts, a model judge in the eval.

---

## 1. Chat sources (#35)

### Where chat runs

A separate process in the perception package, `stakeout-perception chat`, with its own mprocs pane: one asyncio task per stream, YouTube or Twitch by `streams.platform`. HLS streams have no live chat; replays play their recorded chat (§1.6).

- **Start:** it consumes `stakeout.capture.requested` and `stakeout.capture.ended` on its own consumer group. A stream's chat starts when it has an open capture session of any source; one task per stream however many sessions or requests arrive.
- **Stop:** when the stream has had no open session for 60 s, so a capture restart doesn't drop chat.
- **Recovery:** on startup it opens chat for every stream with a capture session whose `ended_at` is null.
- **Instances:** exactly one chat process runs at a time. Two would each recover every open stream, overwrite each other's raw minute files and each spend the daily YouTube quota, which is held in memory. Running more than one needs a lease per stream first.
- **Kill switch:** doesn't apply. Chat reads official APIs; the switch exists for server capture's terms-of-service risk.

*Alternative:* a second task per stream in the capture worker. Start, stop and recovery for free, but DESIGN §5.4 says chat runs in both capture modes, so M6 extension sessions (no server capture) would need it moved, and a chat bug would share a process with every capture pipeline.

### YouTube

- **Chat id:** `videos.list` → `liveStreamingDetails.activeLiveChatId` (1 quota unit). Auth is an API key, `YOUTUBE_API_KEY`; only public chat is read.
- **Main path:** `liveChatMessages.streamList` (server streaming, 5 units per call), one connection per stream, reconnecting with the last page token whenever it closes. Every call is logged (`chat.youtube.call`, with units). Measured on the first live run: YouTube closes the connection about every 10 s, so `streamList` costs about 1,800 units per stream-hour, the same as polling. Errors retry after 2, 5, 15, 30 s, reset by a good batch.
- **Polling fallback:** when `streamList` fails 3 times within 2 minutes (an error, or a connection that closes in under 30 s before delivering a page, empty or not), the stream switches to `liveChatMessages.list` every `max(pollingIntervalMillis, 10 s)`, about 1,800 units per stream-hour, and stays on it until its capture ends. Switching back and forth would double-count quota for no gain. A failure marks the stream's chat unavailable (`disconnected`) until the next page arrives, so an outage reads as `chat_available = false`, not as a lull.
- **Quota:** the default is 10,000 units a day, reset at midnight Pacific Time. On `quotaExceeded` every YouTube chat stops until the reset, logs `chat.quota_exhausted`, and its windows are `chat_available = false`. Capture and everything else keep running. At ~1,800 units per stream-hour the default quota covers about 5.5 stream-hours a day; that is accepted for M3, and a quota increase is requested before the beta.
- **Dedupe:** by YouTube message id on both paths, so an overlap at the switch never counts a message twice.
- Chat disabled or members-only: `chat_available = false` for the stream's life, and `chat.unavailable` logged with the reason.

*Alternatives:* polling only (≈3,600 units per stream-hour at a 5 s interval, so about 2.7 stream-hours a day on the default quota); `streamList` only (one undocumented quota behaviour away from no YouTube chat).

### Twitch

Anonymous IRC over WebSocket (`wss://irc-ws.chat.twitch.tv`, nick `justinfan<random>`, with the `twitch.tv/tags` capability): read-only, no account, no token, no quota. Tags give the emote ids and positions and a message id. Reconnects back off at 2, 5, 15, 30 s. IRC has no history, so a disconnected stretch is `chat_available = false`.

*Alternative:* EventSub `channel.chat.message`: the API Twitch now steers towards, but it needs an app, a user token with `user:read:chat` and refresh handling, for the same public messages. It becomes a second adapter if Twitch restricts anonymous IRC; nothing downstream changes.

### `stream_time` for chat

`stream_time = platform send timestamp − stream anchor`, where the send timestamp is YouTube `publishedAt` or Twitch `tmi-sent-ts`, and the anchor is the one capture uses: `broadcast_started_at`, else the `started_at` of the stream's earliest server capture session ([RFC 0001](0001-m2-server-capture-speech-timeline.md) §2). One function in `stakeout_shared` computes the anchor for both, so they can't drift. Messages for a stream with no anchor yet are held until its first session gives one.

No lag correction in M3. Viewers see an event a few seconds behind live and type a few seconds after that, so chat lands ~5–20 s after the video moment; capture's `stream_time` already runs 20–25 s ahead of the video. The two errors point the same way at about the same size. The eval measures the real offset between chat peaks and labeled moments; past one hype window (10 s) it becomes a per-platform setting, `CHAT__LAG_SECONDS`. Platform clock skew is ignored.

### `chat_windows`

10 s windows on a fixed `stream_time` grid, `[10k, 10k+10)`: the hype meter's grid.

| Column | Notes |
|---|---|
| `id` | UUIDv7 |
| `stream_id` | foreign key to `streams` |
| `window_start`, `window_end` | |
| `chat_available` | false while disconnected, out of quota, disabled, or lost to a restart |
| `message_count`, `unique_authors`, `emote_count` | |
| `top_emotes` | JSONB, top 10 `{emote, count}`: Twitch emote tags; YouTube custom and Unicode emoji |
| `top_tokens` | JSONB, top 20 `{token, count}`: lowercased, stopwords removed, repeated letters collapsed (`loooool` → `lol`) |
| `sample` | JSONB, up to 10 `{stream_time, text}`; no author names |
| `source` | `youtube`, `twitch`, `replay` (open set) |
| `created_at` | |

Unique on (`stream_id`, `window_start`). `unique_authors` counts author ids hashed in memory for the window; usernames are never written to the database. Bursts aren't stored: they only mean something against the stream's baseline, so the hype meter derives them.

Each window is inserted `ON CONFLICT DO NOTHING` and published as `ChatWindow` (the row minus `id` and `created_at`, with the canonical `stream_id`) on `stakeout.perception.chat`, id `<stream_id>:chat:<window_start>`. A redelivery re-publishes the stored row.

### Closing a live window

- A window closes when the stream's current `stream_time` (now − anchor) passes `window_end + 15 s`, covering the polling fallback's 10 s floor and `streamList` batching. Stats are ready ~25 s after a window starts.
- A message for a closed window is dropped and counted in a per-stream `chat.late_messages` log line every minute. Real numbers there raise the grace.
- Open windows live in memory. After a process or task restart, windows from the last closed one up to the first full window the new task sees, including the partial window it starts in, are written `chat_available = false`. A partial window would look like a lull.
- A connected window with no messages is `message_count = 0`, `chat_available = true`. Silence is data; only a gap is unknown.

### Chat in replay sets

- **Raw messages while live:** the chat process appends each message to object storage as JSONL, one file per stream per minute: `live/<streams.id>/chat/<minute>.jsonl`, lines `{id, stream_time, sent_at, author_hash, text, emotes}`, under media's short retention. Not on the bus: a busy Twitch chat is 100k+ messages per stream-hour.
- **Recorder:** `just replay-record` also fetches the chat files covering the session's `stream_time` span and shifts `stream_time` to start at 0, like the audio.
- **Set format:** `media/chat.jsonl` (git-ignored, never committed) and an optional manifest field `chat: {platform, message_count, sha256}`. Additive, so no `format_version` bump. A set without chat plays with `chat_available = false`.
- **Playback:** once playback passes a 10 s window's end, the replay command publishes `ChatReplayWindow` (`stream_id`, `window_start`, `window_end`, `messages[]`) on `stakeout.chat.replay`, id `<stream_id>:chat:<window_start>`. The chat process consumes it and runs the same stats function as live. A whole window per message is stateless and safe to redeliver, and needs no wall-clock grace, so fast pace works unchanged.
- **Synthetic set:** `just replay-synth` also writes a deterministic chat log: a quiet baseline with bursts at its scene cuts.

---

## 2. Audio and scene signals (#36)

### Audio energy

- **Measure:** RMS in dBFS for each second of a segment (five values per 5 s chunk) and the segment's peak dBFS, floored at −90. Plain numpy on the WAV. Everything downstream is relative to the stream's own baseline, so absolute loudness (LUFS) buys nothing.
- **Where:** a second handler in the perception worker on its own consumer group, `perception-energy`, over `stakeout.capture.segment`, with no per-stream ordering. Sharing the STT handler would make energy wait behind a transcription backlog (129 s in the M2 local run).
- **`audio_energy`:** `id`, `stream_id` (foreign key), `capture_id` (foreign key), `seq`, `stream_time_start`, `rms_db` (array of 5 floats; fewer for a short last chunk), `peak_db`, `created_at`; unique on (`stream_id`, `capture_id`, `seq`), inserted `ON CONFLICT DO NOTHING`.
- **Bus:** `AudioEnergy` on `stakeout.perception.energy`, id `<stream_id>:<capture_id>:<seq>:energy`. A redelivery re-publishes the stored row.

*Alternative:* a field on `TranscriptChunk` (no new contract, but energy as late as STT).

### Scene-change frames on live capture

Live capture decodes only keyframes and picks the first after each 20 s boundary ([RFC 0001](0001-m2-server-capture-speech-timeline.md) §2). The same ffmpeg process now splits its video output: the scheduled branch as today, and a 320 px `scdet` branch on the keyframes. The replay builder's rules apply through the shared `select_frames`: threshold 0.3, scene frames at least 2 s apart, a scheduled frame dropped when a scene frame lies within 2 s of it. Scene frames go on the segment that contains them with `reason = "scene_change"`, a value `MediaSegment` already allows, so no contract changes.

Keyframes are 1–2 s apart on live streams, so `scdet` compares frames that far apart: it sees more change per step and misses cuts shorter than the keyframe gap. The eval compares live scene frames with a rebuilt replay of the same recording, and the threshold is tuned if it's noisy.

Scene changes are not a hype signal in v0; they're for vision in M7.

*Alternative:* decode every frame for `scdet`: exact parity with the builder at about 10× the video-decode CPU per stream.

---

## 3. Fuser extends (#24)

Every moment is one 15 s window today: the M2 e2e run dropped all 49 `extend` actions. A one-minute event becomes four near-duplicate moments, and moment density would count it four times. Fixed in M3 before the hype meter:

- `fuser.action_dropped` logs the rejected `moment_id`, `end_seq` and the reason.
- Moments in the prompt get short per-prompt aliases (`m1`, `m2`, …) instead of UUIDs; code maps them back.
- The prompt states the seqs an `extend` may end on (the window plus lookback).

Done when: on the e2e replay, at least one moment is extended on both profiles. Local near-duplicates and flat confidence (#33) stay with the eval harness, which measures them.

---

## 4. Hype meter v0 (#37)

### Signals

Per 10 s window on the shared grid:

| Signal | Raw value | Starting weight |
|---|---|---|
| Chat rate | messages per second | 0.35 |
| Chat burst | the largest count of any one token or emote in `top_tokens`/`top_emotes`, as a robust z-score against that token's own history in the baseline (a token absent from the baseline counts 0 there) | 0.15 |
| Audio energy | mean of the window's ten per-second RMS dB values | 0.25 |
| Moment density | moments overlapping the window | 0.15 |
| Speech intensity | words per second in the window's transcript chunks | 0.10 |

Speech intensity is pace only: Whisper rarely writes exclamation marks, so they're not counted.

### Score

1. Each signal becomes a robust z-score, `(x − median) / (1.4826 × MAD + ε)`, over the stream's previous 20 minutes (120 windows), clipped to [−3, +6]. Median and MAD keep a stream that's loud throughout from reading as hype, and one spike from moving the baseline. ε is 0.1 for continuous signals and 1 for count signals (chat burst, moment density), whose MAD is often 0: with 0.1, one new word or one moment on a quiet stream would read as z = 10 and clip to +6 on its own.
2. An unavailable signal (`chat_available = false`, no chat on HLS, a gap in capture) is dropped and the remaining weights are rescaled to sum to 1. It never counts as zero. With no signal available, no point is written.
3. `S` = weighted sum; `hype = round(100 × sigmoid((S − 1.5) / 0.75))`. An ordinary window (S ≈ 0) scores ~12, S = 1.5 scores 50, S ≥ 3.5 scores 90+. A real lull can still go below.
4. No points until the stream has 3 minutes (18 windows) of baseline; then the first 3 minutes are backfilled.
5. Weights, window, clip, baseline length and sigmoid constants live in settings (`HYPE__…`). The values above are starting points for the eval to tune.

### When and where

- A hype handler in the understanding worker consumes `ChatWindow`, `AudioEnergy` and `TranscriptChunk`, and reads moments from the database (no moment event is added).
- The point for window w is computed once, when the handler first sees any input with `stream_time ≥ w_end + 30 s`: chat is ready at +15 s, energy almost at once, moments at ~+30 s p90. The clock is `stream_time`. At fast pace chat keeps up with playback but energy, STT and the fuser fall behind, so a fast replay scores hype from chat alone; that is why real-set evals run at realtime pace (§5). A signal not in the database by then counts as missing and logs `hype.signal_late`; with a lagging local STT the point stays on time, just without speech and moments. Open windows are flushed on `CaptureEnded`, unless the stream has another open capture session, which keeps the normal 30 s hold.
- Points land ~40 s after their window ends: fine for a graph. Whether "Should I tune in?" needs faster is M4's question.

### `hype_points`

`id`, `stream_id` (foreign key), `window_start`, `window_end`, `score` (integer 0–100), `components` (JSONB `{signal: {raw, z, weight}}`, so the eval and debugging can see why a peak happened), `created_at`. Unique on (`stream_id`, `window_start`), inserted `ON CONFLICT DO NOTHING`, computed from database reads only, so a redelivery changes nothing.

No `HypePoint` bus contract until its first consumer (M4 or M5).

### API

- `GET /v1/streams/{id}/hype?from&to`: points ascending by `window_start` over a `stream_time` range (default the whole stream, at most 2,000 points ≈ 5.5 h; `422` past that), `{items: [{window_start, window_end, score}]}`, `404 STREAM_NOT_FOUND`.
- Timeline items gain `hype`: the highest score over the moment's range, worked out on read ([RFC 0001](0001-m2-server-capture-speech-timeline.md) §7); `null` when no point covers it. Additive.

*Alternatives:* fixed thresholds on absolute values (every stream has its own normal); mean and standard deviation (one spike inflates the baseline); missing signals as zero (a chat outage reads as a lull); a provisional point updated as late signals arrive (rewrites history under the graph and complicates idempotency for no M3 consumer).

---

## 5. Eval harness v0 (#38)

### Labels

A committed `replays/<set>/labels.json` beside the manifest (labels are ours; no media):

```json
{
  "format_version": 1,
  "exhaustive": false,
  "moments": [
    {"id": "price-reveal", "at": "00:41:12", "tolerance_s": 20,
     "description": "Announces the price: $499", "keywords": ["price", "499"]}
  ],
  "hype_peaks": [{"at": "00:41:20", "tolerance_s": 30, "size": "big"}],
  "quiet": [{"from": "00:10:00", "to": "00:14:00"}]
}
```

Times are `HH:MM:SS` from the set's `stream_time` 0. Readers refuse a newer `format_version` and ignore unknown fields, like the manifest.

### Scoring

- **Moment match:** start within `tolerance_s` of `at` (default 20 s) and any keyword in the moment's title, detail or evidence quotes, case-insensitive. No model judge in v0: keywords are free, deterministic and easy to debug; a judge can be added later as a second matcher.
- **Moment metrics:** recall, timing error (start − `at`, median and p90), duplicates (labels matched by more than one moment, #33). Precision only when `exhaustive` is true; otherwise unmatched moments are listed, not counted wrong.
- **Hype peaks:** local maxima with score ≥ 70, at least 60 s apart. Metrics: peak recall within `tolerance_s` (default 30 s), precision against `hype_peaks`, timing error, and peaks inside a `quiet` range.
- **Also reported:** the profile and models used, cost and calls per role from `model_calls`, and chunk-to-moment latency.

### Runner

- A new package, `services/evals` (`stakeout_evals`), in the import-linter independence contract. `stakeout-evals run <set> [--run-id]`, `just eval <set>`.
- It runs playback as a subprocess (`stakeout-capture replay <set> --pace <pace> --run-id <id>`), so the boundary with capture is a process, not an import. `--pace` defaults to `realtime`, so hype is scored on the same late-signal behaviour users see live; a real set takes as long as its recording. CI's synthetic run uses `fast`, where hype comes from chat alone.
- The workers must already be running (`just dev`); the runner checks `/health` and the consumer groups, and refuses with a clear message otherwise.
- It polls until the final fuser run and the last hype point for the set's duration exist, timing out at 3× the set's duration plus 2 minutes as a failed run.
- Moments and hype come through the API (`/timeline`, `/hype`), so it scores what users get; cost and latency come from `model_calls` and row timestamps, read-only.
- A printed summary and a JSON report at `evals/results/<set>/<run-id>.json` (git-ignored). `stakeout-evals score <run-id>` re-scores an existing run without replaying.

*Alternatives:* importing `play_replay` (breaks the service independence contract); moving playback into `stakeout_shared` (a restructure for one caller); reading everything from the database (scores tables, not the product).

### CI

M3 puts no real media in CI. The CI job generates the synthetic set and plays it through Testcontainers Postgres, Redis and MinIO with stub model adapters, scored against a committed `labels.json` for `_synthetic`. That checks the runner, matching and report on every PR at $0 and with no secrets. Real labeled sets commit their manifest and labels; their media stays local and is rebuilt from provenance where the source still exists. Where real media lives for CI (a MinIO cache or an early private R2 bucket, a short PR set or a full nightly set) is decided in 4.8, when CI first needs real accuracy numbers.

### Cleaning up replay runs

`just replay-clean [--older-than 7d] [--set <name>] [--run-id <id>]` in the capture CLI, which owns replay registration. It lists runs, row counts and bytes by default and deletes only with `--yes`. Per run, in one transaction, it deletes in dependency order: `hype_points`, `chat_windows`, `audio_energy`, `moments`, `fuser_runs`, `summaries`, `transcript_chunks`, `capture_sessions`, `streams`. It sets `model_calls.stream_id` to null so eval spend stays on record, then deletes the run's MinIO prefix. Only `platform = replay` streams. No migration (explicit deletes, not `ON DELETE CASCADE`). Bus entries already age out with the 48 h `MINID` trim on every publish.

### Re-driving dead letters

- DLQ entries gain `source_stream` (additive). Entries without it need `--stream`.
- `just dlq list [<stage>]`: counts per stage, then the newest entries with type, id, error and age.
- `just dlq redrive <stage> (--entry <id>… | --all) [--type <type>]`: re-publishes each entry's original `type`, `id` and `data` to its source stream, then `XDEL`s it from the DLQ. Lists by default; `--yes` acts.
- The message keeps its original id and every worker already dedupes, so a partly applied message, a double re-drive or a crash between `XADD` and `XDEL` is harmless. No automatic retry: re-driving is a decision made after the cause is fixed.
- A small CLI in `stakeout_shared`, built with the eval harness slice.

---

## Effects on other stages

- **Contracts (new):** `ChatWindow`, `ChatReplayWindow`, `AudioEnergy`. **Changed (additive):** DLQ entries gain `source_stream`; replay manifest gains `chat`.
- **Bus streams (new):** `stakeout.perception.chat`, `stakeout.chat.replay`, `stakeout.perception.energy`.
- **Tables (new):** `chat_windows`, `audio_energy`, `hype_points`.
- **Processes (new):** the chat process (perception package); the `perception-energy` and hype handlers join existing workers. **Package (new):** `stakeout_evals`.
- **Settings (new):** `YOUTUBE_API_KEY`; groups `chat`, `hype`.
- **API:** `GET /v1/streams/{id}/hype`; `hype` on timeline items.
- **Cost:** chat and energy cost no model calls. YouTube chat costs ~1,800 units per stream-hour on either path. The hype meter makes no model calls.
- **Latency:** chat windows ~25 s after window start; hype points ~40 s after window end. Trigger alerts are unaffected (M4 reads transcript windows).
- **M4–M7:** M4 adds `HypePoint` or reads `hype_points` for "Should I tune in?", and trigger evals in CI (4.8) decide where real media lives. M5 draws `/hype`. M7 runs vision on scene frames.

## Testing

- **Unit:** token normalisation and top-N; emote extraction per platform; the shared anchor function; window bucketing and closing, late drops, restart gap marking; fallback switch rule; RMS per second and the −90 floor; robust z, weight renormalisation, sigmoid, warm-up and backfill; label parsing, matching, peak detection; DLQ entry build and re-drive selection.
- **Integration (Testcontainers):** a YouTube source against a fake `streamList`/`list` server (switch, dedupe across the switch, quota exhausted); a Twitch source against a local IRC WebSocket; redelivery of `ChatWindow`, `AudioEnergy`, `ChatReplayWindow` and a hype window making no second row; live `scdet` against the M2 local HLS fixture with cuts; synthetic replay with chat end to end through the eval runner; `replay-clean` leaving live data untouched; re-drive of a dead-lettered message; migrations with `alembic upgrade head` then `alembic check`.
- **Contract (nightly):** real YouTube `streamList` and `list`, real Twitch IRC.
- **End to end:** replays with chat and at least one real live YouTube and one live Twitch stream with chat, on the local and cloud profiles.

## Open questions

- The chat-to-video offset per platform (measured by the eval; `CHAT__LAG_SECONDS` if it exceeds 10 s).
- Whether `scdet` on keyframes is too noisy at 0.3.
- Where real replay media lives for CI (4.8).
- Whether "Should I tune in?" needs hype faster than ~40 s (M4).

## Slices

Each slice is a sub-issue with its done-when check ([IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md)).

| | Slice | Feature | Builds | Needs |
|---|---|---|---|---|
| A | Chat process and YouTube chat | #35 | chat process and lifecycle; shared anchor function; YouTube `streamList` + polling fallback, quota logging; `chat_windows`; `ChatWindow`; raw chat JSONL | — |
| B | Twitch chat | #35 | anonymous IRC source; reconnects and gap marking | A |
| C | Audio and scene signals | #36 | `perception-energy` handler; `audio_energy`; `AudioEnergy`; live `scdet` on keyframes | — |
| D | Chat in replay sets | #35 | recorder copies chat; `media/chat.jsonl` and manifest `chat`; `ChatReplayWindow` playback; synthetic chat log | A |
| E | Fuser extends | #24 | dropped-action logging; moment aliases; allowed end seqs | — |
| F | Hype meter v0 | #37 | hype handler; `hype_points`; `GET /hype`; `hype` on timeline items | A, C, E (D to check on replays) |
| G | Eval harness v0 | #38 | `stakeout_evals`; `labels.json`; run and score; synthetic labels in CI; `replay-clean`; `dlq` | written against F's `/hype` shape, merged after F |

Waves: A ∥ C ∥ E; then B ∥ D; then F ∥ G. B keeps to its source module and D to the replay consumer, so they don't edit the same files. The plan's 3.2 ∥ 3.1 becomes A then B: Twitch needs the process and windows A builds. Between wave 2 and F's check, at least three live streams with chat are recorded (`just replay-record`) and labeled by hand (one YouTube and one Twitch with clear big moments, one talk-heavy), since F's done-when needs hype peaks matching known moments in 3+ replays. A slice running alone works in the main checkout on `m3-chat-hype`; parallel slices each get a worktree, and the second migration to merge in a wave is re-chained and re-checked as in M2.
