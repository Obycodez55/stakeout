# RFC 0005: Stream understanding

> **Status:** Accepted · **Date:** 2026-12-25 · **Milestone:** not scheduled · **Feature:** Stream understanding

## Problem

Stakeout judges a stream from its last 30 to 60 seconds of speech, and limits alerts with a fixed wait. Tests on recorded and live streams showed four results of that:

- **Alerts are lost because they come close together.** A rocket's catch *attempt* alerted, and the 300 s wait then hid the catch itself.
- **Moments are missed or buried.** Casual streams get 1–3 moments in 15 minutes, and a title almost never changes when its moment grows (2 of 327 times).
- **Hype misses big moments in busy chats.** Two round wins in a Rainbow Six final scored 39 and 52 out of 100.
- **Chat isn't used as evidence.** At those wins the streamer said "Yes. Come on" and "Nice", while 104 and 71 people filled the chat with "w". No alert and no moment came out.

This RFC makes Stakeout respond as if it had watched the whole stream, and limits alerts by what is new instead of by time.

**For:** everyone who follows a stream, of any kind. Nothing here is tuned to one sport, game or format.

**Two parts, built separately:**

| Part | What it covers | Sections |
|---|---|---|
| 1. Alert limits and hype | New-or-same check, hard limits, alert list, hype baselines | §1–§3 |
| 2. Story, moments and chat | Running story, better moments, chat as evidence | §4–§6 |

Part 1 doesn't need Part 2. Accepting this RFC doesn't set a start date for either.

**Out of scope:** 10-minute summaries, catch-ups and recaps (they stay with their own features and will read the story); reading the screen; splitting an existing moment in two; limits on unprompted alerts, which don't change; backfilling video from before Stakeout joined.

---

# Part 1: alert limits and hype

## 1. New or the same?

Today a trigger inside its wait is skipped before any model sees the speech. That skip goes away. The verifier now also answers whether what it found is **new** ([ADR-0008](../adr/0008-the-model-decides-what-is-new.md)).

**What it sees:** this trigger's own alerts from the last 30 minutes, at most 10, each with its headline, quote and time.

| Counts as new | Counts as the same |
|---|---|
| A different result | A repeat or replay |
| The next stage (an attempt, then its outcome) | More detail on the same event |
| Another instance (a second goal) | A reaction to it |

**The double-check period** is the 300 s after an alert, one setting for every trigger. Inside it, "new" also needs the confirmer to agree. If the verifier leaves out the answer, the confirmer decides.

**No extra call in the path.** The question is added to the verifier and confirmer calls that already run. Both outputs gain one field.

### Checks after an alert

Without the skip, a long conversation full of a trigger's keywords would be judged with every 5 s of speech. So:

- During the double-check period, and while a mention's conversation is open, a trigger is judged **at most once every 30 s**. It started at 15 s; the first paid test cost $0.65 an hour on one recording, over the $0.60 limit.
- A keyword match inside those 30 s isn't lost. The trigger stays due and is judged with the first speech after them, or at the last check that can still read the match. Each check reads the last 30 s, so no speech is skipped.
- One call still covers every trigger due at that moment.

### Mention triggers

For "tell me when they talk about X", **one conversation is one event**.

- It ends after 2 minutes of `stream_time` without the subject. Code measures this from saved verdicts; the model isn't asked.
- While it is open, only a clearly different point can alert, and it needs the confirmer. It also waits until 60 s after the last alert: on the Starship recording both models called the next sentence of one explanation a different point, and new prompt wording didn't change that.
- Mention triggers now see their past alerts too. Today only event triggers do.
- Excitement triggers (`min_hype`) follow the same rule: one exciting stretch is one event, ending after 2 minutes below the trigger's level. After that, only something the models call new alerts, so a later replay stays silent.

One-time triggers don't change: one alert, then finished.

## 2. Hard limits and the alert list

The model can be wrong, so code limits the damage. All limits are settings, measured in `stream_time`.

| Limit | Value | Beyond it |
|---|---|---|
| Between two alerts from one trigger | 15 s | Dropped |
| Notifications from one trigger | 3 in 5 minutes | Saved quietly |
| Trigger notifications to one person from one stream | 20 an hour | Saved quietly, except a one-time trigger's alert, which still notifies: it is the only one that trigger sends |

Unprompted alerts keep their limits: hype 15 minutes apart, automatic 10 minutes apart, 2 minutes between the two kinds, 4 an hour.

### Quiet alerts

A quiet alert is saved and shown in the app but doesn't notify anyone.

