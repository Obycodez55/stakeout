# ADR-0009: A separate arbiter chooses the capture source

**Status:** accepted
**Date:** 2026-12-26

## Context

A live stream can now be captured by the server or by viewers' browsers, but only one source may feed its timeline at a time. Something has to notice that the current source has stopped, choose the next one, and make sure the old one can't keep writing. Server captures run in the capture worker. Browser connections are held by the API, which may run as several processes.

## Decision

A separate process, the arbiter, chooses the source for every stream. Sources report to it with heartbeats on the bus, and it answers with commands that state who should be sending. The database's rule of one open capture session per stream is the lock: the arbiter closes one session and opens the next in one transaction, and a source publishes only while its session is open.

## Alternatives

- **The capture worker decides.** No new process, and it already knows the server's state. But when the worker crashes, the decision-maker goes with it, and that is the failure a handover exists for.
- **The API decides.** It holds the browser connections, but it runs as several processes, so they would need a leader, and API deploys would interrupt handovers.
- **Sources decide among themselves** by racing for the session row. No central process, but comparing browsers, checking them against the server and handing back steadily all need one view of every source.

## Consequences

- One more process to run and watch. While it's down, the current source carries on, but nothing can take over.
- Exactly one arbiter runs. Its state is rebuilt from recent heartbeats on the bus, so a restart costs seconds.
- Each source reads its session row before publishing, one small query every 5 s per stream.
- Revisit if one process can't keep up with every stream's heartbeats, for example by splitting streams between several arbiters.
