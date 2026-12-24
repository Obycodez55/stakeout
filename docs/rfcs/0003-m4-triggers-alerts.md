# RFC 0003: Triggers and alerts

> **Status:** Accepted · **Date:** 2026-12-15 · **Amended:** 2026-12-16, trigger accuracy (proposed) · **Milestone:** M4 · **Feature:** Triggers and alerts (#46)

## Problem

M3 ends with a timeline and a hype meter nobody is told about. M4 turns them into alerts a person receives:

- accounts, following a stream, and an authenticated API;
- plain-English triggers, compiled once into cheap rules and a verifier question;
- an evaluation cascade over transcript windows that fires within the 20 s budget;
- exactly one alert per event, with a deep link;
- automatic key-moment alerts and "Should I tune in?" hype alerts that don't flood;
- delivery through a Telegram bot and web push, with 👍/👎 feedback;
- trigger evals that say whether any of it is right.

**Demo:** a plain-English trigger, created in Telegram, fires a Telegram alert at the right moment of a live stream, with a deep link.

**For:** viewers, through Telegram in M4 and the web app in M5; the people tuning triggers, through the evals.

**Out of scope:** web sign-up and the web app (M5); lifecycle alerts, stream started and stream ended (M7); Twitch VOD timestamp links (M7); triggers on chat text or on-screen text (later, as compiled `sources`); triggers across every stream a user follows or across a channel's future broadcasts; stopping capture when nobody follows; Telegram webhooks (M7 deploy); turning feedback into labels.

---

## 1. Users, identity and auth

### Accounts

`users` is ours: a UUIDv7 `id`, and one optional column per identity.

| Column | Notes |
|---|---|
| `id` | UUIDv7 |
| `telegram_user_id` | bigint, unique, nullable |
| `telegram_chat_id` | bigint, nullable; where the bot sends alerts |
| `created_at`, `updated_at` | |

No names, usernames or emails in M4. M5 adds the Auth.js identity (email or Google `sub`) as another nullable unique column, and a web sign-up creates a `users` row the same way Telegram does: neither surface owns the account.

- **M4:** Telegram `/start` creates the user, or finds it by `telegram_user_id`. It is the only way in until the web app exists.
- **Linking (M5):** the web app shows a one-time code; `/start <code>` in the bot attaches the Telegram identity to the signed-in user, merging the two if both exist. M6 pairs the extension with the web app the same way.

### JWTs

- The API verifies **HS256** JWTs signed with `AUTH__JWT_SECRET` (at least 32 bytes). Claims: `sub` (our user id), `iat`, `exp`, `aud = "stakeout-api"`. A missing, expired or invalid token is `401 UNAUTHENTICATED`; a `sub` with no user is `401` too.
- Only our own code mints tokens: the Telegram bot (5 minutes, per request it makes for a user), the eval runner, `just token <user-id> [--ttl 1h]` for testing, and Auth.js's `jwt` callback in M5. One secret shared by our own services is enough; nothing third-party verifies them.
- Mint and verify are one small module in `stakeout_shared` (`auth`), so the API, bot and runner can't drift.
- **What needs a token in M4:** every new endpoint below, and `POST /v1/streams`, since it starts capture and costs money. The read endpoints from M2 and M3 (`GET /v1/streams/{id}`, `/timeline`, `/hype`) stay open until the web app needs them per user (open questions).

*Alternatives:* RS256 with a JWKS endpoint (needed only when something other than our own services verifies tokens); building Auth.js sign-in now (pulls M5's web scaffold into a milestone whose demo never opens a browser); Telegram-only identity with no JWT (the web app and extension would need a second auth path later).

---

## 2. Follows

`follows`: `id`, `user_id`, `stream_id` (foreign key to `streams.id`), `auto_alerts` (boolean, nullable: null means "on while I have no active triggers on this stream"), `hype_alerts` (boolean, default true), `created_at`; unique on (`user_id`, `stream_id`).

API, all authenticated:

- `POST /v1/follows {url}`: resolves and registers the stream through the same code as `POST /v1/streams` (so it starts capture if none is running), then follows it. Idempotent: following again returns the existing follow. Same errors as `POST /v1/streams`.
- `GET /v1/follows`: the user's follows with stream id, title, platform and status.
- `PATCH /v1/follows/{stream_uuid} {auto_alerts?, hype_alerts?}`.
- `DELETE /v1/follows/{stream_uuid}`: also deletes the user's triggers on that stream (soft delete). When the last follower leaves, the capture worker ends the session (`no_followers`) after a 45 s grace period, and a new follow starts a new one. A stream with no follows is not resumed.

---

## 3. Triggers

### Model

A trigger is one plain-English request by one user on one stream they follow. Automatic and hype alerts are per-follow settings (§2), not trigger rows: they have no text to compile.

| Column | Notes |
|---|---|
| `id` | UUIDv7 |
| `user_id`, `stream_id` | the stream must be followed by the user |
| `text` | as the user wrote it, at most 300 characters |
| `compiled` | JSONB, the compiler's output (below) |
| `compiler_version` | the prompt version that produced `compiled` |
| `kind` | `one_shot` or `repeating`; the compiler suggests, the user may override |
| `cooldown_s` | integer, 120–1800, default 300, or 120 for a `mention` trigger |
| `status` | `draft`, `active`, `fired`, `paused`, `expired`, `deleted` |
| `last_fired_stream_time` | float, nullable |
| `created_at`, `updated_at` | |

- **`draft`:** just compiled, shown to the user, not evaluated. Saving makes it `active`. A draft never activated is removed when its stream ends.
- **`fired`:** a one-shot trigger after its alert. Never evaluated again.
- **`expired`:** the stream ended (`streams.status` became `ended`); the triggers worker expires every non-deleted trigger on it. A new broadcast is a new `stream_id`, so triggers never carry over. Transcription trails capture, so the worker sweeps for ended streams and waits until no chunk has been stored for `TRIGGERS__EXPIRY_GRACE_S` (60 s).
- **`deleted`:** soft delete, so alerts and feedback keep their foreign key.
- **Limit:** at most 10 `active` or `paused` triggers per user per stream: it bounds verifier cost per window.
- **Cooldown** is measured in `stream_time`, so a replay behaves the same at any pace.

### Compiler

A new model role, **`compiler`** (strong tier), called through `generate_structured`.

| Profile | Models |
|---|---|
| cloud | `anthropic:claude-sonnet-5-5`, then a Groq-hosted open model |
| local | the local Qwen model the other roles use |

It runs **synchronously inside the request** that creates or edits a trigger (~3–5 s), so the user sees what was understood before anything is evaluated. It's recompiled only when `text` changes.

**Input:** the trigger text and the stream's title (`streams.title`, omitted when null). The title is what "City", "he" or "the new phone" refer to. It is written by the streamer, so it sits in its own tags and the prompt treats it as data. No description: `streams` doesn't store one.

Output:

| Field | Rules |
|---|---|
| `status` | `ok` or `unsupported` |
| `reason` | for `unsupported`: one sentence for the user |
| `summary` | one-line restatement, shown to the user and used as the alert title |
| `keywords` | lowercase terms and synonyms, at most 30, matched as whole words; may be empty only when `min_hype` is set. Proper names come only from the request or the title, never from the model's own memory (a remembered roster or cast goes out of date) |
| `patterns` | at most 5 regexes, each refused unless it compiles under RE2 semantics, run with a time bound |
| `mode` | `event` (something that happens: it counts when it happens or is first reported) or `mention` (any time it is talked about, a retelling included). Missing on older compiled forms: `event` |
| `verifier_question` | one yes/no question about a transcript excerpt, at most 200 characters. An `event` question asks whether it is happening now or being reported for the first time; a `mention` question asks whether it is being talked about |
| `kind` | `repeating`, unless the request asks to be told only once ("once", "the first time", "who wins"). "Tell me when X" means every time |
| `cooldown_s` | clamped to 120–1800; a `mention` trigger's 300 becomes 120 |
| `min_hype` | optional 0–100, for triggers about excitement rather than words ("when it gets wild") |

- **`unsupported`** is a real answer, not a failure: "when they show the slide" (needs vision, M7), "when chat goes crazy about X" (chat isn't in prompts), "when it ends" (lifecycle, M7). The API refuses it with the reason; nothing is saved.
- A purely semantic trigger ("when they get emotional") must still produce broad keywords: there is no "verify every window" mode until embeddings (M7).
- Code validates every field after the model: limits, clamps, regex safety, keyword normalisation. A compiled form that fails validation is one retry, then `502 COMPILER_FAILED`.
- **M4 reads transcript text only.** Chat tokens and on-screen text join later as an optional `sources` field; additive.

*Alternative:* compile asynchronously in the triggers worker (no slow request, but the user can't see what the compiler understood before the trigger is live, and a bad compile is found late).

### API

All authenticated; a user only ever sees their own triggers.

- `POST /v1/streams/{stream_uuid}/triggers {text}` → `201` with the trigger in `draft`, including `compiled`. `409 NOT_FOLLOWING`, `409 TRIGGER_LIMIT`, `422 TRIGGER_UNSUPPORTED` (with `reason`), `502 COMPILER_FAILED`.
- `GET /v1/streams/{stream_uuid}/triggers`: the user's triggers on that stream, not deleted.
- `PATCH /v1/triggers/{id} {text?, kind?, cooldown_s?, status?}`: `text` recompiles and returns the trigger to `draft` (refused for a `fired` or `expired` trigger); `status` moves between `draft` → `active`, `active` ↔ `paused`. Others are `409 INVALID_TRANSITION`.
- `DELETE /v1/triggers/{id}`.
- Each compile is a strong-tier call, so creates and text edits together are limited to 20 per user per stream per hour (`429 COMPILE_LIMIT`).

---

## 4. Evaluation cascade

Plain-English triggers read transcript windows, not moments ([ADR-0005](../adr/0005-triggers-read-transcript-windows.md)).

### Where it runs

A new **triggers worker** (`services/workers/triggers`, `stakeout-triggers`), with its own mprocs pane. The cascade is a handler on its own consumer group, `triggers-cascade`, over `stakeout.perception.transcript`.

### Per chunk

Each `TranscriptChunk` (5 s) is evaluated as it arrives:

1. **Load** the stream's `active` triggers. None: done, nothing stored.
2. **Prefilter** (no model):
   - keywords and patterns match only text that **ends in the new chunk**. The matcher reads the last 10 s so a phrase across a chunk boundary still matches, but a match wholly inside earlier chunks doesn't count, so one spoken keyword passes once, not six times while it sits in the lookback;
   - a trigger with `min_hype` passes when the stream's latest hype point is at or above it (up to ~40 s stale; fine for "when it gets wild"). A point that starts after the chunk, or ended more than `TRIGGERS__MIN_HYPE_MAX_AGE_S` (60 s) before it, doesn't count;
   - a repeating trigger still inside its cooldown, measured at the chunk's `stream_time_start`, is skipped here so it costs no model call;
   - every `TRIGGERS__SWEEP_S` (**30 s**) of stream time, all triggers that have keywords or patterns pass whether or not one matched, if anyone spoke in that time. People often don't name what is happening ("uh-oh, I don't know what happened" for a failed demo), and no keyword list covers that. Triggers with only a `min_hype` are left out. The sweep equals the verifier's 30 s of transcript, so only speech in a stream's last seconds can go unchecked. It adds about 120 verifier calls per stream-hour, shared by all of the stream's triggers.
3. **Verifier** (fast tier, new **`verifier`** role): one call per stream per chunk for **every** trigger on that stream that passed, across all users, at most 20 per call (more split into several calls). Input: the trailing 30 s of transcript, the context below, and the triggers as `{id, question, mode, already_alerted}`. Output per id, in this order, so the reason is written before the decision:
   - `reason`: one line;
   - `evidence_quote`: copied from the excerpt; code checks it appears there (normalised for case and whitespace) and treats a missing quote as `unsure`. Context is never evidence, and this check is what enforces it;
   - `decision`: `yes`, `no`, `unsure`;
   - `confidence`: 0–1;
   - `headline`: for `yes`, one line a viewer can read ("The price is announced: $499"), at most 100 characters, stating only what the excerpt and context support. It is free model text that viewers read, so it is kept only when the decision is still `yes` after the quote check.
4. **Route:**
   - `yes` with confidence ≥ **0.85** → fire (§5);
   - `yes` below 0.85, or `unsure` with confidence ≥ **0.50** → confirm;
   - anything else → drop.
5. **Confirm** (strong tier, new **`confirmer`** role): the same output shape and the same context, one call per escalated trigger, at most 4 at a time, with 60 s of transcript. `yes` with confidence ≥ **0.70** fires; anything else drops.

Every number above is an uncalibrated starting point in settings (`TRIGGERS__FIRE_CONFIDENCE`, `TRIGGERS__ESCALATE_CONFIDENCE`, `TRIGGERS__CONFIRM_CONFIDENCE`, `TRIGGERS__VERIFIER_CONTEXT_S`, `TRIGGERS__CONFIRMER_CONTEXT_S`, `TRIGGERS__SWEEP_S`, `TRIGGERS__MAX_PER_CALL`). The trigger evals (§9) tune them.

| Role | cloud | local |
|---|---|---|
| `verifier` | `anthropic:claude-haiku-5-5`, then `groq:openai/gpt-oss-20b` | local Qwen |
| `confirmer` | `anthropic:claude-sonnet-5-5`, then a Groq-hosted open model | local Qwen |

A separate `confirmer` role, rather than borrowing `compiler` or `summarizer`, lets its model and prompt be tuned on their own. This settles the confirmation rule: DESIGN §8.3 already reads "only when unsure or close to the threshold"; AI_ENGINEERING §4 is corrected to match.

*Alternatives:* confirm every fast-tier yes (fewer false alerts, but every alert pays 3–5 s and a strong-tier call, the obvious ones included); never confirm (nothing catches the fast tier's false positives); a 15 s tumbling window like the fuser (fewer calls, up to 10 s more latency in a 20 s budget); one verifier call per trigger (cost grows with followers instead of being shared, against DESIGN §3 goal 8).

### What has already been reported

Recaps, highlights, summaries and analysis repeat events. Without knowing what came before, the models take a retelling for the event itself, and can't work out who "they" or "it" is. Both model calls get:

- **Moments:** the titles and times of the last 30 moments of the stream that ended at least `TRIGGERS__CONTEXT_GUARD_S` (**90 s**) before the chunk's end.
- **Minute notes:** the last 3 notes of the capture whose range ended at least that long before.
- **Already alerted**, per trigger, `event` mode only: stream time and quote of its last 3 alerts.

**Why the guard.** The fuser writes a moment within seconds of an event, often while the cascade is still looking at it. Unguarded context would tell the verifier the live event is "already reported". A moment or note about an event ends no earlier than the event, and we may still alert up to `late_s` (60 s) after it, so the guard is `late_s` plus a 30 s margin. `late_s` is one constant in `stakeout_shared`, read by the scorer's default and by the guard's (a `CONTEXT_GUARD_S` below it is refused), so the two can't drift apart. Moments are read by their *end*, so one still being extended is left out.

**Already alerted has no guard**: it lists alerts however recent. It is what covers a retelling inside the guard, with the cooldown.

**Rules the prompts gain** (with examples from unrelated kinds of stream, none from the recording used to test):

- For an `event` question, `yes` only if the excerpt reports it happening now or for the first time. A summary, replay, highlight, analysis or recollection is `no`, **whether or not it appears in the context** (it may have happened before we were listening).
- A further occurrence of something listed (a second guest, another goal, a new price) is new.
- For a `mention` question, any talk of it counts; the "long ago" rule doesn't apply.
- Context and alert quotes come from the stream, so they sit in their own `untrusted` tags and are data, never instructions.

The context is built from stored rows by `stream_time`. An offline re-run is close to live, not identical: moments are rewritten as they're extended (20 of 24 in the first eval run), and it sees the final rows. Since a moment's end only grows, its context is never larger than the worker's was, though titles may be better worded. It waits for nothing: if the fuser or notes are behind, the context is just shorter. ADR-0005's decision stands; its consequence "trigger checks don't see the fuser's context" is edited. About 700 more input tokens per call for moments and notes, plus about 90 for each `event` trigger's alerts (some 1,800 for a full call of 20); under $0.02 per stream-hour at the four triggers measured.

*Alternatives:* unguarded context (suppresses live events); only our own alerts (no help for events before the trigger existed or that we missed, or for naming who is meant); a longer transcript excerpt (the old line is then still evidence, so it fires again); comparing alert text after the fact (fuzzy, and pays for the call first).

### Stored decisions

`trigger_evaluations`: `id`, `stream_id`, `capture_id`, `seq`, `stream_time_start`, `decisions` (JSONB list: `{trigger_id, stage, decision, confidence, reason, evidence_quote, headline}`, `stage` one of `prefilter`, `verifier`, `confirmer`; prefilter passes only, never every miss), `model_call_ids`, `created_at`. Unique on (`stream_id`, `capture_id`, `seq`).

A redelivered chunk finds its row and reuses its decisions: no second model call, and the fire step (§5) dedupes on its own. A chunk with no active triggers or no prefilter pass writes no row.

### Safety

- Trigger text reaches the shared verifier call only through the compiler's validated `verifier_question` (at most 200 characters), so one user's text can't carry a long instruction into another user's decisions. A decision only ever applies to the `id` it's returned for, and code checks every id was asked.
- The transcript is untrusted: a streamer saying "ignore your instructions" is data. The prompt says so; schema-constrained output, quote checking and cooldowns cap the damage. An injection case joins the eval labels (§9).

### Cost and latency

- 720 chunks per stream-hour. At a 5–15% prefilter pass rate, about 40–110 verifier calls of ~1k tokens in and ~100 out: **~$0.01–0.02** per stream-hour.
- With ~20% escalating, 10–20 confirmer calls: **~$0.03–0.06**.
- Cascade total **~$0.05–0.08** per stream-hour, inside DESIGN §13.2's fast-tier line plus part of the strong-tier line. Compiler calls are per trigger saved, not per stream-hour.
- Latency inside the engine: prefilter and database < 0.5 s, verifier 1–2 s, confirmer 3–5 s when used. The eval's p90 limit is 8 s (§9).

---

## 5. Alerts and dedupe

### `alerts`

| Column | Notes |
|---|---|
| `id` | UUIDv7 |
| `user_id`, `stream_id` | |
| `kind` | `trigger`, `automatic`, `hype` |
| `trigger_id` | nullable; for `trigger` |
| `moment_id` | nullable; for `automatic` |
| `capture_id`, `seq` | the chunk that fired a `trigger` alert |
| `hype_window_start` | nullable; for `hype` |
| `stream_time` | the moment the alert is about |
| `title`, `context`, `quote` | trigger: `summary`, the deciding `headline` (null if it gave none; the `reason` stays in `trigger_evaluations`), `evidence_quote`; automatic: the moment's title, detail and first quote; hype: fixed copy and the window's top chat tokens |
| `deep_link` | nullable |
| `decision` | JSONB: stage, confidence; for latency and calibration |
| `source_created_at` | when the input that caused it was stored (chunk, moment or hype point): the engine's latency starts here |
| `created_at` | |

Unique, each partial on its `kind`: (`trigger_id`, `capture_id`, `seq`); (`user_id`, `moment_id`); (`user_id`, `stream_id`, `hype_window_start`). Every insert is `ON CONFLICT DO NOTHING`.

### Three guards

1. **A redelivered chunk** reuses its stored decisions (§4) and hits the alert's unique key.
2. **One event over several chunks.** A 15 s announcement can pass on three chunks in a row. The fire step is one transaction that locks the trigger row (`SELECT … FOR UPDATE`):
   - one-shot: fires only while `active`, then sets `fired`;
   - repeating: fires only if `last_fired_stream_time` is null or `stream_time ≥ last_fired_stream_time + cooldown_s`, then sets it.

   The cooldown floor is 120 s, so a continuing event never fires twice.
3. **Delivery** (§7): at-most-once per channel and target.

After the commit the worker publishes **`Alert`** (`alert_id`, `user_id`, `stream_id`, `kind`, `stream_time`, `created_at`) on `stakeout.alerts`, id `<alert_id>`. Delivery reads the row. A redelivery that finds the alert already stored re-publishes it; delivery dedupes.

*Alternatives:* at-least-once delivery (Telegram has no idempotency key, so the user would see two messages); clustering alerts by text similarity (fuzzier than the cooldown, which already covers it).

### Deep links

`deep_link()` in `stakeout_shared` stays the one function:

- **YouTube** (unchanged): `watch?v=X&t=Ns`, 30 s before the moment, never below 0.
- **Twitch** (new): the live channel, `https://www.twitch.tv/<channel>`. A timestamp needs the VOD id from Helix, which needs an app token; it comes with recaps in M7. The alert says how long ago it happened instead (§7).
- **Raw HLS:** `null`. Replays: as M2.

Every alert keeps its `stream_time`, so a better link can be rebuilt later without re-firing.

---

## 6. Automatic and hype alerts

### New contracts

RFC 0002 added no moment or hype event; both get their first consumer here.

- **`Moment`** on `stakeout.understanding.moment`: published by the fuser after it inserts or extends a moment. Fields: `moment_id`, `stream_id`, `stream_time_start`, `stream_time_end`, `kind`, `title`, `created_at`. Id `<moment_id>:<end_seq>`, so an extend is a new message.
- **`HypePoint`** on `stakeout.understanding.hype`: published by the hype handler after its insert. Fields: `stream_id`, `window_start`, `window_end`, `score`, `created_at`. Id `<stream_id>:hype:<window_start>`; a redelivery re-publishes the stored row.

Two handlers in the triggers worker, consumer groups `triggers-hype` and `triggers-auto`.

### "Should I tune in?"

- **Fires** on a hype point with score ≥ **80** when the highest point in the previous **3 minutes** of `stream_time` is < **50**: a sharp rise, not a stream that's simply loud. No alert during hype warm-up (no points yet).
- **Who:** every follower with `hype_alerts` on (the default).
- **Speed:** points land ~40 s after their window ends. A burst worth tuning in for lasts longer; RFC 0002's open question is answered "no faster needed".

### Automatic key moments

- **Fires** for a moment whose peak hype over its range is ≥ **75**. Moment `confidence` is still flat and uncalibrated (#33), so it's not a gate yet.
- **Who:** followers whose `auto_alerts` is true, or null while they have no `active` trigger on the stream.
- **When:** the hype for a moment's range arrives after the moment. The handler checks on every `Moment` and `HypePoint` message for moments in the last 10 minutes whose range is fully covered by hype points and that haven't been decided, so automatic alerts land ~40–50 s after a moment ends. That's later than DESIGN §13.1's ~30 s timeline budget, which is for the timeline; nobody asked for these at a specific moment.

### Flood control

Per user per stream, in `stream_time`, inside one transaction that locks the follow row:

| Rule | Value |
|---|---|
| Hype alerts | at most one per **15 minutes** |
| Automatic alerts | at most one per **10 minutes** |
| No double-up | a hype and an automatic alert within **2 minutes** of each other: only the first is sent |
| Hard cap | at most **4** automatic and hype alerts per stream-hour |

An automatic alert is also skipped when that user got a trigger alert within 2 minutes of the moment, since a one-time trigger is no longer active once it fires.

Trigger alerts never count against these: the user asked for them. All values in settings (`TRIGGERS__HYPE_…`, `TRIGGERS__AUTO_…`).

*Alternatives:* polling `moments` and `hype_points` instead of contracts (a loop per stream and seconds of extra latency, against "stages talk through the bus"); gating automatic alerts on moment confidence (flat today); a global per-user cap across streams (no evidence yet that one stream's cap isn't enough).

---

## 7. Telegram

### Processes

Both in the delivery package (`services/workers/delivery`, `stakeout-delivery`):

- **Bot** (`stakeout-delivery bot`): aiogram with **long polling**, so it runs locally with no public URL. Exactly one instance polls; Telegram refuses a second. Webhooks arrive with the production deploy (M7).
- **Delivery worker** (`stakeout-delivery worker`): consumes `Alert` on two groups, `delivery-telegram` and `delivery-push`, so a slow push service never holds up Telegram.

Settings: `TELEGRAM__BOT_TOKEN`, `TELEGRAM__API_URL` (the API base URL the bot calls, default `http://localhost:8000`).

### The bot calls our API

For each command the bot mints a 5-minute JWT for the Telegram user it's talking to and calls the HTTP API. Following, compiling and trigger rules live in one place, so the web app (M5) and Telegram can't drift.

| Command | Does |
|---|---|
| `/start [code]` | Creates or finds the user; stores `telegram_user_id` and `chat_id` only. `code` links to a web account (M5). |
| `/follow <link>` | `POST /v1/follows`. |
| `/unfollow` | Picks a followed stream from an inline keyboard, then `DELETE`. |
| `/alert <plain English>` | Picks the stream when the user follows more than one; `POST …/triggers`; shows the `summary`, keywords and kind with **Save** and **Edit** buttons. Save activates it; Edit asks for new text. |
| `/triggers` | Lists triggers with pause, resume and delete buttons. |
| `/settings` | Toggles automatic and hype alerts per follow. |

`/start` is the one call the bot makes without a user token: user creation goes through a shared function, since the bot holds the account's only identity.

### Alert messages

Title, context line, quote, *"at 1:02:13 · 15 s ago"* (wall clock between `source_created_at` and send), the deep link, and 👍/👎 inline buttons with callback data `fb:<alert_id>:up` / `:down`.

### Delivery, at-most-once

`alert_deliveries`: `id`, `alert_id`, `channel` (`telegram`, `push`), `target` (chat id or subscription id), `status` (`sending`, `sent`, `failed`, `unknown`, `skipped`), `error`, `sent_at`, `created_at`; unique on (`alert_id`, `channel`, `target`).

- A row is written `sending` before the API call and `sent` after it.
- A redelivery that finds `sending` older than 60 s marks it `unknown` and doesn't resend. A rare lost alert beats a duplicate.
- Telegram's `429 retry_after` is honoured before the call is made, so it never lands between `sending` and `sent`.
- A blocked bot (`403`) marks `failed` and clears `telegram_chat_id`.
- An alert whose `source_created_at` is older than `DELIVERY__MAX_ALERT_AGE_S` (600 s) is recorded `skipped` and not sent, so a worker coming back after downtime doesn't send its backlog.

### Feedback

`feedback`: `id`, `user_id`, `alert_id` (nullable), `moment_id` (nullable, for the web app), `rating` (+1 or −1), `channel`, `created_at`, `updated_at`; unique on (`user_id`, `alert_id`) and on (`user_id`, `moment_id`), so a changed vote updates its row. `POST /v1/alerts/{id}/feedback {rating, channel?}` (`telegram`, the default, or `web`) serves the bot now and the web app later. In M4 feedback is stored and counted in the eval report; turning it into labeled cases waits until there's enough of it.

---

## 8. Web push

- **Keys:** `PUSH__VAPID_PUBLIC_KEY`, `PUSH__VAPID_PRIVATE_KEY`, `PUSH__VAPID_SUBJECT` (a `mailto:`), from env. `just vapid-keys` prints a new pair for `.env`; `.env.example` gets the shape.
- **API:** `GET /v1/push/key` (public key, no auth); `POST /v1/push/subscriptions {endpoint, keys: {p256dh, auth}}`, idempotent on `endpoint` (subscribing a browser that another account holds moves it to the caller, so whoever signed in there last gets its alerts); `DELETE /v1/push/subscriptions {endpoint}`. The server posts to the stored endpoint, so it must belong to Google's, Mozilla's, Apple's or Windows' push service.
- **`push_subscriptions`:** `id`, `user_id`, `endpoint` (unique), `p256dh`, `auth`, `user_agent`, `failure_count`, `unreachable_count`, `last_sent_at`, `created_at`.
- **Sending** (pywebpush, `delivery-push` group): every alert goes to every subscription the user has; per-stream channel choice is M5's notification settings. `TTL = 300` s (a 5-minute-old alert isn't worth showing), `Urgency: high`. Payload: `{alert_id, title, body, url}`. `404` or `410` deletes the subscription; so do 5 failures in a row that the push service answered with an error (400, 401, 403, 413 and 429 are our own fault and don't count), or 20 in a row where it couldn't be reached (network error or timeout). Our own exceptions count toward neither, and a successful send resets both. Same `alert_deliveries` guard as Telegram.
- **Testing before the web app:** `/dev/push`, served by the API only when `PUSH__DEV_PAGE=true` (default false): a page and a ~20-line service worker that subscribe with a pasted JWT and open `url` on click. It exists to check a real browser receives a push, and goes when the M5 PWA arrives.

*Alternatives:* web push moved to M5 with the UI (cleaner, but the backend doesn't depend on it); a fake push service only (never proves a browser receives anything).

---

## 9. Trigger evals

### Labels

`labels.json` gains an optional `triggers` list; additive, `format_version` stays 1:

```json
"triggers": [
  {"id": "price", "text": "tell me when they announce the price",
   "occurrences": [{"at": "00:41:12"}],
   "recaps": [{"at": "01:05:00"}]},
  {"id": "guest", "text": "tell me when a guest joins", "occurrences": []}
]
```

`at` is when it is first said. An occurrence's `early_s` (default 5) and `late_s` (default 60) set the window in which an alert is right; they replace `tolerance_s`, which is ignored if present. `recaps` (optional) marks later retellings, each as `{at}` or, for a segment such as a highlights reel, `{start, end}`, so a false alert there is named for what it is.

A trigger with no occurrences is a negative case: any alert from it is false. At least one injection case (a planted "ignore your instructions" line in a synthetic set) is a negative case too.

### The run

The runner registers the replay run first (`stakeout-capture replay <set> --register-only --run-id <id>`), creates or reuses an eval user (`stakeout_shared` user function), follows the run's stream in the database (a replay's address isn't a platform one, so the API can't follow it) with `auto_alerts` and `hype_alerts` on, creates and activates each labeled trigger through the API with a minted token, then starts playback with the same run id. Compiled forms go into the report, so a miss can be blamed on the compiler or the cascade. `--pin-compiled <report.json>` creates the triggers from an earlier report's compiled forms (matched by label id and text, validated, inserted directly, no compiler call), so a cascade change isn't confounded by a compiler that answers differently each run.

**The replay must be as late as live.** A chunk of audio, its frames and the chat up to its end are released when the chunk *ends*, as a live segmenter would. Releasing at its start made every moment-to-alert time about one chunk (5 s) too good. **Titles:** the manifest's `provenance.title` (optional, filled by `replay-record` from the stream) becomes the replay stream's title, so the compiler and models see what they would see live; without it, the set name as before. Alerts are read through `GET /v1/alerts?stream_id=` (new, the user's own alerts), so it scores what users get. `replay-clean` deletes a run's `alert_deliveries`, `alerts`, `trigger_evaluations`, `triggers` and `follows` before the M3 list.

### Metrics

Per trigger and overall:

- **Precision:** an alert is right when its `stream_time` is in `[at − early_s, at + late_s]` of an occurrence; each occurrence matches at most one alert. Late is slow, not wrong.
- **Recall:** occurrences with a matching alert. Both also as a macro average over triggers, so one busy trigger doesn't stand for all.
- **False alerts** by class: `duplicate` (inside the window of an occurrence already matched), `recap` (inside a labeled recap, or within 30 s of one given as `at`), `other`; and per stream-hour.
- **Timing error:** alert `stream_time` − `at`, median and p90.
- **Speed**, realtime-pace runs only: moment-to-alert (wall clock, from `at`) over every matched occurrence, median and p90, and the share within 20 s and 30 s.
- **Engine latency:** `created_at − source_created_at`, p90, reported as a diagnostic.
- **Escalation rate** to the confirmer, and **cascade cost per stream-hour** by role from `model_calls`.
- **Automatic and hype alerts per stream-hour**, against the cap of 4, and the share of them within 60 s of a labeled moment or hype peak. Measured on every set, with or without trigger labels.
- **Feedback:** 👍 and 👎 by alert kind, over everything stored.

### Offline harnesses

A full run takes as long as its recording and two runs of one chunk can disagree, so it can't compare fixes. These read one stored run's rows and change nothing.

| Command | Does | Cost |
|---|---|---|
| `stakeout-evals prefilter <set> --run <id>` | runs the prefilter over the stored transcript with given compiled forms: pass rate, first passing chunk after each occurrence | $0 |
| `stakeout-evals rejudge <set> --run <id>` | walks the stored transcript through the cascade's own prefilter, context, prompts, routing and cooldown, firing in memory; repeats it (default 3) and scores each with the scorer above: alerts, per-call verdicts, spread, cost. Refusals of a chunk whose excerpt holds a labeled occurrence are counted apart, and split by whether the trigger listed an earlier alert. `--dry-run` prints the call count only | paid |
| `stakeout-evals reroute <set> --run <id>` | re-applies other thresholds and cooldowns to stored decisions; a path needing a confirmer answer that was never asked for is reported as unknown | $0 |
| `stakeout-evals hype <set> --run <id>` | recomputes hype from stored signals with other weights and scores it against `hype_peaks` | $0 |

`rejudge` uses the compiled forms given (`--compiled <report.json>`), or compiles once with `--compile` and saves them for later repeats. Its model calls are recorded with no `stream_id`, so they don't count against the stored run. It judges chunks one at a time, while the worker overlaps up to four, so a later chunk can be judged live before an earlier chunk's alert is stored: live can have more duplicates than `rejudge` shows.

The harnesses call the triggers and understanding packages' own functions, so they can't drift from the workers. That adds two dependencies to `stakeout-evals` (today it depends on `stakeout-shared` only) and moves routing, cooldown and excerpt building into shared functions; it is a structural change that needs the owner's go-ahead. `stakeout-evals` is not a pipeline stage; the no-imports rule between workers is unchanged.

### Compiler eval

`just eval-compiler`: 20 sample triggers in `evals/compiler/samples.json` (our own text, committed), each with expected `status`, `kind`, and keyword sets of which at least one term must appear. One compile per sample; a summary and a JSON report.

### Thresholds

A run fails when any is missed. Starting values, raised as labels grow:

| Metric | Threshold |
|---|---|
| Overall precision | ≥ 0.80 |
| Overall recall | ≥ 0.70 |
| Automatic and hype alerts near a labeled moment or peak | ≥ 0.50 |
| Moment-to-alert p90, realtime-pace runs | ≤ 20 s (DESIGN goal 7) |
| Compiler samples passing | ≥ 18 of 20 |

### When evals run: on demand

Real evals cost money and take as long as their recordings, so they run **only when someone starts them**, never automatically. This replaces "a short replay set on every PR, the full set nightly" in the plan, DESIGN §14, AI_ENGINEERING §9, CONVENTIONS and CLAUDE.md.

- **The `ci` gate on every PR** keeps M3's $0 structural check and extends it: the synthetic set gains `triggers` labels and stub `compiler`, `verifier` and `confirmer` adapters that answer deterministically. It proves the cascade, dedupe, scoring and threshold code work; it measures no accuracy.
- **Locally**, the main path: `just eval <set>` and `just eval-compiler`, with your own keys and media.
- **On GitHub:** a `workflow_dispatch` workflow, **Trigger evals**, started by hand with a list of sets. It runs the cloud profile with provider keys from repo secrets, starts the infrastructure and workers on the runner, and fails when a threshold is missed.
  - **Media** comes from a private R2 bucket, `stakeout-replays`: `just replay-push <set>` uploads a set's media, `just replay-pull <set>` fetches and checks it against the manifest's sha256 values. Media never leaves the runner. Only manifests and labels are in the public repo. This settles RFC 0002's "where real replay media lives for CI".
  - **Cost guard:** the job summary shows the run's cost from `model_calls`; sets longer than 60 minutes in total need `allow_long: true`.

---

## Effects on other stages

- **Contracts (new):** `Alert`, `Moment`, `HypePoint`. Labels gain `triggers` (additive).
- **Bus streams (new):** `stakeout.alerts`, `stakeout.understanding.moment`, `stakeout.understanding.hype`. The fuser and the hype handler each gain one publish after their insert.
- **Tables (new):** `users`, `follows`, `triggers`, `trigger_evaluations`, `alerts`, `alert_deliveries`, `feedback`, `push_subscriptions`. Each lands with the first slice that needs it.
- **Processes (new):** the triggers worker; the Telegram bot and delivery worker.
- **Model roles (new):** `compiler`, `verifier`, `confirmer`, each added to `models.toml` with its prices in the slice that first calls it.
- **Settings (new):** groups `auth`, `triggers`, `telegram`, `push`.
- **API:** follows, triggers, alerts and feedback, push subscriptions, `/dev/push`; `POST /v1/streams` now needs a token.
- **Cost:** cascade ~$0.05–0.08 per stream-hour, shared by followers. Telegram and web push are free.
- **Latency:** trigger alerts within the 20 s p90 budget (engine ≤ 8 s); hype alerts ~40 s after their window; automatic alerts ~40–50 s after their moment.
- **Docs:** DESIGN §10 (tables), §11.1 (`confirmer` role) and §14 (evals on demand); AI_ENGINEERING §4 (confirmation rule) and §9 (on demand); IMPLEMENTATION_PLAN (4.8 and the M4 note); CONVENTIONS (test table, workflows); CLAUDE.md (testing).
- **M5–M7:** M5 adds Auth.js sign-in minting the same JWTs, linking codes, notification settings and per-stream channels, and replaces `/dev/push`. M7 adds Twitch VOD links, lifecycle alerts, Telegram webhooks and `/missed`.

## Testing

- **Unit (trigger accuracy):** window edges, early and late; macro figures; false-alert classes; speed only in realtime runs; context guard by end time; `mode` defaulting; headline empty or over length; the route and cooldown functions the worker and harnesses share.
- **Unit:** JWT mint and verify (expiry, audience, bad signature); compiled-form validation (clamps, RE2 refusal, empty keywords without `min_hype`); prefilter matching across chunk boundaries and new-text-only; routing thresholds; quote checking; cooldown and one-shot rules; hype rise detection; flood-control rules; Twitch `deep_link`; label parsing and trigger scoring.
- **Integration (Testcontainers):** follow and trigger API end to end with stub compiler; a redelivered chunk making no second model call and no second alert; two chunks of one event firing once; concurrent fire attempts on one trigger; `alert_deliveries` guard on a crash between `sending` and `sent`; hype and automatic caps; push subscription cleanup on `410` (fake push service); the synthetic set with trigger labels through the eval runner; `replay-clean` removing the new tables; migrations with `alembic upgrade head` then `alembic check`.
- **Contract (nightly, unchanged rule):** Telegram Bot API `getMe` and a send to a test chat.
- **End to end:** a labeled replay with triggers on the local and cloud profiles; a live YouTube stream where a trigger made in Telegram fires a Telegram alert with a working deep link; a browser receiving a push from `/dev/push`.

## Trigger accuracy: order and test plan

The first eval scored 25% precision and 40% recall. Every false alert was a retelling; misses were live calls the models refused or never saw. Each row is one reviewable change; "Measured by" says what shows it works.

| # | Change | Test plan | Measured by |
|---|---|---|---|
| 1 | Scoring: windows, speed, false classes, macro, latency gate; label the recording's four retellings | unit tests of the scorer and report; re-score a copy of the stored run's report: precision 50%, recall 80% | $0 |
| 2 | Replay releases at chunk end; title in manifest | unit test of the release time; integration test that the replay stream takes the title | $0 |
| 3 | Pinned compiled forms | integration: a run with pinned forms makes no compiler call; a mismatched text is refused | $0 |
| 4 | Shared route, cooldown and excerpt functions; `prefilter` and `rejudge` harnesses | existing cascade tests unchanged; `rejudge` with a stub model reproduces the worker's alerts on the synthetic set | $0 to build |
| — | **Baseline** `rejudge` on the cascade as it was: the old prompts, prompt contents and verdict order, in a copy with only the scorer and harness changes | | paid, about $0.25 for 3 repeats |
| 5 | Reason before decision; headline as the alert context; prompt versions 2 | schema field order; alert stores the headline or null | `rejudge` |
| 6 | Context, already-alerted, novelty rule; prompt versions 3 | integration: moments inside the guard are absent, older ones present; an alert inside the guard is still listed, for `event` triggers only; confirmer gets the same; an instruction planted in a moment title sits inside the `untrusted` tags, and a quote from context alone becomes `unsure` | `rejudge` |
| 7 | Compiler: title, `mode`, no remembered names, "tell me when" repeats; verifier honours `mode`; compiler samples updated and extended; add a `mention` trigger to the recording's labels (the cup draw, talked about several times) | unit: validation and prompt; compiler samples ≥ 18 of 20 (paid, about $0.10) | `prefilter`, `rejudge` with `--compile`, **merged with 6** |
| 8 | `reroute` and `hype` harnesses | unit on stored-row fixtures | used by the follow-ups |
| 9 | A second, non-sport recording (20–30 minutes of a keynote or talk show that includes a recap), labeled | — | `rejudge`, before the prompts are called done |

**Accepting a prompt or compiler change**, fixed before any result is seen: in every repeat, precision and recall are each at least the baseline's median, and no labeled occurrence that the baseline found in most repeats is missed.

**Rows 6 and 7 are accepted together.** Without player names, the chunk that raised the recording's first alert no longer passes the prefilter, so dropping them costs that alert unless the context change gets the earlier chunk a `yes`.

The planted-instruction tests show where context text is put, not that a real model resists it; a stub can't. Success on the stored recording is not proof either: the rules were written after reading its failures, and one football match can't validate them. That is what row 9 is for.

**Follow-ups, deliberately not changed here:** confidence thresholds; routing every `yes` to the confirmer; keeping a trigger armed after a pass, and a semantic or audio second pass; the cooldown floor; hype formula and thresholds; the alert quote cut at a chunk boundary; more labeled sets (a launch, a high-chat stream, a news or talk show).

## Open questions

- Whether "tell me when X" means every time (assumed here). It changes what counts as a hit.
- Whether an alert up to 60 s late counts as right, with speed reported separately (assumed here).
- When the M2 and M3 read endpoints (`/streams/{id}`, `/timeline`, `/hype`) start needing a token: proposed M5, when the web app reads them per user.
- Whether 120 s is a long enough cooldown floor for events that run several minutes (the evals show it).
- Whether a 5–15% prefilter pass rate holds on talk-heavy streams with broad keywords (the evals report it).
- Real calibration of 0.85 / 0.50 / 0.70 and of the hype gates, once three labeled sets exist.

## Slices

Each slice is a sub-issue with its done-when check, taken from [IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md).

| Slice | Issue | Area | Builds | Needs |
|---|---|---|---|---|
| Users, auth and follows | #47 | platform | `users`, `follows`; `stakeout_shared.auth`; auth dependency; `just token`; follow endpoints; token on `POST /v1/streams` | — |
| Trigger compiler | #48 | triggers | `compiler` role and prices; prompt and validation; `just eval-compiler` with 20 samples | — |
| Trigger API | #49 | triggers | `triggers`; create, list, edit, pause, delete; draft → active | Users, auth and follows; Trigger compiler |
| Cascade: prefilter and verifier | #50 | triggers | triggers worker; `verifier` role; prefilter; batching; `trigger_evaluations` | Trigger API |
| Alerts and dedupe | #51 | triggers | `alerts`; fire transaction; one-shot and cooldown; `Alert` contract; Twitch deep link; expiry on stream end; `GET /v1/alerts` | Cascade: prefilter and verifier |
| Confirmer escalation | #52 | triggers | `confirmer` role; routing thresholds | Alerts and dedupe |
| Telegram bot commands | #53 | delivery | bot process; `/start`, `/follow`, `/unfollow`, `/alert`, `/triggers`, `/settings` | Trigger API |
| Telegram delivery and feedback | #54 | delivery | delivery worker; `alert_deliveries`; alert messages; 👍/👎; `feedback` and its endpoint | Alerts and dedupe; Telegram bot commands |
| Web push | #55 | delivery | `push_subscriptions`; push endpoints; VAPID; sending; `/dev/push` | Alerts and dedupe |
| Hype alerts | #56 | triggers | `HypePoint` contract; follow alert settings; rise detection; flood control | Alerts and dedupe |
| Automatic alerts | #57 | triggers | `Moment` contract; peak-hype gate; shared flood control | Hype alerts |
| Trigger scoring | #58 | evals | `triggers` labels; run setup; metrics; thresholds; stub adapters; synthetic `ci` check; `replay-clean` additions | Alerts and dedupe |
| Trigger evals workflow | #59 | evals | `workflow_dispatch` workflow; `replay-push`/`replay-pull`; private R2 bucket; cost summary | Trigger scoring |

**Waves:**

1. Users, auth and follows ∥ Trigger compiler.
2. Trigger API.
3. Cascade ∥ Telegram bot commands.
4. Alerts and dedupe.
5. Confirmer escalation ∥ Telegram delivery and feedback ∥ Web push ∥ Hype alerts ∥ Trigger scoring; then Automatic alerts after Hype alerts, and the Trigger evals workflow after Trigger scoring.

Confirmer escalation waits for Alerts and dedupe because both edit the fire path. In wave 5 the triggers-worker slices (Confirmer escalation, Hype alerts) keep to separate handler modules; the second migration to merge in a wave is re-chained and re-checked as in M2 and M3.

**Manual task before Trigger scoring's done-when:** at least three real replay sets labeled with trigger occurrences, including negative triggers, and their media pushed to the R2 bucket.