- `alerts.quiet` (boolean, default false) and an optional `quiet` field on the `Alert` contract, default false.
- Delivery records it as `skipped` for push and Telegram.
- The next notification from that trigger ends with "· 2 more in the app".

### "Your alerts"

The web app has no alert list today. The stream page gets one: headline, quote, time and link, newest first, refreshed every 30 s from the existing `GET /v1/alerts?stream_id`. Quiet alerts are labelled "sent quietly". Someone who only uses Telegram reads "N more in the app" with no link: there is no public page listing a person's alerts.

### `cooldown_s`

The field stops meaning anything, so it is retired without changing its type or meaning.

1. The API still accepts and returns it, marked deprecated. The alert engine ignores it.
2. The compiler stops choosing it, and new triggers store the default.
3. The bot says "every time something new happens" instead of "at most every N min".
4. A later release removes it.

## 3. Hype

### Busy chats

The chat rate signal changes in two ways:

1. **It counts different people, not messages** (`unique_authors`, already stored).
2. **It compares with two baselines and uses the higher:** the last 20 minutes, as now, and the last minute (the 6 windows before). The one-minute comparison counts only when at least **8 people** are chatting in the window.

Tested on saved data, with every other signal unchanged:

| | The two wins | Peaks ≥80 an hour: Jynxzi | Keynote | Podcast | Esports | Rocket |
|---|---|---|---|---|---|---|
| Today | 39, 52 | 5.6 | 1.7 | 1.7 | 5.1 | 6.8 |
| People, 20 minutes only | 37, 51 | 4.5 | 1.7 | 1.7 | 5.1 | 6.8 |
| **People, higher of the two** | **85, 92** | **14.4** | **5.1** | **3.4** | **6.8** | **6.8** |

A rule that one strong signal alone could lift the score was tested and dropped, because it changed almost nothing once the second baseline was in.

### Slow chats

With 0–2 people chatting in 10 s, one extra person is noise. No slow-chat recording has ever scored above 66.

- A chat is **slow** when the median 10 s window of the last 20 minutes has fewer than **4 people**. It switches by itself.
- A slow chat is counted over the **last 60 s**, still every 10 s, and compared with one reading a minute from the 20 minutes before.
- At least **5 different people** must chat in that minute before it can raise the score.
- With fewer than **5 different people in 20 minutes**, both chat signals are left out, as they are now when chat is unavailable.

Different people over a minute can't be worked out from 10 s counts, because the same person may appear in several. Perception has the hashed authors, so it sends two new optional fields on `ChatWindow`: `people_60s` and `people_20m`. It leaves them out until it has held a full window, for example after a restart, and hype then uses the 10 s counts.

### What isn't known

The saved peaks haven't been matched to real events beyond the two wins. The slow-chat test counted repeat chatters more than once and had no 5-person minimum, so real scores should be lower than it showed. Both get the peak review in §7.

---

# Part 2: story, moments and chat

## 4. The running story

One record per stream of what someone who had watched it all would know.

| Part | Holds |
|---|---|
| Now | What is happening, in one or two sentences |
| People | Who is there, and their role |
| Current facts | Score, state, prices, decisions. One value each |
| Open threads | Things started and not finished |
| Earlier | The stream so far, in 3–4 sentences |

Every fact and thread carries a `stream_time`. The record stays under about 600 tokens. It never holds alerts or anyone's triggers, because it belongs to the stream, not to a user.

### Writing it

The understanding worker makes one fast-tier call a minute (role `story`), after the minute note. It reads the previous story and that minute's full transcript, and returns **changes**, which code checks and applies.

- **Storage:** `stories`, one row per version, unique on (`stream_id`, `capture_id`, `range_start`), so a redelivered chunk writes nothing twice.
- **A failed minute leaves a gap.** The next one builds on the last good version.
- **A silent minute** makes no call.

### Keeping it correct

- **No quote, no fact.** A new fact needs words found in that minute's transcript.
- **One value per fact.** A new value replaces the old one, which stays in the history.
- **Facts and threads expire** after 30 minutes without being repeated. An expired thread becomes "result not known".
- **"Earlier" is built only from items in the record**, never from ones that were wrong or replaced.

If more than 1 in 10 facts are wrong at any checkpoint of the three-hour test, a strong-model review every 10 minutes is added (about $0.03 an hour). It isn't built unless that happens.

### Edge cases

| Case | What happens |
|---|---|
| Stakeout joins late | The story starts empty, with "watching since" |
| Capture restarts | The same story continues, with the gap recorded |
| The stream runs for days | "Earlier" covers the last 6 hours, and people not mentioned for 6 hours are dropped |
| The record is full | Remove the oldest closed threads, then the people mentioned least recently, then the oldest of "Earlier" |

