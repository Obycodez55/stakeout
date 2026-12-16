default:
    @just --list

lint:
    uv run ruff check .
    uv run ruff format --check .
    uv run mypy
    uv run lint-imports

fmt:
    uv run ruff check --fix .
    uv run ruff format .

typecheck:
    uv run mypy

test:
    uv run pytest -m "not contract"

test-unit:
    uv run pytest -m "not integration and not contract"

test-contract:
    uv run pytest -m contract

gen-contracts:
    find packages/contracts/python/src/stakeout_contracts -name '*.py' -delete
    uv run datamodel-codegen

infra-up:
    docker compose -f infra/docker-compose.yml up -d --wait
    uv run python -m stakeout_shared.storage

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
    uv run python -m stakeout_shared.capture_switch {{platform}} {{state}}

eval set *args:
    uv run stakeout-evals run {{set}} {{args}}

eval-synthetic:
    uv run pytest services/evals/tests/test_synthetic_run.py

eval-score run_id:
    uv run stakeout-evals score {{run_id}}

token user *args:
    uv run python -m stakeout_shared.auth {{user}} {{args}}

dlq *args:
    uv run python -m stakeout_shared.dlq {{args}}

bus-tail stream:
    uv run python -m stakeout_shared.bus {{stream}}

eval-compiler *args:
    uv run stakeout-evals compiler {{args}}
