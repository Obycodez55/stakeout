# ADR-0004: Native workspaces, `just` and mprocs for the monorepo

**Status:** accepted
**Date:** 2026-12-06

## Context

The repo holds Python services (API, workers, shared code) and TypeScript apps (web app, extension, generated contract types). Local development runs infrastructure (Postgres, Redis, MinIO), an API, several workers and a web app at once, and speech-to-text and local models need the Mac's GPU, which containers can't reach. There is one builder, and CI time is not yet a problem.

## Decision

- **uv workspace** for Python packages and **pnpm workspace** for TypeScript packages, each with one lockfile.
- **`just`** as the single command runner over both (`just dev`, `just test`, `just lint`, `just gen-contracts`, `just replay <dir>`).
- **Docker Compose** for infrastructure only. Our own processes run natively under **mprocs**, one pane per process, started by `just dev`.
- **GitHub Actions path filters** so CI runs only the jobs a change affects, with the final `ci` job still gating everything.
- Production v1 stays Docker Compose on one VPS, one image per service.

## Alternatives

- **Turborepo or Nx.** Built around JavaScript; Python tasks would need wrapper scripts or a plugin. Their main benefit, build caching, isn't needed at this size.
- **moon.** Handles Python and Node properly, with caching and affected-only runs. The best upgrade path, but another tool and config to learn before it pays off.
- **Bazel or Pants.** Far more setup and maintenance than one builder can justify.
- **Everything in Docker locally.** Slower reloads, and containers on macOS can't use the GPU, so STT and local models would still run outside.
- **Tilt.** Strong for Kubernetes-style development; more than a Compose-based setup needs.
- **Make instead of `just`.** Works everywhere, but its syntax and tab rules make a polyglot command list harder to read and maintain.

## Consequences

- Each language uses its own standard tooling; nothing custom to learn beyond a `justfile` and an `mprocs.yaml`.
- No build caching or automatic "affected" detection beyond CI path filters; a change to shared contracts reruns both languages' jobs.
- Developers install `just` and `mprocs` (both via Homebrew).
- Revisit (likely moving to moon) if CI regularly takes over ~10 minutes, or the number of packages grows enough that working out what a change affects gets hard.
