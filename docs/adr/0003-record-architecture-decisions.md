# ADR-0003: Record architecture decisions as ADRs

**Status:** accepted
**Date:** 2026-12-06

## Context

`docs/DESIGN.md` describes the system as it is meant to be and is edited in place. An in-place edit loses why a choice was made and what was rejected, which is what a later reader needs before changing it. ADRs that grow into feature specs or build logs bury the decision they were written for.

## Decision

An ADR records one decision that had real alternatives, where the choice can't be read off the code, so a later reader can see what was traded away and what would have to be true to change it.

An ADR has four parts, in under about 600 words: **Context**, **Decision**, **Alternatives** and **Consequences** ([template](template.md)).

What does not belong in an ADR:

| Content | Goes to |
|---|---|
| Fields, endpoints, signatures, schemas | The code, contracts and tests |
| The current design | `docs/DESIGN.md` |
| Rules to follow | `CLAUDE.md` or `docs/CONVENTIONS.md` |
| Feature designs still under discussion | An RFC in `docs/rfcs/` |
| Procedures (deploys, rotation, restores) | Runbooks in `docs/` |
| Thresholds and config values | Config |
| "Decisions made building X" logs, amendment trails | Git history |
| Open work and follow-ups | GitHub Issues |

Rules:

- One decision per ADR, not one per feature.
- A changed decision edits the ADR or supersedes it. A superseded ADR is deleted once its replacement states the reason; git keeps it.
- Numbers are never reused, so gaps are normal.
- A slice that doesn't change a decision doesn't touch an ADR.

## Alternatives

- **Edit `DESIGN.md` only.** Loses the rejected options.
- **An ADR per feature.** They turn into specs with the decision buried inside, too long to read before changing something.
- **Keep the amendment trail in the ADR.** Makes the current decision hard to find; git already holds the history.

## Consequences

Few ADRs, each short enough to read before touching the area. Authors have to separate the decision from the design, which takes judgement. Reviewers can reject an ADR for being a spec.
