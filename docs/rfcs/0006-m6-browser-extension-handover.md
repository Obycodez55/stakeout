# RFC 0006: Browser extension and source handover

> **Status:** Accepted · **Date:** 2026-12-26 · **Milestone:** M6 · **Feature:** Browser extension and source handover

## Problem

Stakeout has one way to watch a live stream: its own server. If the platform blocks it, the pipeline keeps failing or someone uses the kill switch, the timeline stops and followers aren't told.

M6 adds a second way. A Chrome extension captures the sound of a stream the user already has open, and takes over when the server stops.

**Demo:** switch server capture off mid-stream; the extension takes over and the timeline keeps going.

**For:** people who watch, or could leave open, a stream on a computer with Chrome. Everyone else following that stream benefits too.

**Out of scope:**

- Sites other than YouTube and Twitch. Any-site capture needs private timelines first, because any signed-in user can read any timeline today.
- Video frames. Nothing reads them until vision (M7), and Chrome captures the whole tab, including account pictures and typed text.
- Push or Telegram alerts to followers when a stream is lost (a separate issue).
- Joining a moment that a handover cuts in two.
- The Chrome Web Store listing (M7 beta), and Firefox and Safari.

---

## 1. What the user sees

1. **Connect once.** The extension opens a Stakeout page, and the user presses **Connect this browser**.
2. **Open a live stream** on YouTube or Twitch and click the extension. The popup shows the stream and **Watch this for me**.
3. **Click it.** The user follows the stream, and capture starts in that tab.
4. **The popup says who is watching:**

| State | Popup |
|---|---|
| Server is watching | "On standby. The server is watching, and nothing is being uploaded." |
| This browser is watching | "Your browser is watching for everyone following this stream." |
| Can't use this tab | What to fix: "Paused. Go back to live to keep watching." |
| Offline | "Reconnecting…" |

A badge on the extension icon shows the same state, and Chrome shows its own capture indicator on the tab.

- **Quiet mode** silences the tab for the user while capture continues. It's off by default and can be switched at any time.
- **One stream per person.** Clicking on a second stream, in any browser, asks whether to switch.
- **When capture stops** without the user asking, a desktop notification says why: the tab closed, the browser went offline, or the player was paused for more than 60 s.

---

## 2. Connecting a browser

1. The extension makes a random nonce and opens `<web>/extension/connect#<nonce>`.
2. The page needs a signed-in user. It shows their email and **Connect this browser**.
3. The page calls `POST /v1/browsers {name}` and receives `{id, key}`. The key is 32 random bytes, shown once.
4. It passes the key and nonce to the extension with `chrome.runtime.sendMessage`. The extension accepts them only from the web app's origin and only with the nonce it made.
5. The extension swaps its key for a normal 10-minute API token at `POST /v1/browsers/token`, whenever it needs one.

- **Table `browsers`:** `id`, `user_id`, `name`, `key_hash` (SHA-256), `created_at`, `last_used_at`, `revoked_at`.
- **Settings** lists connected browsers, each with **Disconnect** (`GET /v1/browsers`, `DELETE /v1/browsers/{id}`). A disconnected browser can't get new tokens, and its open connection is closed within 60 s.
- The manifest carries a fixed public key, so the extension's id is the same on every machine. The web app only talks to that id.

*Alternative:* using the web app's session cookie. No connect step, but signing out would end a running capture, and one browser couldn't be disconnected alone.

---

## 3. Capturing the tab

`chrome.tabCapture` gives a stream id after the user's click. An offscreen document uses it, because a service worker is shut down when idle and can't hold media.

- **Sound:** resampled to 16 kHz mono and cut into exact 80,000-sample chunks (5.0 s), as on the server.
- **Memory:** the last **60 s** are kept as raw samples (about 2 MB), and nothing is written to disk.
- **Upload:** each chunk is a self-contained Ogg Opus file at 64 kbit/s, about 42 KB, or 30 MB an hour. The API decodes it to the WAV every consumer already reads and refuses a chunk that isn't the length it claims.
- **Playback:** Chrome mutes a captured tab, so the extension plays the sound back. Quiet mode sets that volume to zero.

### Only live playback counts

A content script reads the player every second. Sound is usable only when the player is:

| Check | YouTube | Twitch |
|---|---|---|
| Playing | `video.paused` is false and its time advances | same |
| At the live edge | within 60 s of live by the player's own progress figures (the video element's seekable range runs about an hour past live) | the page is the channel, not a recording |
| Audible | not muted, volume above 0 | same |
| Not in an ad | no ad marker on the player | no ad label on the page |

