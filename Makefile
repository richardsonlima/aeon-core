.PHONY: help install test lint lint-docs format typecheck check docs dist clean

help: ## list the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-10s %s\n", $$1, $$2}'

install: ## install the dev environment from uv.lock
	uv sync --group dev --extra runtime

test: ## run the test suite
	uv run --no-sync pytest

lint: ## check style
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .

lint-docs: ## check markdown (needs Node.js) and JSON files
	npx --yes markdownlint-cli2@0.17.2 $$(git ls-files '*.md')
	git ls-files -z '*.json' | xargs -0 -n1 python3 -m json.tool > /dev/null

format: ## fix style
	uv run --no-sync ruff check --fix .
	uv run --no-sync ruff format .

typecheck: ## run mypy in strict mode
	uv run --no-sync mypy --strict

check: lint typecheck test ## everything CI checks before a pull request

docs: ## build the docs site in a separate Python 3.12 environment
	UV_PROJECT_ENVIRONMENT=.venv-docs uv sync --python 3.12 --group docs --extra runtime
	UV_PROJECT_ENVIRONMENT=.venv-docs uv run --no-sync mkdocs build --strict

dist: ## build the wheel and sdist and check their contents
	rm -rf dist
	uv build
	uv run --no-project --python 3.12 scripts/check_dist.py dist

clean: ## remove build and cache files
	rm -rf build dist site .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov
