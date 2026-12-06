Fixes #

## What and why

## Checks

- [ ] The issue's "Done when" check passes
- [ ] Contract and message changes are additive (new fields optional, nothing renamed or retyped)
- [ ] Every migration in this PR is safe for the version already running, and was read before running
- [ ] Workers changed here are still safe to run twice
- [ ] Model config changes include a replay eval comparison
- [ ] Docs that change with this code are updated (`docs/`, `README.md`, `CLAUDE.md`)