An unusable tab stops sending and says why. The missing stretch becomes a gap unless another source fills it. The checks live in one module per site, since they'll break when a site changes its page.

### Prototype results

A throwaway extension captured tabs in quiet mode, in Chrome for Testing on macOS. The first row is a local page that streams video the way the sites' players do, so it tests Chrome alone.

| Page | In the background | Minimized |
|---|---|---|
| Local streaming page | 344 s: normal speed, no silent second | 40 s: the same |
| Twitch, two streams | One played normally for about 3.5 minutes, then its player reset itself and stayed paused. The other kept pausing on a slow connection | Played normally for 15 s in a short run; the long runs had already paused |
| YouTube | **Not shown.** The player kept pausing itself during ads or soon after starting, once with no capture running at all | Not shown |

- **Chrome doesn't slow a captured tab,** even past 5 minutes. The page is told it's visible for as long as it's captured.
- **The capture never stopped by itself.** Every silence was a player that had paused.
- **Players do stop by themselves,** so the live-playback checks matter as much as the capture. Twitch also dropped as low as 160p, which doesn't matter while only sound is captured.
- **Still to prove:** an hour of quiet mode on each site, in a normal signed-in Chrome. That's part of the tab capture slice, and it comes before any arbiter work relies on it.

---

## 4. The connection

One WebSocket per browser, `/v1/ingest`, held by the API.

- The first message carries the token, since a browser can't set headers on a WebSocket and a token doesn't belong in a URL. It must arrive within 5 s. Later messages renew the token before it expires.
- **Text messages** are JSON, with schemas in `packages/contracts`. This is the contracts' first TypeScript consumer, so `just gen-contracts` starts generating TypeScript too.
- **Binary messages** are audio chunks with a small header: `capture_id`, `seq` and duration.
- **Reconnecting** backs off from 1 s to 30 s. The 60 s of memory covers short drops, and unacknowledged chunks are sent again. The same `seq` twice is harmless.

The API publishes chunks through the existing segment publisher with `source = "extension"`. It first checks that the capture session is open and belongs to that browser, so a browser that has been replaced can't add to the timeline.

---

## 5. Choosing the source

### A process of its own

A new process, the **arbiter**, chooses who watches each stream ([ADR-0009](../adr/0009-a-separate-arbiter-chooses-the-capture-source.md)). It lives in the capture package and runs beside the capture worker, because if the capture worker chose and then crashed, nothing would be left to hand over.

| Message | From → to | Carries |
|---|---|---|
| `SourceHeartbeat` | API and capture worker → arbiter, every 5 s | source, stream, usable or why not, one loudness value per second |
| `SourceCommand` | arbiter → API and capture worker | which source sends, its new `capture_id`, and where in the stream to start |
| `CaptureStarted` | whoever opens a session → API | session, source, checked or not |
| `MediaSegment` (exists) | current source → arbiter as well | shows when sound last arrived and exactly where it ended |

- **Commands state what should be true**, such as "send as session X". If a heartbeat shows otherwise, the arbiter repeats the command. A lost or repeated command does no harm.
- **The arbiter keeps no table.** On start it rebuilds its view from the last 3 minutes of heartbeats on the bus.
- **One open session per stream stays**, enforced by the same database index. For every takeover and hand-back, the arbiter closes the old session and opens the new one in one transaction, then publishes `CaptureEnded`. The capture worker still opens its own session when none is open, so a server-only stream works as it does today.
- **The arbiter also ends browser sessions** that have been silent for 30 s with nobody to take over, or whose stream has had no followers for 45 s. The capture worker's own clean-up covers server sessions only.
- **The stream's status follows the source.** A stopped server capture marks the stream `capture_disabled` or `error` today, and nothing restarts it from there. When a browser takes over, the arbiter sets it back to `live`.
- **The capture worker checks its session is still open before each publish.** If the worker freezes and comes back, it can't write alongside the browser that replaced it.

### When a browser takes over

| What happened | Wait |
|---|---|
| Server capture switched off, or gave up | none |
| No segment from the current source | **15 s** |
| The current browser says its tab isn't usable | **5 s** |

15 s should cover the server's own first restart: a 2 s wait, the start-up, and 5 s to fill the first chunk. The takeover slice measures this on a real stream, and the wait goes up if restarts take longer.

**Who is next:** the server if it's running steadily, then checked browsers, then unchecked ones, and within each group the one connected longest. If nobody is available, the stream shows as not watched, and the arbiter asks the platform whether the broadcast is over, at once and then every 5 minutes.

### Filling the gap

