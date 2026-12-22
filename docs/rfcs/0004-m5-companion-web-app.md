# RFC 0004: Companion web app

> **Status:** Accepted · **Date:** 2026-12-16 · **Milestone:** M5 · **Feature:** Companion web app (#60)

## Problem

M4 ends with alerts in Telegram and a browser push from a dev page, but no way to see the timeline or the hype graph except through raw API calls. M5 is the companion web app:

- sign-in with Google or a magic link, landing on the same accounts Telegram creates;
- paste a link, see the stream, follow it and set plain-English triggers in under a minute;
- a live timeline of moments and a hype graph across the whole stream, updating without refresh;
- control over which alerts go where: web push opt-in, Telegram linking from the web, per-stream channels;
- an installable PWA that shares its service worker with push.

**Demo:** watch a stream's timeline and hype graph update live in the browser.

**For:** viewers on a phone or a laptop beside the stream; Telegram users who want the timeline too.

**Out of scope:** "What did I miss?", ask-anything and recaps (M7); an alerts history page; account deletion; zooming the hype graph; offline use beyond a fallback page; native apps; the extension pairing with the web app (M6 reuses the linking pattern); production hosting of the web app (M7 deploy).

M5 changes no M4 decision. It answers RFC 0003's open question on the read endpoints (§3).

---

## 1. Sign-in and accounts

### Auth.js

Auth.js v5 (`next-auth`) in the web app, with two providers:

- **Google.** Links to an existing account with the same email (`allowDangerousEmailAccountLinking`), and the `signIn` callback refuses a Google profile whose `email_verified` is not true. Magic link already proves an address, so a user who signed up by email and later uses Google lands on the same account, and nobody can claim an address they don't control.
- **Magic link** through the Nodemailer provider over SMTP: links last 15 minutes and are single use.

| Environment | `EMAIL__SMTP_URL` | Sends to |
|---|---|---|
| Local and CI | `smtp://localhost:1025` | Mailpit, a container in `infra/docker-compose.yml` with an inbox at `:8025` and an HTTP API the end-to-end tests read |
| Production | Resend's SMTP endpoint with its API key | real inboxes (free tier: 3,000 emails a month) |

One transport, so dev and CI exercise the same sending code as production. `EMAIL__FROM` sets the sender.

**Sessions** use the JWT strategy: an encrypted cookie signed with `AUTH_SECRET`, lasting 30 days and renewed at most daily on use. There is no sessions table. The session's `sub` is our `users.id`.

### Where accounts live

Python owns every table and the API stays the only writer of `users`. Auth.js gets a small **custom adapter** in the web app whose methods call internal API endpoints:

| Adapter method | Endpoint |
|---|---|
| `createUser` | `POST /internal/auth/users {email, email_verified_at}`: finds or creates by email through the shared user function Telegram's `/start` uses |
| `getUser`, `getUserByEmail` | `GET /internal/auth/users/{id}`, `GET /internal/auth/users?email=` |
| `getUserByAccount` | `GET /internal/auth/users?provider=&provider_account_id=` |
| `updateUser` | `PATCH /internal/auth/users/{id} {email_verified_at}` |
| `linkAccount` | `POST /internal/auth/identities {user_id, provider, provider_account_id}`, idempotent |
| before a magic link is sent | `POST /internal/auth/magic-links {email, client_ip}`: 204, or 429 once an address has had 5 or an IP 30 in 15 minutes, counted in Redis whether or not an account exists |
| `createVerificationToken`, `useVerificationToken` | `POST /internal/auth/verification-tokens`, `POST /internal/auth/verification-tokens/use` (one `DELETE … RETURNING`, so a link works once) |

- **Service token:** each internal call carries a JWT minted by the web server: HS256 with `AUTH__JWT_SECRET`, `aud = "stakeout-internal"`, `sub = "web"`, 60 seconds. The internal router accepts only that audience and user routes accept only `stakeout-api`, so neither kind of token works on the other's routes. `stakeout_shared.auth` gains an audience argument (default `stakeout-api`). In production the reverse proxy also keeps `/internal` off the internet.
- **Tables** (one migration, in the slice that builds them):
  - `users` gains `email` (text, nullable, unique, stored lowercase) and `email_verified_at` (timestamptz, nullable). No names or avatars: the UI shows the email.
  - `auth_identities`: `id`, `user_id`, `provider` (`google`), `provider_account_id`, `created_at`; unique on (`provider`, `provider_account_id`). OAuth access tokens are not stored, since we never call Google's APIs.
  - `auth_verification_tokens`: `id` (UUIDv7), `identifier` (the email), `token` (Auth.js hashes it before the adapter sees it), `expires_at`; unique (`identifier`, `token`). Expired rows are deleted when a new token is created.

*Alternatives:* the adapter writing Postgres directly from TypeScript (fewer hops, but untyped SQL against a schema Python owns); the stock `@auth/pg-adapter` (its own users, accounts and sessions tables with serial ids and fixed names, mapped onto ours and outside Alembic).

### API tokens: the bridge

[ADR-0006](../adr/0006-web-app-calls-the-api-with-short-lived-tokens.md). The web app mints the API's existing HS256 JWTs from the Auth.js session, and the browser calls the API directly.

- **Claims** as RFC 0003 §1: `sub` (our user id), `iat`, `exp`, `aud = "stakeout-api"`. They're minted with `jose` in one server-only module, `apps/web/lib/api-token.ts`.
- **Lifetime:** 10 minutes.
- **Server side:** Server Components and route handlers mint a token per request and call the API.
- **Browser:** `GET /api/token`, a same-origin route handler, reads the session and returns `{token, expires_at}`, or `401` without a session. The client keeps the token in memory only (never `localStorage`), refreshes it a minute before expiry, and on a `401` from the API refreshes once and retries. If the refresh itself is refused, it sends the user to `/signin`.
- **Sign-out** clears the session cookie; tokens already minted lapse within 10 minutes.
- **CORS:** the API allows the origins in `API__CORS_ORIGINS` (default `http://localhost:3000`) with the `Authorization` and `Last-Event-ID` headers, and no cookies.

---

## 2. Linking Telegram

One flow, started from the web, which also covers Telegram-first users.

1. Settings → **Connect Telegram** → `POST /v1/telegram/link` → `{url, expires_at}`. The code is 24 random bytes in base64url (32 characters, within Telegram's 64-character `start` limit). It lasts 10 minutes, is single use, and only its SHA-256 is stored. The URL is `https://t.me/<TELEGRAM__BOT_USERNAME>?start=<code>`, so Telegram sends `/start <code>` with one tap.
2. The bot's `/start <code>` changes nothing yet. Anyone can send their own link to someone else, so where linking would connect or merge, the bot names the web account by its email, says what will move, and offers a **Connect** button.
3. **Connect** calls a shared function, `link_telegram(code, telegram_user_id, chat_id)`, in `stakeout_shared`. Like user creation, it runs without a user token: the bot holds the only proof of the Telegram identity.

The other cases are answered on `/start`, with no button.

| The Telegram identity… | Result | Bot says |
|---|---|---|
| belongs to no user | attached to the web user W | "Connected to your Stakeout account." |
| already belongs to W | nothing changes | "Already connected." |
| belongs to a Telegram-only user T | T is merged into W (below) | "Connected. 3 streams and 5 alerts moved to your account." |
| belongs to a user with an email or Google identity | refused | "This Telegram account is connected to another Stakeout account. Disconnect it there first." |
| code unknown, used or expired | refused | "That link has expired. Open Settings in Stakeout and press Connect Telegram again." |

If W was already linked to a different Telegram account, the new one replaces it.

### The merge

One transaction, locking both users' `follows`, then `triggers`, then `users` rows, each in id order. That is the order an alert being written takes them in (it locks its follow or trigger, then its user through the foreign key). A merge that still loses a race is retried.

- **Follows:** T's follows on streams W doesn't follow move to W. Where both follow a stream, W's follow and settings win, and T's triggers move onto it; triggers that would push W past 10 `active` or `paused` triggers on that stream move as `draft`, so they're kept but not evaluated. T's follow is then deleted.
- **Triggers, alerts, feedback, push subscriptions** move to W. An automatic or hype alert that would collide with one W already has (same moment, or same hype window) is a duplicate of it and is deleted with its feedback. Its records of what was sent move to W's alert first, so that alert isn't sent to the same place again. A moment rating that collides with W's keeps W's.
- **T is deleted**; W gets T's `telegram_user_id` and `telegram_chat_id`.
- The function returns the counts the bot reports.

**Disconnect:** `DELETE /v1/telegram` clears W's Telegram columns. A later `/start` in that chat creates a fresh Telegram-only user.

*Alternatives:* a bot-side `/link` printing a code to type into the web app (a second flow for the same result); refusing to link when T has data (Telegram-first users would lose their setup); dropping T's data (surprising).

---

## 3. Stream API changes

- **Reads need a token.** `GET /v1/streams/{id}`, `/timeline` and `/hype`, and every new endpoint below, require a token but not a follow: a signed-in user can look at any stream before deciding to follow. This answers RFC 0003's open question. The eval runner already holds a minted token and sends it on these reads too.
- **`GET /v1/me`** → `{id, email, telegram_connected}`, for the account menu and Settings.
- **`POST /v1/streams/preview {url}`** resolves the link and reads platform metadata through the same `resolve` as registration, without inserting a row or requesting capture. It returns `{stream_id, platform, title, live, capture_enabled, stream: {id, followers, following} | null}`, where `stream` is set only when we already know it. An offline stream or a disabled platform is reported in the body rather than as an error, so the card can explain it; an unsupported link is `422 STREAM_URL_UNSUPPORTED`. Since each preview calls the platform, it's limited to 30 per user per minute (`429 PREVIEW_LIMIT`).
- **`/timeline`** gains `order` (`asc`, the default and what the eval runner uses, or `desc`) and `start_at` (seconds): a `desc` page starts at the newest moment starting at or before `start_at`, an `asc` page at the first moment starting at or after it. The cursor works in either order. Items gain `my_rating` (+1, −1 or null), the caller's own vote.
- **`/hype`** gains `bucket` (seconds, a multiple of 10, from 10 to 600): one point per bucket, carrying the **maximum** score in it, since peaks matter and an average hides them. `window_start` and `window_end` are the bucket's bounds. The 2,000-point limit applies after bucketing.
- **`POST /v1/moments/{id}/feedback {rating}`**: `1` or `-1` stores the vote in `feedback` (RFC 0003 §7, `channel = web`); `0` removes it.

---

## 4. Live stream events

### Endpoint

`GET /v1/streams/{id}/events` is a `text/event-stream` with three event types:

| Event | From the bus | Data |
|---|---|---|
| `moment` | `Moment` on `stakeout.understanding.moment` (new or extended) | the `/timeline` item shape, without `my_rating` |
| `hype` | `HypePoint` on `stakeout.understanding.hype` | `{window_start, window_end, score}` |
| `status` | `CaptureEnded` on `stakeout.capture.ended` | the `GET /v1/streams/{id}` shape |

- A keep-alive comment is sent every 15 s, and `retry: 3000` on connect. Responses set `Cache-Control: no-cache` and `X-Accel-Buffering: no`.
- **Auth:** a bearer token checked at connect. Every connection is closed after **15 minutes**, so the client reconnects with a fresh token, and a token that lapsed or a user signed out can't hold a stream open.
- **Caps:** at most **10** open connections per user per API process; an 11th closes that user's oldest, which is first sent `evicted` so it doesn't reconnect and close the next one. It reconnects when its tab is used again.
- The event models are declared in the API so they appear in its OpenAPI schema and in the generated TypeScript client.

### Fan-out: one shared reader per process

[ADR-0007](../adr/0007-one-bus-reader-per-api-process-for-live-events.md). The three bus streams carry every live stream's traffic, so each API process runs one background task, started in the app's lifespan:

- `XREAD BLOCK` (no consumer group, since every process needs every message) over the three streams, from `$` when it starts.
- Each message is handed to the in-memory queues of the connections watching its `stream_id` (the canonical id on the bus). Nobody watching: skipped, with no database read.
- A `moment` message loads its row and hype once, through the same function `/timeline` uses, however many connections receive it. The `Moment` contract doesn't grow. `status` reads the stream row once.
- Each connection's queue holds 256 events. When it's full, that client is too slow: its connection is closed and it resumes like any reconnect.
- If the reader fails, it logs, waits a second and continues from its last id. A connection never sees the reader's errors.

*Alternatives:* an `XREAD` per connection (Redis work grows with viewers times all traffic, plus a Redis connection each); per-stream pub/sub channels published by the workers (a new publish in two workers, and pub/sub keeps no history to resume from).

### Initial load, resume and reset

- **The first load is REST.** The client opens the event stream first, then loads `/timeline` and `/hype`, and merges by key (`moment_id`; hype `window_start`). An event that arrives before, or again after, its REST copy is a harmless upsert.
- **The event id** is the Redis entry id of the bus message.
- **Resume:** on reconnect with `Last-Event-ID`, the API reads each of the three bus streams with `XRANGE` from 5 s before that id (`XREAD` batches can interleave streams slightly out of order, and replaying a few seconds twice is harmless), filtered to the stream, and then joins live. The connection registers for live events before the replay, so nothing falls between the two.
- **Reset:** a `Last-Event-ID` older than **10 minutes**, past bus retention or malformed gets one `reset` event; the client reloads by REST and carries on live.

### Capacity

One API process (one uvicorn worker) holds **1,000** connections spread over 20 streams and delivers each bus message to every watcher within **1 s at p95**. `just sse-load` proves it on demand, never per PR: it registers synthetic streams, opens the connections with minted tokens, publishes fake `Moment` and `HypePoint` messages, and reports publish-to-receive latency.

---

## 5. Web app

### Layout and rendering

Next.js App Router in `apps/web`.

| Route | What |
|---|---|
| `/` | Signed out: what Stakeout does and a sign-in button. Signed in: the paste box and the streams you follow with their live status. |
| `/signin`, `/signin/check-email` | Google button and email form; "check your inbox" |
| `/streams/[id]` | Stream header (title, platform, live or ended, follow), hype graph, triggers panel, timeline |
| `/settings` | Email, push on this device, Telegram connect or disconnect, sign out |

- **Server Components** render first loads (follows, the stream page's first timeline page and hype series) by calling the API with a server-minted token, and seed the client cache.
- **Client Components:** the timeline, hype graph, forms and toggles.
- **Mutations and live updates** are client-side through **TanStack Query**: optimistic toggles, refetch on focus, and one cache that SSE events update.
- **API client:** `packages/api-client` holds TypeScript types generated by `openapi-typescript` from the API's OpenAPI schema, and a small `createClient(getToken)` on `openapi-fetch`. `just gen-api-client` writes the schema from the app object (`app.openapi()`, no server running) and regenerates; the generated file is committed and CI fails when it's stale. There's no runtime validation: it's our own API with checked types.
- **Events:** a fetch-based SSE client (the `eventsource` package with a custom fetch) inside one hook, `useStreamEvents(streamId)`, which sends the bearer token and `Last-Event-ID`, reconnects with backoff (1 s doubling to 30 s, with jitter), handles `reset`, and writes into the Query cache.
- JSON Schema → TypeScript for `packages/contracts` still waits for its first TypeScript consumer, the extension (M6).

### Add and follow

Done when a user goes from a link to active triggers in under a minute.

1. Paste a link on `/` → `POST /v1/streams/preview` → a card with the title, platform, live or offline, and how many follow it (~2 s).
2. **Follow** → `POST /v1/follows` (registers the stream and starts capture if needed) → `/streams/[id]` opens with the trigger box focused.
3. Type plain English → `POST …/triggers` → the draft shows its `summary`, keywords and kind (one-shot or repeating, which the user can change) → **Save** activates it. `unsupported` shows the compiler's reason under the box.
4. A "When it gets exciting" chip is the hype-alert toggle. Automatic alerts and the channels sit in the stream's settings sheet (§6).

Triggers list on the same panel with pause, resume, edit and delete. The 10-trigger and compile limits show the API's messages.

### Live timeline

- **Order:** newest first by `stream_time_start`, ties by moment id, never by arrival.
- **Updates:** a `moment` event upserts by `moment_id`. An extend updates its card in place (end time, title) with a brief highlight, and moves it only if its start changed. A late moment slots into its `stream_time` position quietly.
- **Scroll:** at the top, new cards appear live; scrolled down, a "3 new moments" pill appears and the list never jumps. Older moments load on scroll (`order=desc` with the cursor).
- **Card:** stream time in mono (`1:02:13`), kind, title, detail, the first evidence quote, a hype badge, 👍/👎 (`my_rating`), and the deep link: "Watch at 1:01:43" on YouTube; "Open channel · 12 min ago" on Twitch (RFC 0003 §5); none for raw HLS.

### Hype graph

- **Data:** the client picks the smallest `bucket` that keeps the whole stream under about 1,000 points (10 s up to ~2.7 hours, then 20 s, 30 s and so on), loads it once, and folds each live `hype` event into the last bucket by max. When the stream crosses the next size, it refetches at the coarser bucket. The whole stream is always shown; there's no zoom.
- **Chart:** uPlot (canvas, small, built for live time series) in one React wrapper, coloured from the theme's CSS variables.
- **Peaks:** local maxima at or above 60 and at least 2 minutes apart, found client-side and marked.
- **Tap to jump:** tapping the chart or a peak selects ±60 s around that `stream_time`. The timeline scrolls to and highlights the moments overlapping it, loading their page with `start_at` if needed, or says "No moments here" and offers the nearest.
- On phones the chart is a sticky strip above the timeline.

### PWA

- **Manifest:** name, short name, icons at 192 and 512 px plus maskable, `display: standalone`, start URL `/`, and theme and background colours from the dark theme.
- **Service worker:** a hand-written `public/sw.js`, registered once and shared by install and push. It handles `push` (shows the notification), `notificationclick` (focuses an open window or opens the alert's `url`) and an offline fallback page. No precaching.
- **"Installs" means:** the install prompt appears and the app opens standalone in Chrome on desktop and Android, and Add to Home Screen works on iOS Safari.

### Visual design

- **System:** shadcn/ui on Tailwind v4, one restrained theme. Dark first, since people glance at it beside a stream, often at night; light follows the system setting. Neutral greys, one accent used only for live and hype, Geist Sans and Geist Mono (stream times in mono with tabular figures). Framer Motion only for cards entering and updating, off under reduced motion. Mobile first at 375 px.
- **Done when:**
  - the owner approves screenshots of sign-in, add and follow, the stream page and settings, at 375 px and 1,280 px, in both themes;
  - Lighthouse accessibility is at least 95 and the app is installable;
  - every flow works by keyboard;
  - nothing scrolls sideways at 375 px.

---

## 6. Notification settings

Done when users control which alerts go where.

- **Per-stream channels:** `follows` gains `push` and `telegram` (boolean, default true). `PATCH /v1/follows/{stream_uuid}` accepts them.
- **Delivery honours them at send time:** a channel that's off for the alert's follow is recorded `skipped` in `alert_deliveries` and not sent. An alert with no follow left (unfollowed since) is skipped too.
- **The stream's settings sheet:** automatic alerts (on, off, or "only while I have no triggers", the null of RFC 0003 §2), hype alerts, push, and Telegram. Telegram is disabled, with a Connect Telegram link, while the account has none.
- **Push opt-in** is never asked on page load. It's offered right after a user's first follow ("Get alerts on this device?") and as a per-device switch in `/settings`, using M4's `GET /v1/push/key` and the subscription endpoints. Outside the installed app on iOS, the switch says "Add to Home Screen to get alerts here".
- **Push payload:** gains `stream_id` (our stream UUID; additive). A notification with no deep link (raw HLS) opens `/streams/{stream_id}`.
- **`/dev/push` goes:** its page, service worker, route and `PUSH__DEV_PAGE` are deleted.

*Alternatives:* a kind × channel table (hype to push only, triggers to both: more control than anyone has asked for, and still additive later); channels per account only (not per stream, as the plan asks).

---

## 7. Tooling, CI and local development

- **Workspace:** `pnpm-workspace.yaml` covering `apps/*` and `packages/*`; in M5 only `apps/web` and `packages/api-client` exist. Node 24 LTS in `.nvmrc` and `engines`; pnpm pinned through `packageManager` (corepack).
- **Tools:** TypeScript `strict`; ESLint flat config with `next/core-web-vitals` and typescript-eslint; Prettier with the Tailwind class-sorting plugin; Vitest with Testing Library (jsdom); Playwright (Chromium).
- **`just`:** `lint`, `fmt`, `typecheck` and `test` cover both languages; plus `gen-api-client`, `web-e2e` and `sse-load`. `pnpm install` joins the setup steps in the README.
- **CI:** a `typescript` job behind a path filter: frozen-lockfile install, lint, format check, typecheck, Vitest, `next build`. A `web-e2e` job (below) runs on web or API changes. A drift check for `packages/api-client` joins the contracts job. The `ci` gate waits on all of them.
- **Local dev:** `just dev` stays the one command.
  - Mailpit joins `infra/docker-compose.yml`, and `mprocs.yaml` gains a `web` pane (`pnpm --filter web dev`, port 3000).
  - The web app reads the root `.env`: its scripts load `../../.env`, so `AUTH__JWT_SECRET` exists once and both languages sign and verify with it.
  - New keys in `.env.example`: `AUTH_SECRET`, `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET`, `EMAIL__SMTP_URL`, `EMAIL__FROM`, `NEXT_PUBLIC_API_URL`, `API__CORS_ORIGINS`, `TELEGRAM__BOT_USERNAME`.

---

## Effects on other stages

- **Contracts:** none new. The `Moment`, `HypePoint` and `CaptureEnded` bus messages gain a reader (the API).
- **Tables:** `users` gains `email` and `email_verified_at`; new `auth_identities`, `auth_verification_tokens` and `telegram_link_codes` (`id`, unique `code_hash`, `user_id`, `expires_at`, `used_at`, `created_at`); `follows` gains `push` and `telegram`. Each lands with the slice that first needs it.
- **API:**
  - new: `/internal/auth/*`, `GET /v1/me`, `POST /v1/streams/preview`, `GET /v1/streams/{id}/events`, `POST /v1/moments/{id}/feedback`, `POST` and `DELETE /v1/telegram`;
  - changed: `/timeline` (`order`, `start_at`, `my_rating`), `/hype` (`bucket`), `PATCH /v1/follows` (channels), reads now need a token, CORS;
  - removed: `/dev/push`.
- **Workers:** the bot's `/start` accepts a code and its Connect button links; the delivery worker checks per-stream channels; the push payload gains `stream_id`.
- **Settings (new):** `API__CORS_ORIGINS`, `TELEGRAM__BOT_USERNAME`, `EMAIL__*` (web), `AUTH_*` (web); `PUSH__DEV_PAGE` goes.
- **Processes:** the web app in mprocs; Mailpit in Compose.
- **Cost:** none per stream. Resend is free at beta volume.
- **Docs:**
  - DESIGN: §10 (new tables), §11 (auth, charts, Mailpit), §14 (Playwright per PR);
  - CONVENTIONS: Node 24, Mailpit in the local stack, the TypeScript API client, CI jobs;
  - IMPLEMENTATION_PLAN: the M5 note;
  - ADR-0006 and ADR-0007.

## Testing

- **Unit (pytest):** token audiences (an internal token refused on user routes and the reverse); link-code expiry and single use; the merge rules (overlapping follows, the trigger limit, colliding alerts and votes); hype bucketing by max; timeline `order` and `start_at` paging; resume and reset decisions from a `Last-Event-ID`.
- **Unit (Vitest):** the timeline merge reducer (insert, extend, late moment, duplicate), bucket choice, peak finding, token refresh timing, SSE reconnect and backoff.
- **Component (Vitest + Testing Library):** moment card (each deep-link case), trigger draft review, the settings sheet.
- **Integration (Testcontainers):**
  - the internal auth endpoints driven the way the adapter drives them;
  - `/start <code>` linking and merging against a real database;
  - SSE: one bus message reaching two connections on one stream and none on another, a resume replaying a gap, `reset` on an old id, overflow closing a slow client, the 15-minute close;
  - delivery skipping a channel that's off;
  - migrations with `alembic upgrade head` then `alembic check`.
- **End to end (Playwright, every PR, $0):** CI starts Postgres, Redis, MinIO and Mailpit, the API with stub models, and the web app.
  - Sign in by magic link: the test reads the email from Mailpit's API, so there's no test-only bypass.
  - Paste a link (a local HLS fixture, since CI can't reach YouTube; no capture worker runs), follow, then create and save a trigger, all timed under 60 s.
  - A `Moment` published on the bus appears on the stream page within 5 s without a refresh, and a `HypePoint` updates the chart.
- **On demand:** `just sse-load`; Lighthouse; Google sign-in by hand; install on Chrome desktop, Android and iOS; one timed run of add and follow on a real live stream, then watching its timeline and hype graph update and receiving an alert by push and Telegram.

## Open questions

- Where the web app is hosted in production (Vercel or the VPS beside the API). Direct API calls keep both open; settled with the M7 deploy.
- Whether the 10-minute resume window is right once real reconnect patterns are seen.
- Whether peaks at 60 and 2 minutes apart look right on real streams; tune by eye during the design review.

## Slices

Each slice is a sub-issue with its done-when check, taken from [IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md).

| Slice | Issue | Area | Builds | Needs |
|---|---|---|---|---|
| Web workspace and CI | #61 | platform | pnpm workspace; Next.js skeleton; Tailwind v4, shadcn theme and fonts; ESLint, Prettier, Vitest; `typescript` CI job; `packages/api-client` with `just gen-api-client` and drift check; `web` mprocs pane; Node 24 | — |
| Accounts for web sign-in | #62 | platform | `users.email` and `email_verified_at`; `auth_identities`; `auth_verification_tokens`; audience in `stakeout_shared.auth`; `/internal/auth/*`; `GET /v1/me`; CORS; tokens required on reads (eval runner updated) | — |
| Stream preview | #63 | capture | `POST /v1/streams/preview`; preview rate limit | — |
| Live stream events | #64 | delivery | shared bus reader; `GET /v1/streams/{id}/events`; resume and reset; caps; event models in OpenAPI; `just sse-load` | — |
| Per-stream alert channels | #65 | delivery | `follows.push` and `telegram`; `PATCH` fields; delivery skips; push payload `stream_id` | — |
| Telegram linking | #66 | delivery | `telegram_link_codes`; `POST` and `DELETE /v1/telegram`; `TELEGRAM__BOT_USERNAME`; `/start <code>`; `link_telegram` and the merge | — |
| Web sign-in | #67 | web | Auth.js with Google and magic link; custom adapter; Mailpit in Compose; sign-in pages; `/api/token`; server token minting; client token store; Playwright harness and `web-e2e` CI job, with sign-in through Mailpit | Web workspace and CI; Accounts for web sign-in |
| App shell and PWA | #68 | web | layout, navigation, account menu; signed-out landing; follows home; manifest and icons; `sw.js` with offline page; registration | Web sign-in |
| Add and follow | #69 | web | paste box; preview card; follow; stream page header and status | Stream preview; App shell and PWA |
| Triggers in the web app | #70 | web | trigger box, draft review, save, kind override, list with pause, resume, edit and delete; hype chip; the under-a-minute Playwright test | Add and follow |
| Live timeline | #71 | web | `/timeline` `order`, `start_at` and `my_rating`; moment cards; `useStreamEvents`; merge reducer; new-moments pill; Playwright live-update test | Live stream events; App shell and PWA |
| Moment feedback | #72 | web | `POST /v1/moments/{id}/feedback`; 👍/👎 on cards | Live timeline |
| Hype graph | #73 | web | `/hype` `bucket`; uPlot chart; live folding; peaks; tap to jump; Playwright hype test | Live timeline |
| Notification settings | #74 | web | stream settings sheet; push opt-in after first follow and in `/settings`; `sw.js` push and click handlers; Connect and Disconnect Telegram; `/dev/push` removed | Per-stream alert channels; Telegram linking; App shell and PWA |

**Waves:**

1. Web workspace and CI ∥ Accounts for web sign-in ∥ Stream preview ∥ Live stream events ∥ Per-stream alert channels ∥ Telegram linking (at most four at a time).
2. Web sign-in.
3. App shell and PWA.
4. Add and follow ∥ Live timeline ∥ Notification settings.
5. Triggers in the web app ∥ Moment feedback ∥ Hype graph.

Wave 1's three migrations (accounts, channels, link codes) are re-chained in merge order and re-checked, as in M4. Wave 5's three slices all touch the stream page: Moment feedback keeps to the card, Hype graph to the chart and its jump, and Triggers to the triggers panel.

**After the slices:** a design review on the feature branch (the screenshots, Lighthouse and keyboard checks in §5) before the audit.

**Manual tasks:** a Google OAuth client with redirect URI `http://localhost:3000/api/auth/callback/google` (before Web sign-in's done-when); the bot's username in `.env` (before Telegram linking); a Resend key and verified sender domain (only before the production deploy).
