# ADR-0008: The model decides what is new, and code limits the damage

**Status:** accepted
**Date:** 2026-12-25

## Context

A trigger that can fire more than once needs a rule for when it may fire again. The first rule was a fixed wait: after an alert, the trigger was skipped for 2 to 30 minutes before any model saw the speech. It was cheap and couldn't flood anyone.

It also couldn't tell a repeat from a result. A rocket's catch attempt alerted, and the wait then hid the catch itself. The events people care about most often come close together, so no single length of wait is right.

## Decision

The model that judges a trigger also says whether what it found is new, compared with that trigger's recent alerts. For a set time after an alert, "new" needs a second, stronger model to agree.

Code keeps hard limits that no model answer can pass: a minimum gap between alerts from one trigger, and caps on notifications per trigger and per person. An alert over a cap is saved and shown in the app, but doesn't notify.

Design and numbers: [RFC 0005](../rfcs/0005-stream-understanding.md).

## Alternatives

- **A fixed wait, made shorter.** No model involved, but it still hides a result that follows quickly, and it repeats itself more on long events.
- **Compare text or embeddings in code.** Free and repeatable, but "he's going for it" and "he's done it" are close in wording and are different events, while a replay described in new words looks different and isn't.
- **Let the model decide, with no limits.** Simplest, but one bad answer repeated every few seconds becomes a flood.

## Consequences

- A trigger is judged during the time it used to be skipped, so checks cost more. They are spaced out after an alert to limit this.
- Whether an alert repeats now depends on a model, so it can be wrong in both directions, and prompt changes need testing for repeats as well as misses.
- A trigger's `cooldown_s` no longer has a use and is retired over releases.
- Unprompted alerts (hype and automatic) keep their fixed waits, because nobody asked for them at a specific moment.
- Revisit if repeats reach people often, or if the second model rejects most of what the first calls new.
