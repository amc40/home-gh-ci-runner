.PHONY: check test lint shell

check: lint test shell

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

test:
	uv run pytest -q --cov --cov-report=term-missing

shell:
	bash -n provision.sh
	shellcheck provision.sh
