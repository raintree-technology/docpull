# Security Policy

## Security Features

- **HTTPS-only fetching**: docpull rejects non-HTTPS targets and re-validates every request URL, including redirect targets.
- **SSRF controls with connect-time pinning**: private, loopback, link-local, and cloud metadata addresses are blocked, and hostname resolution is pinned at connect time to prevent DNS rebinding.
- **Scoped authenticated crawling**: sitemap discovery stays on the crawl origin, and sensitive headers are stripped from off-origin requests and cross-origin redirects.
- **robots.txt enforcement**: robots.txt is fetched through the same validated transport path, and fetch or parser failures fail closed.
- **Path traversal protection**: output paths are validated and generated filenames are sanitized.
- **XXE protection**: sitemap XML is parsed with `defusedxml`.
- **Download guardrails**: response size limits, timeout controls, and retry backoff are enforced in the HTTP client.

## Reporting Vulnerabilities

Report security issues to **support@raintree.technology**.

Include: description, reproduction steps, potential impact.

Do not open public GitHub issues for security vulnerabilities.

## Secrets

Secrets are managed in Infisical. Do not commit real `.env` files or keep them on
development devices.

## Supply Chain Security

- Python dependencies in `pyproject.toml` declare supported minimum versions; JavaScript SDK dependencies are pinned in `bun.lock`.
- Dependabot opens update PRs for the `uv` and `bun` lockfiles.
- Every PR and push to `main` runs `bun run validate` in `.github/workflows/ci.yml`, including the SSRF, credential-scoping, robots, and indexing regression tests. Publishing runs the same gate first.
- `pip-audit` and `bandit` are dev extras for local audits: `uv run --extra dev pip-audit` and `uv run --extra dev bandit -c pyproject.toml -r src`.
