# Stakeout

**Paste a live link. Walk away. We'll watch it for you.**

Stakeout watches live streams (YouTube, Twitch, HLS, and almost any site through the browser extension) and turns them into a live, searchable timeline of moments. You get:

- **Alerts** when things you care about happen, written in plain English ("tell me when they reveal the price")
- **"Should I tune in?"** alerts when the stream gets exciting
- **"What did I miss?"** catch-ups for any time range
- **Ask anything** about the stream, answered with timestamps
- **Recaps** when the stream ends

Every alert links back to the exact second in the stream.

> **Status:** early development. See the [design doc](docs/DESIGN.md).

## Repository layout

```
apps/
  web/                # Next.js companion app (PWA)
  extension/          # WXT browser extension
services/
  api/                # FastAPI: REST, SSE, extension ingest
  workers/
    capture/          # server capture, source handover
    perception/       # speech-to-text, vision, chat, audio energy
    understanding/    # moments timeline, memory, hype meter
    triggers/         # trigger compiler and evaluation cascade
    delivery/         # Telegram, web push
packages/
  contracts/          # JSON Schemas shared by Python and TypeScript
replays/              # recorded streams + expectations for testing
infra/                # docker-compose, deploy scripts
docs/                 # design doc, architecture decision records
```

## Local development

Requirements: Docker, Python 3.12 + [uv](https://docs.astral.sh/uv/), Node 20+ + [pnpm](https://pnpm.io/), ffmpeg.

Start the local infrastructure (Postgres + pgvector, Redis, MinIO):

```bash
docker compose -f infra/docker-compose.yml up -d
```

More setup steps will land here as the services are built.
