# ADR-0005: Triggers read transcript windows, not moments

**Status:** accepted
**Date:** 2026-12-08

## Context

Two things read the stream's transcript as it arrives. The fuser turns transcript and minute notes into moments for the timeline, with a model call that sees earlier context (lookback, recent moments, the minute note). Plain-English triggers decide whether something a user asked about just happened, and their alerts must arrive within ~20 s (p90) of the moment. The fuser works in 15 s windows and adds its own model call, so anything that waits for it starts up to ~15 s plus one call late.

## Decision

Plain-English triggers read transcript windows directly: prefilter (no model), fast-tier verifier, strong-tier confirmation. The fuser is not on that path. It runs alongside, feeding the timeline and the automatic key-moment alerts, which have a looser budget of ~30 s (p90) because nobody asked for them at a specific moment.

## Alternatives

- **Triggers evaluate moments.** One evaluation unit and simpler trigger windows, and triggers would benefit from the fuser's context. But the fuser's batching and model call sit in front of every user alert, which squeezes the 20 s budget, and every alert depends on the fuser's quality: a moment it misses or titles badly becomes a missed or wrong alert.
- **Both: triggers on windows, re-checked against moments.** Catches more, but two evaluation paths, double the verifier calls and a dedupe problem between them, before any eval shows the gain.

## Consequences

- Two latency budgets: trigger alerts (~20 s) and timeline and automatic alerts (~30 s), in [DESIGN.md §13.1](../DESIGN.md).
- The trigger cascade consumes `TranscriptChunk` windows, so it can be built and tuned without the fuser running.
- The fuser can afford context and a slower model, since no user alert waits on it.
- Trigger checks don't wait for the fuser. They do read, as background only, the titles of moments and the minute notes already old enough not to be about the event being judged, so a retelling isn't taken for the event. Revisit if trigger evals show misses that a moment-level check would catch, or if the fuser becomes fast enough to sit inside the 20 s budget.
