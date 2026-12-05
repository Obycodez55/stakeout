# ADR 0002: Provider-agnostic model layer

- **Status:** Accepted
- **Date:** 2026-12-06

## Context
Stakeout uses AI models for trigger checks, vision, summaries, Q&A, speech-to-text and embeddings. Prices, speed and quality change quickly across providers (Anthropic, OpenAI, Groq, Google, local models).

## Decision
Code asks for a **role** (`verifier`, `vision`, `compiler`, `summarizer`, `qa`, `stt`, `embed`), never a specific provider. Config maps each role to a provider and model, with fallbacks. Each provider gets an adapter built on its official SDK. Model choices are made by running the replay evaluation, not by preference.

## Consequences
- No lock-in; switching a model is a config change.
- Every call is logged with provider, model, tokens, cost and latency.
- Development can run fully on local models at $0.
- Some provider-specific features (e.g. prompt caching details) live inside adapters, so the shared interface stays small.
