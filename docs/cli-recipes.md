# DocPull CLI recipes

These examples cover the supported release surface: context dependencies,
v3 pack contracts, validation/preparation, exports, Context CI, document
parsing, OpenAPI packs, explicit rendering, and monitors.

## Finding Commands

`docpull --help` shows the core project commands (init, add, sync, query, impact,
ci, outdated, update, remove, install, status) and the pack commands (pack, pack
build, research, graph, export). Everything else still runs; list it with:

```bash
docpull help --all              # every command by tier, experimental ones marked
docpull help sync               # same as docpull sync --help
```

## MCP Server

```bash
docpull mcp --toolset core                     # query, impact, read, and fetch tools
docpull mcp --toolset core,project             # add project_* tools
DOCPULL_MCP_TOOLSET=packs docpull mcp          # same choice from the environment
docpull mcp --allow-project-writes             # enable project_install/sync/update
docpull mcp --transport http --port 8765       # Streamable HTTP at 127.0.0.1:8765/mcp
```

The default toolset is `all`. The HTTP transport has no authentication, checks
Host and Origin against loopback, and refuses a non-loopback `--host` unless
`--allow-remote` is passed.

## Project Context

```bash
docpull init stripe-docs
docpull add stripe react postgres
docpull install
docpull sync
docpull deps
docpull diff
docpull review
docpull export context-pack --target codex
```

```bash
docpull outdated                # which sources changed upstream (exit 1 if any)
docpull update docs             # refetch one source and re-pin the lock
docpull remove old-docs         # drop a source without refetching the rest
docpull impact answer.json      # which saved citations went stale
```

## Building Packs

Every typed builder runs as `docpull pack build <kind>`:

```bash
docpull pack build                       # list kinds
docpull pack build openapi https://example.com/openapi.json
docpull pack build package npm:react@^18
docpull pack build repo vercel/next.js@^14
```

The older `docpull <kind>-pack` names still work.

## Pack Contract

```bash
docpull https://docs.example.com -o packs/docs
docpull pack validate packs/docs --level raw
docpull pack prepare packs/docs --eval-grade
docpull pack validate packs/docs --level eval
docpull export packs/docs --format openai-vector-jsonl -o exports/openai.jsonl
```

## Local Inputs

```bash
docpull parse ./handbook.pdf -o packs/handbook --backend auto
docpull openapi-pack ./openapi.json -o packs/api
docpull feed-pack ./feed.xml -o packs/feed
docpull paper-pack ./paper.md arxiv:1706.03762 -o packs/papers
docpull repo-pack psf/requests -o packs/repo
docpull package-pack pypi:requests -o packs/package
docpull standards-pack rfc:9110 -o packs/standard
docpull dataset-pack ./metrics.csv -o packs/dataset
docpull transcript-pack ./meeting.vtt -o packs/transcript
```

## Context CI

```bash
docpull ci --prepare
```

Minimal GitHub Actions step:

```yaml
- run: pip install docpull
- run: docpull ci --prepare
```

## Web Search

`docpull search` queries a search backend you choose explicitly. It never calls a
paid search provider.

```bash
# Self-hosted SearXNG with `json` enabled under search.formats in settings.yml
export DOCPULL_SEARXNG_URL=http://localhost:8888
docpull search "rate limit headers" --backend searxng --include-domain docs.github.com

# Marginalia's independent index with the shared public key
docpull search "static site generators" --backend marginalia --max-results 5 --json
```

