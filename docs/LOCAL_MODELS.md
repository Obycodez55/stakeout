# Local Models — Considerations

> **Status:** Reference, not yet acted on · **Date:** 2026-12-06
>
> Notes for running Stakeout's model roles locally (via Ollama and MLX) during development. Revisit when we reach the model layer (implementation plan phase 2.4) and speech-to-text (phase 2.5). Nothing here has been downloaded yet.

---

## 1. Why local models

- Build and test the whole pipeline at **$0** model cost.
- Work offline and iterate fast without rate limits.
- Give the replay evals a local baseline to compare cloud models against.

Local mode is mainly for **development and plumbing**. Whether a local model is good enough for any role in real use is decided by the replay evals, not assumed.

---

## 2. Development machine (snapshot, 2026-12-06)

| Item | Value |
|---|---|
| Chip | Apple M1 Pro (6 performance + 2 efficiency cores, 14-core GPU) |
| Memory | 16 GB unified (shared by CPU and GPU) |
| Free disk | ~97 GB |
| Ollama | Installed (v0.40.19). Models present: `llama3.2` (3B), `deepseek-r1:1.5b`, `gemma3:270m` |
| Docker Desktop | Memory limit 8 GB, 8 CPUs |

**Memory is the constraint, not compute.**

---

## 3. Key constraints

1. **Docker on macOS cannot use the GPU.** Ollama and Whisper must run **natively on macOS**, not in containers. Docker only runs Postgres, Redis and MinIO (~1 GB together).
2. **Docker's memory limit is too high.** Docker can hold memory up to its limit. Lower it from 8 GB to **~4 GB** (Docker Desktop → Settings → Resources → Memory) before running local models alongside it.
3. **Unified memory is shared.** Every model loaded, plus its context (KV cache), competes with macOS, the browser, the editor and Docker.

---

## 4. Memory budget (16 GB)

| Item | Approx. memory |
|---|---|
| macOS, browser, editor, Claude app | ~5–6 GB |
| Docker (limit lowered to 4 GB; our services use ~1 GB) | up to 4 GB |
| Whisper large-v3-turbo via MLX | ~2 GB |
| One ~4B model, 8k context | ~3.5–4 GB |
| Embedding model | ~0.7 GB |
| **Total** | **~15–16 GB** (workable, tight) |

Rules of thumb for this machine:

- **3–4B models:** the sweet spot.
- **~8B models:** only when loaded on their own.
- **12B+:** not viable.

---

## 5. Recommended models per role

Download sizes were checked against the Ollama registry on 2026-12-06.

| Role | Model | Download | Notes |
|---|---|---|---|
| `verifier` + `vision` | `qwen3-vl:4b` | 3.3 GB | Text and images in one model: covers two roles with one loaded model |
| `embed` | `embeddinggemma` | 0.6 GB | Small, good for retrieval |
| `stt` | Whisper large-v3-turbo via `mlx-whisper` (not Ollama) | ~1.6 GB | Runs on the GPU via MLX; expected faster than real time on 5-second chunks |
| Strong tier (optional) | `qwen3:8b` | 5.2 GB | Summaries/Q&A; load on its own, swapped in on demand |

### Alternatives to try if a pick underperforms

| Model | Download | Use |
|---|---|---|
| `qwen3:4b` | 2.5 GB | Text-only verifier |
| `phi4-mini` | 2.5 GB | Text-only verifier |
| `granite4:3b` | 2.1 GB | Text-only verifier |
| `llama3.2:3b` | 2.0 GB | Already installed; baseline |
| `qwen3-vl:2b` | 1.9 GB | Vision if memory gets tight |
| `qwen2.5vl:3b` | 3.2 GB | Vision alternative |
| `gemma3:4b` | 3.4 GB | Text + vision alternative |
| `qwen3-embedding:0.6b` | 0.6 GB | Embedding alternative |
| `nomic-embed-text` | 0.3 GB | Smallest embedding option |

### Skip on this machine

- `gemma3n:e2b` / `e4b`: 7.8–9.8 GB in Ollama's default tags; too heavy here.
- `deepseek-r1:1.5b` (installed): too weak, and spends time on reasoning output. Can be removed to free ~1 GB.
- `gemma3:270m` (installed): too small for any role.

---

## 6. Settings

| Setting | Value | Why |
|---|---|---|
| `OLLAMA_MAX_LOADED_MODELS` | `2` | Stops models silently piling up in memory |
| Context (`num_ctx`) | `8192` | Enough for verifier windows; keeps the KV cache small |
| `OLLAMA_KEEP_ALIVE` | `10m` | Unloads idle models |
| Structured output | Ollama `format` with a JSON schema | Verifier answers must parse reliably |
| Qwen3 thinking | Off for verifier calls | Speed; we only need yes/no + confidence |

Rough speed expectations on the M1 Pro (to confirm by measuring): ~30–40 tokens/s for 4B models, ~15–25 tokens/s for 8B.

---

## 7. Setup commands (when we get there)

Not run yet. Core set, ~3.9 GB:

```bash
ollama pull qwen3-vl:4b
```

```bash
ollama pull embeddinggemma
```

Optional strong tier, 5.2 GB:

```bash
ollama pull qwen3:8b
```

Speech-to-text (installed with the perception worker; downloads the turbo model on first use, ~1.6 GB):

```bash
uv add mlx-whisper
```

---

## 8. How this plugs into the model layer

- An `ollama` adapter and an `mlx` STT adapter implement the same interface as the cloud adapters (see [DESIGN.md §11.1](DESIGN.md) and [ADR 0002](adr/0002-provider-agnostic-models.md)).
- A `local` **config profile** maps every role to local models, e.g. `verifier: [ollama:qwen3-vl:4b]`.
- The **strong tier stays on a cloud model by default**, even in local mode, unless explicitly switched.
- The replay evals report accuracy, latency and cost for local vs. cloud per role.

---

## 9. When to revisit

- When implementing phases 2.4 (model layer) and 2.5 (speech-to-text).
- When newer small models are released (the local landscape changes every few months).
- If development moves to a machine with more memory (32 GB+ opens up 8–14B models comfortably).
- If memory pressure shows up during development (switch to `qwen3-vl:2b`, a smaller Whisper, or hosted STT).

## 10. Open questions

1. Is `qwen3-vl:4b` accurate enough as a verifier, or do we need a separate text model?
2. Whisper turbo vs. a distilled model: which gives the best accuracy-to-latency on this machine?
3. Can a local strong tier (`qwen3:8b`) produce acceptable summaries, or should summaries always use the cloud?
