# Stakeout — Roadmap

> **Status:** Living document · **Date:** 2026-12-06
>
> Everything planned after v1, grouped into iterations. v1 itself is defined in [DESIGN.md](DESIGN.md) and broken into phases in [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).
>
> Order is a best guess today. What beta users actually use and ask for should reshuffle it.

---

## The long-term vision

**Any live event, watched for you.** Stakeout starts with "paste a live link" and grows into the place people go to follow anything live without having to sit through it: streams, matches, concerts, launches, debates, and whatever comes next.

The core engine (capture → perception → understanding → triggers → delivery) stays the same. Each iteration adds reach (more sources, more places to receive alerts), depth (templates, external data) or community around it.

---

## v1 — Paste a link, walk away *(current build)*
YouTube, Twitch and HLS via server capture; any site via the Chrome extension. Moments timeline, plain-English triggers, hype meter, "What did I miss?", ask anything, recaps. Web app (PWA), web push, Telegram.

---

## v1.x — Hardening after beta
Make v1 dependable before widening it.

- Trigger accuracy tuning from beta feedback; grow the replay test set.
- Cost per stream-hour dashboard; tune which model serves each role (see [LOCAL_MODELS.md](LOCAL_MODELS.md) and DESIGN §11.1).
- Better speaker identification (names, not just "Speaker 2").
- Firefox extension.
- Onboarding polish: sample streams to try, trigger suggestions.
- Free-tier limits and fair-use controls.

---

## v2 — Mobile and reach
Meet everyday viewers where they already are.

- **Native mobile app** (Expo): native push, follows, timeline, catch-ups.
- **Lock-screen and home-screen widgets** with live status ("On stage now: …").
- **WhatsApp delivery**, including alerts into **group chats**.
- **Shareable moment cards**: designed graphics with the moment, quote and timestamp, made for WhatsApp/X/Instagram.
- **Voice-note recaps**: "your 60-second catch-up" read aloud.
- **Alert tone modes**: neutral, hype, funny.
- **Spoiler mode**: hold everything until you're ready to watch.
- **Low-data mode**: text-only alerts, nothing auto-loading.
- **Multilingual**: transcribe and summarize streams in many languages; alerts and catch-ups translated into the user's language.

---

## v3 — More sources
Watch more of the live internet.

- Server capture adapters: **Kick**, **X live**, **Facebook Live**.
- Extension coverage tested and tuned for **TikTok Live**, **Instagram Live** and other sites.
- **Audio-only live**: X Spaces-style rooms, internet radio, live podcasts.
- **Safari extension**.
- Scheduled watching from a **channel**, not just a link ("watch this channel whenever it goes live").
- **Meetings**: a Stakeout bot joins a Zoom, Google Meet or Teams call as a visible participant and feeds the same pipeline. The result is the same live timeline, triggers ("tell me when my project comes up"), catch-up and Q&A, with a recap at the end. It's a new capture source behind the same `MediaSegment` contract, built on each platform's meeting SDK or a meeting-bot provider. Differs from public streams: content is private, so it needs per-meeting consent, recording-consent laws (some places require everyone's consent), a bot that announces itself, stricter retention, and no shared timeline across users.

---

## v4 — Event templates and data fusion
Specialized understanding for event types, optionally combined with outside data.

- **Template system**: each event type defines its own state, moments and default alerts. A generic template stays the fallback.
- **Football template** (the strongest first template; ideas explored on 2026-12-05):
  - Live-score data feed as the backbone (goals, cards, VAR, lineups), commentary and fan streams for context.
  - "Should I tune in?" from chances, crowd noise and commentary energy.
  - Goal alerts with context; VAR updates; team, player and rival follows.
  - **Fantasy football** integration ("your captain scored").
  - Matchday flow: lineups, kickoff, half-time and full-time recaps.
  - Group-chat bot for match updates.
- Other sports templates (basketball, combat sports, esports).
- **Music**: concerts, festivals, award shows ("artist on stage", "performing that song").
- **Launches and keynotes**: products, prices, release dates.
- **Debates and government sessions**: speakers, topics, votes.
- **Live fact checks** (debates first, then any event where people make checkable claims):
  - Spot checkable claims, attribute them to a speaker, and show what trusted sources say, with links. "Not enough evidence" is the default; never a bare true/false verdict.
  - Evidence from an event pack prepared beforehand (people, manifestos, voting records, official statistics), published fact-checks, then web search limited to trusted sites.
  - Needs reliable speaker names first, and an evidence-search adapter in the model layer. Runs off the alert path, and is opt-in or paid because searches add cost per stream-hour.
  - Before an RFC: an offline test on a hand-labeled political recording, measuring claims caught and wrong "contradicted" results.
- **Earnings calls**: guidance, numbers, notable quotes.

---

## v5 — Social and community
Following live moments is more fun together.

- Friends: see what friends are following; follow together.
- Reactions on moments.
- Shared "watch parties": one group, shared triggers, shared alerts.
- Public moment pages people can link to.
- Trending: what's heating up across Stakeout right now.

---

## v6 — Creators, partners and business
Official access and new kinds of customers.

- **Creator opt-in partnerships**: creators connect their channel for official, terms-friendly access; they get analytics and a "Follow on Stakeout" button.
- **Creator dashboard**: their stream's moments, hype curve and what viewers set triggers for.
- **Live event desk**: a workspace for teams running or covering an event, starting with newsrooms and debate organisers. Quotable lines, live updates, alerts and a recap, plus live fact checks that a person approves, edits or rejects before they're published. Customers can supply their own feed; output goes to their site or on-screen graphics.
  - Other uses: parliament and public hearings, campaigns and advocacy groups, earnings calls, conferences and launches, sports broadcasters, PR teams, podcasts.
- **Public API and webhooks**: newsrooms, brand monitoring, researchers, traders.
- **Brand mentions**: alerts when a brand or product is mentioned across live streams.
- **Clips with rights**: short clips where creators or rights holders allow it.

---

## Monetization (alongside v2–v6)
- **Premium tier**: more custom stream-hours, more triggers, priority processing, voice recaps, advanced templates.
- **Sponsorships** of templates or events, clearly labeled.
- **Business plans** for the API and brand monitoring.

---

## Platform and infrastructure evolution
Triggered by real need, not planned dates.

- **Go ingest gateway / capture workers** when concurrent extension connections or per-stream memory demand it ([ADR 0001](adr/0001-python-first-backend.md)).
- **GPU workers or hosted STT at scale** when self-hosted transcription stops keeping up.
- Horizontal scaling of workers; per-stream sharding of the bus.
- Multi-region deployment for lower alert latency outside Europe.
- Personalized importance: learn from each user's 👍/👎 which moments matter to them.

---

## Ideas parking lot
Interesting, not yet placed.

- Desktop app (menu bar/tray) with alerts and quick catch-ups.
- Smart TV / second-screen companion.
- Calendar integration: add followed events and recaps to your calendar.
- "Highlights reel" of a whole stream as text + timestamps, shareable as one page.
- Accessibility: live captions and summaries for deaf and hard-of-hearing viewers on platforms that lack good captions.
- Alerts via SMS for users without smartphones or data.