### Using it in alert checks

| The check reads | From | Used for |
|---|---|---|
| Story | the start until 90–150 s ago | Background |
| Recent speech | the story's end until the live speech | Background |
| Live speech | last 30 s (verifier), 60 s (confirmer) | The decision, and the only source of quotes |

The 90 s guard stays, so an event isn't mistaken for a retelling of itself. Recent speech can't be the reason to reject something as old, unless the trigger already alerted on it. A check never waits for the story: it reads the latest saved version.

The story replaces the moment titles and minute notes that checks read today only if it does at least as well in the alert test in §7.

## 5. Moments

**What counts.** The moment writer's test becomes: *would a follower who stepped away for ten minutes want to know this happened?* It also gets the story. The prompt has no quota. Code allows at most **5 new moments in 5 minutes** and keeps the ones the model was most confident in.

**Titles.** When a moment that was extended closes, one fast-tier call (role `titles`) rewrites its title and detail from its full speech. A moment closes 60 s after its last extension, or at 3 minutes.

- It happens once per moment. Times don't change.
- The rewrite needs a quote from the moment's speech, or the old title stays.
- The updated moment is published with its own message id, so it isn't dropped as a duplicate.

**Splitting** an existing moment stays in reserve. It comes back only if labelled events are still buried after these two changes.

## 6. Chat as evidence

**Chat explains, and never proves anything alone.** An alert or moment always needs a quote from speech.

Alert checks and the moment writer get about 200 tokens on the last minute of chat, marked untrusted:

- messages and people, against this stream's normal;
- the top 8 words, with **how many different people** said each (a new optional field on `ChatWindow`);
- 5 sample messages, without names.

When the meaning comes from chat, two things are required: a burst of at least 8 people, and the confirmer's agreement. The wording is then hedged: "Looks like he won the round, chat is full of W".

### A burst starts a check

Speech like "Nice" matches no keyword, so nothing would be judged at all. A burst now starts a check itself.

- **Burst:** at least 8 people in 10 s, and a score of at least 5 against the last minute.
- **Limit:** one a minute per stream.
- **Judges:** every active word-based trigger, in one call, on speech from 20 s before the burst to 10 s after it.
- **Also:** the moment writer looks at that stretch again.
- **Safe to run twice:** `burst_checks` holds one row per (`stream_id`, `window_start`) with its decisions. An alert from a burst uses the last speech chunk it read as its key, so it can't repeat an alert already made from that chunk.
- **Slower:** chat windows are saved about 14 s after the matching speech, so these alerts have their own target of 35 s p90.

---

## 7. Proving it works

| What | Today | Target |
|---|---|---|
| Alerts: precision / recall, average of the five labelled recordings | 74% / 85% | 80% / 85% |
| Alerts: worst single recording | 50% / 50% | 65% / 65% |
| Labelled moments found on the five | up to 26 of 41, by a generous scorer | 60%, read by hand |
| Casual streams: events found / moments worth showing | about 2 in 10 / not measured | 50% / 70% |
| New hype peaks that match something real | not known | 70% |

**Method**

- Results are compared with the labels **by reading them**, not by the keyword scorer, which once counted "call fails" as found because of the word "demo". The owner settles unclear ones.
- One run per version, repeated only when the result is close. **A gain of fewer than 3 events counts as no gain.**
- The five labelled recordings are for tuning. Jynxzi, BotezLive, the debate and the football are only for checking, and no prompt is changed to fix one miss there.
- Tests start from saved transcripts where they can, and "before" results come from saved runs.
- If fewer than 70% of the new hype peaks are real, the 8-person minimum or the strength needed goes up.
- The 2-minute end of a conversation is compared with 1 minute, and alert checks are run with and without recent speech.
  - **1 or 2 minutes, compared:** both gave the same alerts on the Starship recording's saved verdicts, so 2 minutes stays. That is one recording with one mention trigger, and 20 to 29 chunks per trigger had no saved verdict to use.

**Test budget: at most $5 for the whole build, with the owner's approval before each paid run.**

| Test | Estimate |
|---|---|
| Hype and chat bursts, from saved data | $0 |
| Story on a 3.6-hour recording | $0.15 |
| Alert checks on the five recordings, two rounds | $1.40 |
| Moments on the five and the casual stretches, two rounds | $1.10 |
| One hour of a live stream, with local speech to text | $0.45 |
| **Total** | **about $3.10** |

