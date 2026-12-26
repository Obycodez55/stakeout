# ADR-0005: Triggers read transcript windows, not moments

**Status:** accepted
**Date:** 2026-12-08

## Context

Two things read the stream's transcript as it arrives. The fuser turns transcript and minute notes into moments for the timeline, with a model call that sees earlier context (lookback, recent moments, the minute note). Plain-English triggers decide whether something a user asked about just happened, and their alerts must arrive within ~20 s (p90) of the moment. The fuser works in 15 s windows and adds its own model call, so anything that waits for it starts up to ~15 s plus one call late.

## Decision

Plain-English triggers read transcript windows directly: prefilter (no model), fast-tier verifier, strong-tier confirmation. The fuser is not on that path. It runs alongside, feeding the timeline and the automatic key-moment alerts, which have a looser budget of ~30 s (p90) because nobody asked for them at a specific moment.

What was said is always the evidence. Everything else a check reads is background: the stream's running story, and a summary of the chat. Background can explain what was said, but an alert needs a quote from the transcript.

A burst in the chat can also start a check of the transcript around it, because the speech at a big moment may match no keyword. These checks wait for the chat window, so they have their own budget of ~35 s (p90).

## Alternatives

- **Triggers evaluate moments.** One evaluation unit and simpler trigger windows, and triggers would benefit from the fuser's context. But the fuser's batching and model call sit in front of every user alert, which squeezes the 20 s budget, and every alert depends on the fuser's quality: a moment it misses or titles badly becomes a missed or wrong alert.
- **Both: triggers on windows, re-checked against moments.** Catches more, but two evaluation paths, double the verifier calls and a dedupe problem between them, before any eval shows the gain.

## Consequences

- Three latency budgets: trigger alerts (~20 s), trigger alerts started by a chat burst (~35 s), and timeline and automatic alerts (~30 s). The first and last are in [DESIGN.md §13.1](../DESIGN.md).
- The trigger cascade consumes `TranscriptChunk` windows, so it can be built and tuned without the fuser running.
- The fuser can afford context and a slower model, since no user alert waits on it.
- Trigger checks don't wait for the fuser or the story. They read, as background only, the latest saved version that is old enough not to be about the event being judged, so a retelling isn't taken for the event. Until the story is built, that background is moment titles and minute notes ([RFC 0005](../rfcs/0005-stream-understanding.md)). Revisit if trigger evals show misses that a moment-level check would catch, or if the fuser becomes fast enough to sit inside the 20 s budget.