| Backend | Setup | Notes |
| --- | --- | --- |
| `searxng` | Run a SearXNG instance and pass `--searxng-url` or set `DOCPULL_SEARXNG_URL` | Metasearch across the engines your instance enables; the configured URL is trusted, so it may be local |
| `marginalia` | None; set `DOCPULL_MARGINALIA_KEY` for your own key | The shared `public` key is often rate limited; results carry Marginalia's license, CC-BY-NC-SA 4.0 for free keys |
| `index` | Download shards with `docpull index pull` | Searches installed discovery shards offline; no query leaves the machine. See [Discovery Index](#discovery-index) |

Each query returns at most 20 results. `--include-domain` and `--exclude-domain`
filter results by host. One include domain also narrows the upstream query.
`--include-content` fetches every result through the same local pipeline as
`docpull sync`, with HTTPS-only fetching, private-network blocking, and robots.txt
handling, and attaches the Markdown.

## Discovery Index

A discovery index is a set of SQLite shards. Each shard lists page URLs, titles,
headings, content hashes, and fetch times from synced DocPull projects. Shards
hold no page bodies. You download shards once, then search them offline with
`--backend index`. Use `--include-content` to fetch hits through the local
pipeline.

```bash
# Maintainer: build a shard from one or more synced projects
docpull index build --project ./python-docs --name python-docs --out ./published

# User: download and verify shards, then search offline
docpull index pull https://index.example/v1/manifest.json
docpull search "asyncio timeouts" --backend index
docpull index list
```

`build` writes `<name>.sqlite` and adds its sha256, size, and domains to
`manifest.json` in the output directory. Shard URLs in the manifest are relative
to the manifest.

`pull` requires an HTTPS manifest URL. Pass it as an argument or set
`DOCPULL_INDEX_URL`. DocPull has no default index URL, so nothing downloads
unless you ask. Downloads use the same private-network blocking as page fetches
and refuse redirects. Each shard must match its manifest sha256 before it is
installed. `pull` skips shards that are already current. Before downloading,
`pull` checks the total size against `--max-bytes`, which defaults to 500 MB.

Shards install to `DOCPULL_INDEX_DIR`, or `$XDG_DATA_HOME/docpull/index` when
that is unset. Pass `--index-dir` to `index`, `search`, or `serve` to use
another directory.

## Shared Pack Recipes

A recipe lists a pack's public sources, its pinned page URLs, and the content hash
of every page the publisher synced. It contains no fetched content. When you add
a recipe, DocPull fetches every page locally and reports which pages still match
the publisher's hashes.

```bash
# Consumer: add, sync, and verify a published pack
docpull add stripe-api@2026-10
docpull registry verify stripe-api@2026-10 --json

# Publisher: export a recipe from a synced project
docpull registry export --name stripe-api --version 2026-10 --description "Stripe API reference"
```

`docpull add name@version`:
1. Downloads the recipe through the registry's `index.json`, checking the
   recipe's sha256 against its index entry.
2. Adds the recipe's sources with their pinned URLs.
3. Saves the recipe under `.docpull/registry/`.
4. Runs `docpull sync`.
5. Prints how many pages match, changed, went missing, or are new.

Live pages change, so drift is reported, not treated as an error. Use
`name@latest` for the newest version, or a range such as `name@^2`; the
installed recipe is pinned to the exact version chosen.

```bash
# Install from a local registry checkout instead of the default HTTPS registry
git clone https://github.com/raintree-technology/docpull-registry
docpull registry install stripe-api@^2026 --registry ./docpull-registry

# Publisher: sign index.json; consumers set DOCPULL_REGISTRY_PUBLIC_KEY
openssl genpkey -algorithm ed25519 -out registry-key.pem
docpull registry sign index.json --key registry-key.pem
```

With `DOCPULL_REGISTRY_PUBLIC_KEY` set, an unsigned or tampered `index.json` is
refused. Signing needs `docpull[provenance]`.

The default registry, [raintree-technology/docpull-registry](https://github.com/raintree-technology/docpull-registry),
is signed with this Ed25519 key:

```bash
export DOCPULL_REGISTRY_PUBLIC_KEY=k2wv0zPUlj88D66zXXQD86Knnt66MoJN2ztFitdDg00=
docpull add stripe@latest
```

Recipes may only contain HTTPS crawl sources. Export refuses sources that use
`auth`, so private content never goes into a registry.

The registry is a public GitHub repository, read over HTTPS. Publishing a recipe
means opening a pull request that adds the recipe file and its `index.json`
entry. Set `DOCPULL_REGISTRY_URL` to use another registry.

`docpull registry build` publishes a whole catalog. It syncs each pack in a scratch
project with discovery pinned, exports the recipe, and writes a new version
(`YYYY.M.D`) only when the pinned pages or their hashes changed:

```bash
docpull registry build registry/catalog.yaml --out ./docpull-registry --key registry-key.pem
docpull registry build registry/catalog.yaml --out ./docpull-registry --only stripe
```

The repository's `registry/catalog.yaml` lists the public packs, and
`.github/workflows/registry-rebuild.yml` rebuilds them daily into the default
registry.

Each build also writes what changed, without page content:

- `changes/<pack>.json`: per version, the page URLs added, removed or changed,
  and claim counts (`none`, `minor` or `breaking`) compared from claim digests.
- `CHANGES.md`: every pack that changed in the last 7 days.

A catalog pack can name its `publisher` domain. The build marks it verified when
`https://<domain>/.well-known/docpull-publisher.json` lists the pack:

```json
{"packs": ["stripe"]}
```

`docpull add` prints the publisher and whether it was verified. The check runs on
every build, so removing the file downgrades the pack.

For a private HTTPS registry, set `DOCPULL_REGISTRY_TOKEN`. It is sent as a
bearer token to the registry host only, never to the default public registry,
and redirects are refused.

## Research

`docpull research` answers a question from the web with cited passages. It searches
with the chosen backend and fetches up to `--max-sources` results (default 5,
at most 10) through the local pipeline. It ranks paragraphs with the same scoring
as `docpull query` and returns the best `--max-passages` (default 8), at most three
per source. Each passage keeps its exact character span and source ID.

```bash
docpull research "What is the GitHub REST API rate limit?" --backend searxng \
  --include-domain docs.github.com

# Optional: rewrite the cited passages with a local OpenAI-compatible model
docpull research "What is the GitHub REST API rate limit?" --backend searxng \
  --llm-url http://localhost:11434/v1 --llm-model llama3.1
```

Without a model, the answer is the ranked passages, each ending in a citation such
as `[S1]`. With `--llm-url` and `--llm-model`, the model may answer only from those
passages. Its answer is kept only when every citation names a real source. If it
cites nothing or names an unknown source, the cited passages are returned with a
warning. A model endpoint outside localhost needs `--allow-remote-llm`, because it
may cost money. `--llm-api-key-env NAME` sends a bearer key from the environment.

## Local Extract API

`docpull serve --compat` accepts the request shapes of common hosted extract
endpoints and answers them from the local fetch pipeline. Agent code that already
calls one of those APIs can switch by changing its base URL:

```bash
pip install "docpull[serve]"
docpull serve --compat --port 8765
```

| Route | Request shape | Response shape |
| --- | --- | --- |
| `POST /extract` | Tavily extract: `urls` (string or list) | `results[].raw_content`, `failed_results[]` |
| `POST /contents` | Exa contents: `urls` or `ids`, `text` (bool or `maxCharacters`) | `results[].text`, `statuses[]` |
| `POST /v1/scrape`, `POST /v2/scrape` | Firecrawl scrape: `url`, `formats: ["markdown"]` | `success`, `data.markdown`, `data.metadata` |

Start the server with `--search-backend searxng`, `marginalia`, or `index` to
also serve search shapes. Those are Tavily or Exa `POST /search`, chosen by the
request fields, and Firecrawl `POST /v1/search` and `/v2/search`. The same server
answers Exa `POST /answer` and fills Tavily's `answer` when a search sets
`include_answer`. Both use `docpull research` ranking, plus the model from
`--llm-url` and `--llm-model` when one is configured. A client can
pin a flavor by setting its base URL to `http://127.0.0.1:8765/tavily`,
`/exa`, or `/firecrawl`. Without a search backend, the search routes return
HTTP 501.

The server also runs async jobs in the shapes those APIs use:

| Create | Poll | Notes |
| --- | --- | --- |
| Firecrawl `POST /v1/crawl` or `/v2/crawl` with `url`, `limit` (default 50, at most 500), `maxDiscoveryDepth`, `includePaths`, `excludePaths` | `GET /v{1,2}/crawl/{id}`; `DELETE` cancels | Discovery and fetching use the local crawler. Path filters are regular expressions on the URL path, as in Firecrawl. `creditsUsed` is always 0 |
| Parallel `POST /v1/tasks/runs` with `input` | `GET /v1/tasks/runs/{run_id}`; `GET .../result?timeout=` waits up to 600 seconds | Runs `docpull research`. `output.basis[0].citations` lists each source with its passages as `excerpts`. Needs `--search-backend` |
| Tavily `POST /research` with `input` | `GET /research/{request_id}` returns 202 until done | Runs `docpull research`. Returns `content` and `sources`. Needs `--search-backend` |

Jobs live in memory, so they are lost when the server stops. Finished jobs expire
after 24 hours, and the server keeps at most 200 jobs.

Every page goes through the same fetcher as `docpull sync`. That means
HTTPS-only fetching, private-network blocking, and robots.txt handling. Nothing is
sent to the hosted services. A request takes at most 20 URLs. The server binds to
localhost. Exposing it with `--host 0.0.0.0 --allow-network-bind` also requires
`--api-key-env NAME`, and clients must then send that key as a bearer token or
`x-api-key`. Only Markdown output is served. Other Firecrawl formats return HTTP
400.

## Incremental Crawls

With `--cache`, a repeat crawl skips a page without a request when its sitemap
`lastmod` is unchanged and the saved Markdown file still exists. Pages without
`lastmod` use conditional GET.

```bash
docpull https://docs.example.com --cache --max-age 14d
docpull https://docs.example.com --cache --prune-removed
docpull https://docs.example.com --cache --not-modified-delay 0.1
```

`--max-age` revalidates skipped pages over HTTP after that many days; `0`
disables lastmod skipping. It should stay below `--cache-ttl`, which discards
entries outright. Other output formats always revalidate, since they rewrite
one file per run. `--prune-removed` acts only after a complete sitemap listing.

## Rendering

Rendering is off by default. Explicit rendering uses the canonical
`agent-browser --json` contract locally and inside supported cloud sandboxes.

```bash
docpull render https://example.com/app --runtime local --check
DOCPULL_RENDER_TRUSTED_BROWSER_TARGETS=1 \
  docpull render https://example.com/app --runtime local -o rendered
```

Cloud rendering remains explicit:

```bash
DOCPULL_RENDER_TRUSTED_BROWSER_TARGETS=1 \
  docpull render https://example.com/app --runtime e2b --budget 1
```

## Release Smoke

Run the real-data free/local surface smoke before cutting a release candidate:

```bash
python scripts/real_feature_smoke.py --json --full-mcp --strict-ci --auth-matrix --monitor-soak-minutes 10
```

Cloud/keyed lanes stay explicit:

```bash
python scripts/real_feature_smoke.py --include-cloud --json
```

## Monitors

```bash
docpull monitor init
docpull monitor list
docpull monitor run
docpull monitor report
```

`docpull monitor run NAME --once --webhook https://hooks.example.com/docpull`
POSTs a JSON event when there are new changes or failed refetches. Set
`DOCPULL_WEBHOOK_SECRET` (or name another variable with `--webhook-secret-env`) to
sign it: verify `X-DocPull-Signature-256` as HMAC-SHA256 of
`<X-DocPull-Timestamp>.<body>`. Add `--metrics-out` and `--events-out` for
Prometheus text and a JSONL run log.
