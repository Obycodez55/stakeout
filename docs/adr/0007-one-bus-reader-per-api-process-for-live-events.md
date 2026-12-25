# ADR-0007: One bus reader per API process feeds every live-event connection

**Status:** accepted
**Date:** 2026-12-16

## Context

The web app shows a stream's moments, hype and status live over server-sent events. Those events already exist on the bus as `Moment`, `HypePoint` and `CaptureEnded`, but each event type is one Redis stream shared by every live stream ([CONVENTIONS](../CONVENTIONS.md), contracts and messages). The API must hold about 1,000 connections per process, deliver within a second, and let a client that drops for a moment resume without a full reload.

## Decision

Each API process runs one background reader: `XREAD BLOCK` over the three bus streams, with no consumer group, since every process needs every message. It hands each message to bounded in-memory queues for the connections watching that stream. Work that is the same for every viewer, such as loading a moment's row, is done once per message, not once per connection. A client whose queue overflows is disconnected and resumes. Resume reads the bus history with `XRANGE` from the client's `Last-Event-ID`; a gap too old to replay tells the client to reload.

## Alternatives

- **An `XREAD` per connection.** The least code, but each connection reads every stream's traffic and discards most of it, so Redis work grows with viewers times total traffic, and each connection holds a Redis connection.
- **Per-stream Redis pub/sub.** Workers would also publish to a channel per stream, and the API would subscribe only to what it serves. Cheap filtering, but two workers gain a second publish, and pub/sub keeps no history, so a reconnecting client couldn't resume.
- **A consumer group per process.** Groups share messages among consumers, which is the opposite of what's needed; each process would need its own group name and cleanup when processes come and go.
- **Polling the database per connection.** No bus coupling, but queries grow with viewers and latency is the polling interval.

## Consequences

- Delivery cost per bus message is constant in the number of viewers, plus one queue put per watcher.
- The API process is now stateful in memory: per-user connection caps hold per process, not globally, and a process restart drops its connections (clients resume).
- Resume depends on bus retention (48 h) and is capped at 10 minutes by choice; longer gaps reload by REST.
- Each process reads all live-event traffic whether or not anyone watches. Revisit, likely with per-stream channels or a dedicated fan-out service, when that traffic or the number of API processes makes it noticeable.