The new session starts where the last one ended. A checked browser knows where that point is in its own sound (§6), so it sends its saved audio from there. With a 15 s wait and 60 s of memory, a normal handover leaves no gap.

An unchecked browser places its sound by the clock, as the server does today, and drops anything before the last session's end. That can lose or repeat a few seconds.

### Handing back

1. While a browser holds the stream and server capture is allowed, the capture worker runs its pipeline **without publishing** and sends heartbeats. If that pipeline gives up, it tries again every 5 minutes.
2. After **2 minutes** of steady sound that matches the browser's, the arbiter hands over, and the browser returns to standby.
3. If the server fails again within **10 minutes**, the browser keeps the stream until its tab stops.

### The kill switch

`just capture-switch youtube off` now stops **server** capture only. A browser can still watch a stream on that platform: `POST /v1/follows` accepts `capture: "browser"`, which skips the kill-switch check. `just capture-switch browser off` stops all browser capture.

### When the platform blocks the server

Following a stream makes the server look it up on the platform, which fails if the platform has blocked the server. So with `capture: "browser"`:

- **A stream Stakeout already knows and captured in the last 5 minutes** is joined without a lookup, even if server capture was switched off or gave up. This is the handover case. One marked as ended is never joined this way.
- **An older YouTube stream that isn't marked as ended** is joined if the lookup fails, because a YouTube id names one broadcast. A Twitch channel's address doesn't, so Twitch keeps the 5-minute limit.
- **A new stream** still needs the lookup, because a Twitch stream's id includes a broadcast id that the page address doesn't have. If the lookup fails, the popup says "Stakeout can't check this stream right now".
- **A failed check is never read as "the broadcast is over".** While a browser is sending live sound, the stream stays live.

---

## 6. Trusting a browser

A changed extension could send any sound, and every follower would get alerts from it.

### The loudness check

Each heartbeat carries one loudness number per second. The arbiter compares the last **120 s** with the server's, trying every shift up to 60 s either way, once a minute.

- **Checked:** a correlation of at least **0.6**. The best shift also gives the browser's place in the stream, to about a second.
- **Mismatched:** 5 comparisons in a row fail while the tab is usable. It can't take over.
- **No verdict** when the sound is too flat to compare.

Tested on 22 saved recordings, against a copy that was shifted, compressed and made quieter:

| Compared | Same stream accepted | Wrong stream accepted | Shift right within 1 s |
|---|---|---|---|
| 30 s | 94.5% | 19.7% | 94.9% |
| 60 s | 95.9% | 3.6% | 98.1% |
| **120 s** | **97.4%** | **0.2%** | **99.6%** |

The copies were simulated, and the test tried shifts of up to 40 s, not 60 s. A real browser beside a real server capture, with the full 60 s, has to confirm this before the threshold is final.

### When there's nothing to compare

An unchecked browser may watch only when no checked source can. The stream page then says **"Watched through a viewer's browser"**. When a server capture appears and disagrees for 2 minutes, the server takes over at once and the browser is marked mismatched.

### Limits

| Limit | Value |
|---|---|
| Streams per person | 1 |
| Standby browsers per stream | 5; more people just follow |
| Chunks | 1 every 5 s on average, with a burst of 14 after a takeover |
| Chunk size | 64 KB |
| New connections per person | 10 a minute |
| Hours a person's browser can be the only source | 12 a day |

### What this doesn't stop

Someone could play the real stream while on standby and send fake sound after taking over. The server's return exposes it, but until then followers would see the result. That's acceptable for an invited beta. A public launch needs more.

---

## 7. Showing gaps

- `GET /v1/streams/{id}/gaps` returns stretches of **10 s** or more between capture sessions. They're worked out from the sessions, so there's no new table.
- The timeline shows them in place: "Not watched from 1:12:05 to 1:19:40".
- While nobody is watching a live stream, its page shows a banner: "Nobody is watching this stream right now. Open it in Chrome with the Stakeout extension to keep it going."
- `capture` on the stream response gains `source` and `checked`. `CaptureStarted` joins the live events as a `status` event, so the page updates by itself.

---

## 8. Effects

- **Moments and triggers:** both read one session at a time, so a handover behaves like today's server restart. A moment in progress ends and may continue as a new one, and triggers lose their recent context.
- **Hype and chat:** keyed by stream, so they continue. The clock for streams with no known start must count browser sessions as well as server ones.
- **The running story** ([RFC 0005](0005-stream-understanding.md)) is designed to continue across sessions, which removes most of that loss once it's built.
- **Late alerts:** audio sent from memory is up to 60 s old, so alerts from it can arrive about a minute late. Alerts are otherwise unchanged.
- **Cost:** a handover costs nothing extra. A stream only a browser watches costs the same as a server one, about $0.30–1.00 an hour.
- **Contracts and tables,** each added by the slice that needs it: `SourceHeartbeat`, `SourceCommand`, `CaptureStarted` and the ingest messages; `browsers`; `capture_sessions.browser_id` and `checked`.
- **Deploy order:** the arbiter and capture worker before the API accepts browsers.

