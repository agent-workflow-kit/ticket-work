.PHONY: verify test live lint fmt fmt-check typecheck mdlint

verify: lint fmt-check typecheck test mdlint

test:
	uv run pytest

# The live suite (docs/live-suite.md): real tools and hosts, read-only; never in CI. Memory is
# capped (a runaway child fails with MemoryError instead of taking the machine down).
live:
	systemd-run --user --scope -p MemoryMax=4G -p MemorySwapMax=0 timeout 900 uv run pytest tests/live -m live -p no:cacheprovider -o addopts="--strict-markers --tb=no"

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

fmt-check:
	uv run ruff format --check .

typecheck:
	uv run pyright

mdlint:
	uv run pymarkdown --config .pymarkdown.json scan -r --respect-gitignore .
