# Stakeout

**Paste a live link. Walk away. We'll watch it for you.**

Stakeout watches live streams (YouTube, Twitch, HLS, and almost any site through the browser extension) and turns them into a live, searchable timeline of moments. You get:

- **Alerts** when things you care about happen, written in plain English ("tell me when they reveal the price")
- **"Should I tune in?"** alerts when the stream gets exciting
- **"What did I miss?"** catch-ups for any time range
- **Ask anything** about the stream, answered with timestamps
- **Recaps** when the stream ends

Every alert links back to the exact second in the stream.

> **Status:** early development.

## Docs

- [Design doc](docs/DESIGN.md): what v1 is and how it works
- [Implementation plan](docs/IMPLEMENTATION_PLAN.md): v1 broken into small phases
- [Roadmap](docs/ROADMAP.md): future iterations and features
- [Local models](docs/LOCAL_MODELS.md): running model roles locally on a dev machine
- [AI engineering](docs/AI_ENGINEERING.md): model layer, prompting, tools, retrieval, evals, safety and improving over time
- [How we work](docs/HOW_WE_WORK.md): issues, branches, PRs, reviews and building a feature
- [Conventions](docs/CONVENTIONS.md): code, contracts, testing and CI standards
- [Architecture decisions](docs/adr/)

Work is tracked in [GitHub Issues](https://github.com/Obycodez55/stakeout/issues).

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

Requirements: Docker, Python 3.12 + [uv](https://docs.astral.sh/uv/), Node 24 + [pnpm](https://pnpm.io/), and these command-line tools:

```bash
brew install just mprocs ffmpeg gitleaks
```

Every command runs through `just`: `just lint`, `just fmt`, `just typecheck`, `just test`, `just test-unit`. Install the Python workspace with `uv sync`, and the TypeScript one with `pnpm install` (Node 24; `corepack enable` provides the pinned pnpm). `just gen-api-client` regenerates the web app's API types after an API change. `just web-e2e` runs the browser tests (once: `pnpm --filter web exec playwright install chromium`; then `just infra-up` and `just db-upgrade`).

Optional: run Ruff, ESLint, Prettier and a gitleaks scan on every commit with [pre-commit](https://pre-commit.com/) (`uv tool install pre-commit && pre-commit install`).

Copy `.env.example` to `.env`, then start the local infrastructure (Postgres + pgvector, Redis, MinIO) and create the bucket:

```bash
cp .env.example .env
just infra-up
```

`just db-upgrade` creates or updates the database tables; run it after pulling changes too. `just dev` starts the infrastructure, then the API, every worker and the web app under mprocs; check the API at `http://localhost:8000/health` and open the web app at `http://localhost:3000`. `just infra-down` stops the infrastructure.

To create triggers and receive alerts, also set in `.env`:

- `AUTH_SECRET`, to sign in to the web app; sign-in emails land in Mailpit at `http://localhost:8025`.
- `AUTH__JWT_SECRET` (at least 32 bytes), for the authenticated API; `just token <user-id>` mints a token.
- `TELEGRAM__BOT_TOKEN`, from [@BotFather](https://t.me/BotFather), for the Telegram bot.
- `TELEGRAM__BOT_USERNAME`, the bot's username without the @, for connecting Telegram to a web account.
- The `PUSH__VAPID_` settings, for web push; `just vapid-keys` prints a key pair, and `PUSH__DEV_PAGE=true` serves a test page at `/dev/push`.

The `bot` pane exits if the Telegram token or the secret is missing, and `delivery` exits if neither Telegram nor push is set up.
