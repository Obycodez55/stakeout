ts_files := 'apps packages/api-client "*.{json,mjs}"'

default:
    @just --list

lint: lint-py lint-ts

lint-py:
    uv run ruff check .
    uv run ruff format --check .
    uv run mypy
    uv run lint-imports

lint-ts:
    pnpm exec eslint .
    pnpm exec prettier --check {{ts_files}}

fmt:
    uv run ruff check --fix .
    uv run ruff format .
    pnpm exec prettier --write {{ts_files}}

typecheck: typecheck-py typecheck-ts

typecheck-py:
    uv run mypy

typecheck-ts:
    pnpm -r --if-present typecheck

test: test-py test-ts

test-py:
    uv run pytest -m "not contract"

test-ts:
    pnpm -r --if-present test

test-unit: test-ts
    uv run pytest -m "not integration and not contract"

test-contract:
    uv run pytest -m contract

gen-contracts:
    find packages/contracts/python/src/stakeout_contracts -name '*.py' -delete
    uv run datamodel-codegen
    find packages/contracts/typescript -name '*.d.ts' -delete
    pnpm --filter @stakeout/contracts run generate

# The web app's types for the API, from the app's own OpenAPI schema; no server needed
gen-api-client:
    #!/usr/bin/env bash
    set -euo pipefail
    schema="$(mktemp)"
    trap 'rm -f "$schema"' EXIT
    uv run stakeout-api-openapi > "$schema"
    pnpm --filter @stakeout/api-client exec openapi-typescript "$schema" -o src/schema.d.ts

build-web:
    pnpm --filter web build

# Load apps/extension/.output/chrome-mv3 unpacked in Chrome
build-extension:
    pnpm --filter extension build

# Sign-in and other browser flows against a real API; needs `just infra-up` and `just db-upgrade`
web-e2e *args:
    pnpm --filter web exec playwright test {{args}}

web-e2e-install *args:
    pnpm --filter web exec playwright install {{args}} chromium

infra-up:
    docker compose -f infra/docker-compose.yml up -d --wait
    uv run stakeout-ensure-bucket

infra-down:
    docker compose -f infra/docker-compose.yml down

dev: infra-up
    mprocs

db-upgrade:
    uv run alembic -c services/shared/alembic.ini upgrade head

db-revision msg:
    uv run alembic -c services/shared/alembic.ini revision --autogenerate -m "{{msg}}"

replay-build src name *args:
    uv run stakeout-capture build {{src}} {{name}} {{args}}

replay-synth:
    uv run stakeout-capture synth

replay-record stream name *args:
    uv run stakeout-capture record {{stream}} {{name}} {{args}}

replay name *args:
    uv run stakeout-capture replay {{name}} {{args}}

replay-push set:
    uv run stakeout-capture push {{set}}

replay-pull set:
    uv run stakeout-capture pull {{set}}

replay-clean *args:
    uv run stakeout-capture clean {{args}}

sse-load *args:
    uv run stakeout-sse-load {{args}}

capture-worker:
    uv run stakeout-capture worker

perception-worker:
    uv run stakeout-perception

chat-worker:
    uv run stakeout-perception chat

understanding-worker:
    uv run stakeout-understanding

triggers-worker:
    uv run stakeout-triggers

bot:
    uv run stakeout-delivery bot

delivery-worker:
    uv run stakeout-delivery worker

vapid-keys:
    @uv run stakeout-delivery vapid-keys

capture-switch platform state:
    uv run stakeout-capture-switch {{platform}} {{state}}

eval set *args:
    uv run stakeout-evals run {{set}} {{args}}

eval-synthetic:
    uv run pytest services/evals/tests/test_synthetic_run.py

eval-score run_id:
    uv run stakeout-evals score {{run_id}}

token user *args:
    uv run stakeout-token {{user}} {{args}}

dlq *args:
    uv run stakeout-dlq {{args}}

bus-tail stream:
    uv run stakeout-bus-tail {{stream}}

eval-compiler *args:
    uv run stakeout-evals compiler {{args}}
