# ADR-0001: Python for the whole v1 backend

**Status:** accepted
**Date:** 2026-12-06

## Context

The backend has two kinds of work. Capture workers and the extension ingest gateway hold many long-lived connections and media processes. Everything else (speech-to-text, model SDKs, evaluation tooling) is strongest in Python. There is one builder today.

## Decision

Use Python 3.12 (FastAPI + asyncio workers) for the whole v1 backend, including capture and ingest.

## Alternatives

- **Go for capture and ingest, Python for the rest.** Go handles many concurrent connections with less memory, but ffmpeg, yt-dlp and streamlink do the heavy media work whatever drives them, so the gain is small. Two backend languages slow a solo builder down and double the tooling, CI and conventions.
- **TypeScript (Node) for the backend.** Shares a language with the web app and extension, but the STT, ML and eval ecosystem is weaker, and the Python model SDKs are the most complete.

## Consequences

- One backend language and one set of tooling.
- Capture and ingest talk to the rest only through `packages/contracts`, so either can be rewritten in Go later without touching other services.
- Revisit when the ingest gateway struggles with concurrent extension WebSockets, or capture workers use too much memory per stream.