One run can be lucky, so small improvements stay less certain than larger ones. That is the price of the small budget.

## 8. Effects

**Cost per stream hour, without speech to text**

| | Estimate |
|---|---|
| Today | $0.32 |
| Story | + $0.04 |
| Titles | + $0.02 |
| Extra checks | + $0.06 |
| **Total** | **$0.44** |
| **Limit** | **$0.45 on average, $0.60 on any one recording** |

The average has almost no room, so the first paid alert test checks it. A stream that talks about someone's triggers without a break could cost about $0.12 an hour in first checks, plus second opinions. If a recording passes $0.60, the 15 s between checks becomes 30 s. One did, at $0.65, so it is now 30 s.

**Speed:** alerts within 20 s p90, and the alert engine's own share within 8 s p90 (measured at 5.8–7.0 s). Alert checks never wait for the story, a title or the chat summary.

**Contracts and tables,** each added by the piece that needs it:

| Change | Part |
|---|---|
| `Alert.quiet` and `alerts.quiet` | 1 |
| `ChatWindow.people_60s` and `people_20m` | 1 |
| `cooldown_s` deprecated | 1 |
| `stories` table | 2 |
| `ChatWindow` people per top word | 2 |
| `burst_checks` table | 2 |

**Deploy order:** delivery and the web app before the alert engine, so no quiet alert exists before it can be shown and skipped.

**Decision records:** [ADR-0008](../adr/0008-the-model-decides-what-is-new.md) is new. [ADR-0005](../adr/0005-triggers-read-transcript-windows.md) gains the story, chat and burst checks. `DESIGN.md` and `AI_ENGINEERING.md` change with the pieces that make them out of date.

## 9. Alternatives

- **Shorter fixed waits.** Simple, but any wait hides a result that comes quickly, and a shorter one repeats itself more.
- **A prose story.** Easier to write, but a wrong sentence is copied from one version to the next, and code can't check or expire it.
- **A story updated with every chunk.** Fresher, but about 12 times the calls, and alert checks can't use the last 90 s of it anyway.
- **Rolling up the minute notes.** No new input to read, but the notes have already lost the detail that facts and quotes need.
- **Chat as proof.** It would catch wins nobody mentions, but a raid or a joke would alert everyone.
- **A lower hype level for slow streams.** Simpler, but 70 would mean different things on different streams, and noise would pass too.
- **A model as the scorer.** More consistent than reading by hand, but it costs money for every test and first has to be checked against the owner's own verdicts.

## Open questions

- Whether a burst's top word should also count people instead of messages in the hype score. Until then one spammer can still move that signal, which has a weight of 0.15.
- How far chat trails speech on YouTube. The burst timing was measured on one Twitch stream.
- Whether screen-only events are still missed often enough to put vision first in the work that follows.

## Slices

Each becomes a sub-issue.

**Part 1**

| # | Slice | Area | Needs | Done when |
|---|---|---|---|---|
| 1 | Alert list and quiet alerts | web | — | A quiet alert shows in "Your alerts", and push and Telegram record it as skipped |
| 2 | New-or-same check and hard limits | triggers | 1 | On the rocket recording both the attempt and the catch alert, a replay doesn't, and a forced flood stays inside every limit |
| 3 | Mention conversations | triggers | 2 | One conversation gives one alert, and a new one after 2 quiet minutes alerts again |
| 4 | Hype baselines | understanding | — | Both wins score at least 80 from saved data, and the peak review reaches 70% |

**Part 2**

| # | Slice | Area | Needs | Done when |
|---|---|---|---|---|
| 5 | Running story | understanding | — | At most 1 in 10 facts are wrong at every checkpoint of the 3.6-hour recording |
| 6 | Story in alert checks | triggers | 2, 5 | Alert targets are met, within the speed and cost limits |
| 7 | Moments a follower would want | understanding | 5, and a labelled casual stream | Moment and casual-stream targets are met |
| 8 | Titles when a moment closes | understanding | — | An extended moment's title describes its whole length, and a rerun changes nothing |
| 9 | Chat summary as evidence | understanding | 6, 7 | Both wins can be explained from chat, and no alert or moment lacks a speech quote |
| 10 | Bursts start checks | triggers | 9 | Both wins alert once each, within 35 s |

**Order:** 1 → 2 → 3, with 4 alongside. Then 5 and 8 alongside each other, 6 and 7 alongside each other, then 9 → 10. Slices 5, 7 and 8 share the understanding worker, so 8 merges before 7 starts.

**Manual tasks for the owner:** label a casual stream before slice 7; mark about 70 moments and hype peaks; approve each paid test.
