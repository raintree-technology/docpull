# Contributing

Read [`AGENTS.md`](../AGENTS.md) and the relevant design decisions before changing a
public surface. Keep the local-first evidence boundary intact and add focused tests
for behavior changes.

## Setup

Tool versions come from `mise.toml` (Python, Bun, Node).

```bash
git clone https://github.com/YOUR_USERNAME/docpull.git
cd docpull
mise install
uv sync --locked --all-extras
bun install --frozen-lockfile
pre-commit install
```

## Workflow

```bash
git checkout -b feature/your-feature
# Make changes, add tests
bun run validate
git commit -m "feat: description"  # Use conventional commits
git push origin feature/your-feature
# Open PR on GitHub
```

`bun run validate` runs lint, typecheck, and the Python and SDK tests. CI runs the
same command on every PR, and it must pass to merge. Run `bun run validate:full`
(adds the reproducible release build) before a release-facing change.

## Testing

- `uv run --locked --all-extras python -m pytest -q tests/<area>` while iterating.
- `make test-inventory` reports test counts for pytest, the fully gated pytest
  collection, the SDK, and Python coverage.
- `make benchmark` runs the slow 10,000-page benchmark, kept out of `validate`.

## Standards

- Type hints required (mypy runs in `validate`)
- Tests required for new features
- Ruff and Biome enforce lint and formatting

## Commit Types

`feat:` `fix:` `docs:` `test:` `refactor:` `chore:`
