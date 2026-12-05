# ADR 0001: Python for the whole v1 backend

- **Status:** Accepted
- **Date:** 2026-12-06

## Context
Go was considered for the capture workers and the extension ingest gateway, where it handles many concurrent connections and long-lived processes well. The rest of the backend (speech-to-text, model SDKs, evaluation tooling) is strongest in Python.

## Decision
Use Python 3.12 (FastAPI + asyncio workers) for the whole v1 backend.

## Consequences
- One backend language: faster for a solo builder.
- ffmpeg, yt-dlp and streamlink do the heavy media work, so Go's speed advantage would be small.
- Capture and ingest talk to the rest only through `packages/contracts`, so either can be rewritten in Go later without touching other services.
- Revisit when the ingest gateway struggles with concurrent extension WebSockets, or capture workers use too much memory per stream.
