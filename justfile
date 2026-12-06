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
    uv run pytest

test-unit:
    uv run pytest -m "not integration"
