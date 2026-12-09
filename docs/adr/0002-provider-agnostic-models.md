# ADR-0002: Provider-agnostic model layer

**Status:** accepted
**Date:** 2026-12-06

## Context

Stakeout uses AI models for trigger checks, vision, summaries, Q&A, speech-to-text and embeddings, on every stream, continuously. Prices, speed and quality change quickly across providers (Anthropic, OpenAI, Groq, Google, local models), and model cost is the largest running cost.

## Decision

Code asks for a **role** (`verifier`, `notes`, `fuser`, `vision`, `compiler`, `summarizer`, `qa`, `stt`, `embed`), never a specific provider. Config maps each role to a provider and model, with fallbacks. Each provider gets an adapter built on its official SDK. Model choices are made by running the replay evaluation, not by preference.

## Alternatives

- **One provider, called directly.** Simplest to start, but every switch means touching code across stages, and an outage or price change hits everything at once.
- **A third-party gateway library (e.g. LiteLLM) as the interface.** Saves adapter code, but its abstraction leaks provider differences (structured output, vision, caching) and ties our interface to its release cycle. It can still be used inside an adapter.

## Consequences

- No lock-in; switching a model is a config change backed by eval numbers.
- Every call is logged with provider, model, tokens, cost and latency.
- Development can run fully on local models at $0.
- Provider-specific features (prompt caching, batch pricing) live inside adapters, so the shared interface stays small and some savings take extra adapter work.