## 9. Alternatives

- **Keep standby tabs idle until needed.** Lighter, but Chrome needs a click to start a capture, so a handover would wait for a person.
- **The browser keeps the stream once it has it.** Fewer switches, but one laptop could feed everyone's timeline for hours when a better source is back.
- **Follow a rewound player.** It could fill old gaps, but alerts would fire for things an hour old.
- **Allow several primaries and remove duplicates later.** No handover at all, but every consumer would have to handle two versions of the same seconds, and speech-to-text would cost twice as much.
- **Send short audio samples from standbys to check them.** Stronger than loudness, but it uploads sound from people who were told nothing is uploaded.
- **Show unchecked captures only to their owner.** Safer, but it needs private timelines.

## 10. Testing

- **Unit:** the arbiter's rules as a pure function of heartbeats and time; the loudness match against saved values; each site's player checks against saved pages.
- **Integration:** takeover, hand-back, a frozen worker coming back, repeated commands and a restarted arbiter, on real Postgres and Redis.
- **End to end, every PR, $0:** Playwright loads the extension in Chrome for Testing against a local page that plays a fixture, with stub models.
- **By hand, on one real YouTube and one real Twitch stream:** the demo; the loudness check with both sources; quiet mode for an hour; the same speech transcribed from server and browser audio.

## Open questions

- Is 12 hours a day the right limit for a person's browser as the only source? It's a starting value.
- Can the extension read Twitch's broadcast id from the page? No: it appears only in network responses, not in the page, so a new Twitch stream still needs the lookup.
- Should the extension press play when a player stops by itself? Not for now: tell the user, and count how often it happens during the hour-long tests.
- Does Opus transcribe as well as the server's audio? Not quite. Against the original audio's transcript, local Whisper differed in 10.8% of words at 24 kbit/s and 5.3% at 64 kbit/s, over about 40 minutes of 8 recordings (0.6% with only inaudible noise added). There is no hand-checked text, so this measures change rather than error. The upload is 64 kbit/s, the highest tested.
- YouTube's player reports when the current picture reached YouTube (`ingestionTime`). That would place an unchecked browser more precisely, but it's undocumented. Worth using later if clock errors show.

## Slices

Each becomes a sub-issue.

| # | Slice | Area | Needs | Done when |
|---|---|---|---|---|
| 1 | Extension and connecting a browser | extension | — | A fresh Chrome connects in one click, shows the user's email, and stops working once disconnected in Settings |
| 2 | Stream detection and following | extension | 1 | The popup shows the right stream on YouTube and Twitch, and says why a paused, rewound, muted or ad-showing tab can't be used |
| 3 | Browser ingest | capture | 1 | A test client's Opus chunks become a timeline like a server capture's, and a replaced session's chunks are refused |
| 4 | Tab capture and quiet mode | extension | 2, 3 | With server capture off, a real stream watched only by the extension produces a timeline, in normal and quiet mode, and an hour of quiet mode in the background is measured on each site |
| 5 | Arbiter and takeover | capture | 3 | Killing the capture worker hands over within 20 s; switching server capture off hands over within 5 s; a worker that freezes and comes back can't publish |
| 6 | Hand-back to the server | capture | 5 | The server takes back after 2 steady minutes, and a second failure within 10 minutes leaves the stream with the browser |
| 7 | Loudness check and gap filling | capture | 4, 5 | A real browser is checked within 3 minutes, a wrong stream is refused, and a takeover leaves no gap |
| 8 | Gaps and who is watching | web | 5 | A gap, the banner and the browser label each appear without a refresh |
| 9 | Limits and demotion | capture | 6, 7 | Each limit in §6 is refused with a clear reason, and a browser that disagrees with the server is demoted |

**Order:** 1 → 2 and 3 alongside each other → 4 → 5 → 7 and 8 alongside each other → 6 → 9. Slices 6 and 7 both change the arbiter, so they don't run together.

**With the stream understanding work (RFC 0005):** slice 8 and its alert list both change the stream page, and both add contracts and migrations. Whichever lands second is rebased and its migration re-chained.

**Manual tasks for the owner:** none before slice 4. From then on, a connected Chrome and a live stream on each platform for the real checks.
