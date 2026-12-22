.PHONY: install generate-data export-kb index-runbooks test test-live lint playground

install:
	uv sync --extra lint

generate-data:
ifeq ($(CHECK),1)
	uv run --no-sync python data/generate_synthetic_data.py --check
else
	uv run --no-sync python data/generate_synthetic_data.py
endif

export-kb:
	uv run --no-sync python data/export_kb.py

index-runbooks:
	uv run --no-sync python -m app.knowledge --rebuild

test:
	uv run --no-sync pytest -m "not live"

test-live:
	uv run --no-sync pytest -m "live"

lint:
	uv run --no-sync ruff check app data tests
	uv run --no-sync ruff format --check app data tests

playground:
	agents-cli playground
