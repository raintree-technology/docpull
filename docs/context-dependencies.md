# Context Dependencies

DocPull manages public docs and web sources as reproducible context
dependencies for AI agents. The v6 workflow is local-first: aliases resolve
from a bundled catalog, sources are stored in `docpull.yaml`, and syncs write a
`.docpull/context.lock.json` lockfile.

## Workflow

```bash
docpull init my-agent-context
docpull sources list
docpull add stripe react postgres
docpull install
docpull deps
docpull sync
docpull diff
docpull ci --prepare
docpull export context-pack --target codex
```

`docpull add` accepts HTTPS URLs, bundled aliases, and typed known-source
specs. Aliases are source templates, not hosted packages: after resolution,
`docpull.yaml` contains normal validated HTTPS sources and the existing project
workflow owns sync, diff, review, release, and export behavior. Typed project
sources use the same lifecycle, but sync them directly through the matching
pack lane instead of link discovery.

`docpull add` also works out what a loose input is and prints the detected type:

| Input | Becomes |
| --- | --- |
| `docs.stripe.com/api` | `https://docs.stripe.com/api` |
| `https://pypi.org/project/requests`, `https://www.npmjs.com/package/react` | `pypi:requests`, `npm:react` (package) |
| `https://doi.org/10.1038/x`, `10.1038/x`, `https://arxiv.org/abs/2401.01234` | `doi:...`, `arxiv:...` (paper) |
| URL ending in `openapi.json`, `swagger.yaml`, ... | `openapi` |
| URL ending in `/feed`, `/rss`, `rss.xml`, `.atom`, ... | `feed` |
| URL ending in `.pdf` | `pdf` (single URL) |
| `owner/repo`, `https://github.com/owner/repo` | `repo` |

Passing `--type` turns detection off for that input.

## Single documents and PDFs

To track one document (a tax revenue procedure, form instructions, a rate page)
rather than a site, make the source single-URL. Sync then fetches exactly that
URL: no sitemap, no link crawl.

```bash
docpull add https://www.irs.gov/pub/irs-drop/rp-25-32.pdf --type pdf \
  --remote-document-backend pdfplumber
docpull add https://tax.illinois.gov/research/taxrates/income.html --single
docpull sync
docpull diff --json
```

```yaml
sources:
- name: rp-25-32
  url: https://www.irs.gov/pub/irs-drop/rp-25-32.pdf
  type: pdf                          # single + remote_documents: pdf by default
  remote_document_backend: pdfplumber
- name: il-income-rates
  url: https://tax.illinois.gov/research/taxrates/income.html
  single: true
- name: guides
  url: https://docs.example.com/guides
  max_pages: 50                      # per-source cap; overrides crawl.max_pages
crawl:
  max_pages: 500
  remote_documents: off              # project-wide PDF opt-in; sources may override
  remote_document_backend: auto
```

- `single` defaults to on for `type: pdf` and for URLs ending in `.pdf`; set
  `single: false` to crawl from such a URL anyway.
- `max_pages` caps one source; `crawl.max_pages` is only the default.
- Remote PDFs stay off unless allowed: `type: pdf` allows them for that
  source, `crawl.remote_documents: pdf` allows them project-wide, and a source's
  `remote_documents: off` opts it out. Parsing always runs in the local,
  resource-limited worker.
- `remote_document_backend: pdfplumber` (install `docpull[tables]`) renders
  ruled tables as Markdown tables, so bracket rows stay on one line and
  side-by-side tables do not interleave. The default `auto` backend is
  unchanged.
- `docpull sync` reports `success`, `partial` (some documents landed but a page
  or source failed), or `failed`, and exits 0 only on `success`.

## Search sources

A search source locks a query's result set. Sync fetches the pinned result
pages through the normal pipeline (robots, SSRF guards, rights); it never
reruns the query.

```bash
docpull add --search "stripe api rate limits" --search-backend searxng
docpull outdated                     # reruns the query: which results appeared or dropped out
docpull update --discover            # rerun the query and re-pin the result set
```

```yaml
sources:
  - name: search-stripe-api-rate-limits
    url: https://searxng.invalid/search?q=stripe+api+rate+limits   # names the query; never fetched
    search:
      query: stripe api rate limits
      backend: searxng
      max_results: 10
      include_domains: [stripe.com]
    discovered_urls: [...]
```

Free backends: `searxng` (your instance, `DOCPULL_SEARXNG_URL`), `marginalia`,
and `index` (downloaded discovery shards, no network). Paid backends with your
own key: `brave`, `exa`, `parallel`, `tavily`. They are never a default: each
needs its key in `DOCPULL_BRAVE_API_KEY`, `DOCPULL_EXA_API_KEY`,
`DOCPULL_PARALLEL_API_KEY` or `DOCPULL_TAVILY_API_KEY` (a key set for another
tool is not picked up), and `budget.maximum_paid_cost_usd` in `docpull.yaml`
must cover the per-query estimate. `docpull search --backend exa` takes
`--max-cost-usd` the same way.

## Fetch backends (bring your own key)

The native fetcher is the default and the only path that runs without
configuration. A source can opt in to a vendor fetcher instead:

```yaml
budget:
  maximum_paid_cost_usd: 2.00
sources:
  - name: pricing
    url: https://example.com/pricing
    single: true
    fetch_backend: firecrawl     # crawl4ai, firecrawl, jina, context-dev, parallel, tavily
```

| Backend | Key | Returns | Cost estimate per page |
| --- | --- | --- | --- |
| `crawl4ai` | your server in `DOCPULL_CRAWL4AI_URL` (optional `DOCPULL_CRAWL4AI_TOKEN`) | HTML | free (self-hosted) |
| `firecrawl` | `DOCPULL_FIRECRAWL_API_KEY` | HTML | $0.002 |
| `jina` | `DOCPULL_JINA_API_KEY` (optional) | HTML | free without a key, $0.002 with one |
| `context-dev` | `DOCPULL_CONTEXT_DEV_API_KEY` | HTML | $0.002 |
| `parallel` | `DOCPULL_PARALLEL_API_KEY` | Markdown | $0.002 |
| `tavily` | `DOCPULL_TAVILY_API_KEY` | Markdown | $0.002 |

DocPull validates each URL and checks robots.txt locally before calling the
vendor, then runs the same metadata, AI opt-out, conversion and injection
screening on the result. Markdown-only backends (Parallel, Tavily) skip page
meta-robots checks because no HTML comes back. Spend is metered per page against
`budget.maximum_paid_cost_usd`; once the next page would exceed it, the page
fails with `budget_exhausted`. A failed call counts as spent, because the vendor
may bill it, unless the vendor could not be reached or refused it (HTTP 401, 402,
403 or 429). Vendor rate limits are recorded in the run's errors with
`status_code` and `retry_after_seconds`.

Vendor fetchers work page by page, so use them with `single: true`, discovered
URLs, or search sources rather than link crawls.

## Monitor webhooks

DocPull does not watch the web. Monitors you already run can call it when a
page changes:

```bash
export DOCPULL_HOOK_TOKEN=$(openssl rand -hex 24)
docpull monitor hooks --project . --port 8787
# point the vendor webhook at https://<your-proxy>/hooks/$DOCPULL_HOOK_TOKEN
```

The receiver finds the project sources that own the URLs in the payload,
refetches only those (`docpull update <names>`), and runs citation impact for
`ci.citations`. Each event is logged to `.docpull/hooks.jsonl`. The same body
delivered again within five minutes of a successful refetch gets the first reply
and is not processed twice. The receiver binds to 127.0.0.1; expose it through
your own HTTPS proxy or tunnel.

Set `DOCPULL_ALERT_WEBHOOK` to a Slack incoming webhook (or any HTTPS endpoint
that accepts `{"text": ...}`) to get a message when a change newly leaves saved
citations stale, contradicted or broken, when the refetch fails or loses pages,
or when the citations cannot be checked. Changes that keep every citation valid
send nothing.

## Sharing locks across repos

A hub is a directory every project can write to, such as a shared git repository.
Each project publishes a summary of its lock; the report compares them:

```bash
docpull hub publish ../context-hub            # writes projects/<project>.json
docpull hub report ../context-hub             # drift, disputed claims, reliance
docpull hub report ../context-hub --fail-on-drift   # exit 1 for CI
```

A summary holds page URLs with their content hashes, claim digests
(`claim_id` to `value_key`) and the reliance index. No page text or claim values
go into the hub. The report lists pages that projects lock at different
versions, claims whose values differ, and which saved outputs in which project
cite each page.

`publish` refuses to replace a summary that came from another repo, told apart by
a digest of the git remote. Use `--name` when two repos share a project name.

## Social sources (opt-in)

A post and its direct replies, through each network's own API. Nothing social
is fetched unless a source names it with a prefix (a pasted post URL stays a
plain page unless you pass `--type social`):

```bash
docpull add hn:8863                                   # Hacker News, official API
docpull add bsky:bsky.app/post/3l6oveex3ii2l          # Bluesky, public AppView
docpull add mastodon:mastodon.social/@Gargron/1       # any Mastodon instance
docpull add reddit:r/python/comments/abc123           # needs DOCPULL_REDDIT_TOKEN
docpull add x:1234567890                              # needs DOCPULL_X_BEARER_TOKEN
```

Each post and reply becomes a record with its author and publish time; social
records are never first-party. Reddit and X need your own API token; responses
fetched with a token are not written to the shared HTTP cache. robots.txt is
checked on every API host. Up to 30 direct replies are kept per thread.

For pages behind your own login, `auth` on a source sends a credential from an
environment variable (`bearer_env`, `basic_env`, `cookie_env` or `header_env`);
the value is never written to runs, locks or packs.

## Alias Catalog

The bundled catalog includes high-value public docs sources such as `stripe`,
`react`, `nextjs`, `openai`, `postgres`, `rust`, `kubernetes`, `terraform`,
`aws`, and `apple-hig`.

```bash
docpull sources list
docpull sources list --json
```

Each alias records a display title, source URL, homepage, description,
recommended source type, and default discovery preference. Aliases cannot
define auth or credentials. For private sources, add an explicit HTTPS URL with
the existing environment-backed auth options.

## Intent vs. resolved state

The two project files have different owners and must not be confused:

- `docpull.yaml` is **intent**: the sources, aliases, and settings you want.
  You edit it by hand or with `docpull add`, and you commit it.
- `.docpull/context.lock.json` is **resolved state**: what a sync actually
  resolved and fetched (URLs, content hashes, run ID, archive digest). DocPull
  writes it; do not edit it by hand. Commit it when you want reproducible
  installs.

Change intent in `docpull.yaml`, then run `docpull sync` to update the lock.
Default local state directories (`.docpull-cache`, typed-pack caches, skill
exports) resolve against `DOCPULL_HOME` when set, otherwise against the
directory holding the nearest `docpull.yaml`, otherwise the current directory.

## Lockfile

`docpull sync` writes `.docpull/context.lock.json`. `docpull install` validates
the project against that lockfile, or writes a skeleton lockfile when one does
not exist yet.

The lockfile records:

- DocPull version and project name
- resolved aliases and source URLs
- typed source specs such as `pypi:requests`, `rfc:9110`, or a local dataset path
- discovered URLs used by the project
- latest run ID when available
- content hashes and an aggregate hash summary
- a SHA-256 digest for the frozen run archive created by a new sync
- context-pack export metadata when exports are created
- non-secret auth readiness metadata

The lockfile never stores credential values, request headers, cookies, bearer
tokens, or third-party keys. If `docpull.yaml` diverges from the lockfile,
`docpull install` fails clearly so dependency changes are intentional.

Use this to validate dependencies without fetching:

```bash
docpull install
```

Use this to inspect dependency, lockfile, latest run, hash, and export status:

```bash
docpull deps
docpull deps --json
```

Use this to validate and then sync:

```bash
docpull install --sync
```

## Frozen Installation

`docpull install --frozen` restores the captured context without fetching any
source. Each new non-dry sync saves a ZIP archive at
`.docpull/artifacts/<sha256>.zip` and pins its digest in the lockfile.

To restore on another machine:

1. Run `docpull sync` on the source machine to capture the desired context.
2. Transfer `docpull.yaml`, `.docpull/context.lock.json`, and the archive named
   by the lockfile's `artifact.sha256`. Keep the two project files at their
   original relative paths in the new project directory.
3. From that directory, run:

   ```bash
   docpull install --frozen --artifact-dir /path/to/transferred-artifacts
   ```

Omit `--artifact-dir` when the archive is already in `.docpull/artifacts`.
The directory must be local or mounted storage; installation does not download
archives from URLs. The Python equivalent is
`install_project(frozen=True, artifact_dir=Path("/path/to/transferred-artifacts"), root=project_root)`.

Installation verifies the lock and archive digests, stages the run, and rebuilds
the local project index. It preserves captured document, chunk, citation, and
agent-document bytes. If absent from the archive, the run's operational
lock-hash field is filled from the current lock. Source-machine paths in captured
metadata remain historical metadata; index paths point to the restored run.

Missing or changed archives, source drift, unsafe archive paths, and conflicting
existing runs fail before project state changes. Frozen installation never
rewrites the lockfile or substitutes newly fetched content. `--frozen` and
`--sync` are mutually exclusive. Repeating an install verifies the existing run;
it does not overwrite local edits or later artifacts added to that run.

Archives contain retained source content and run artifacts, including any
authorized private content and acquisition output in `_fetch`. They exclude the
project cache, credential configuration, index database, and separate exports.
Transfer them only to recipients allowed to access that content. Exports can be regenerated
with `docpull export context-pack --target codex` after installation.

The archive captures the run at sync time. Later diff, evaluation, or seal files
are not retroactively added to that archive. Existing locks without an artifact
digest remain valid for ordinary installation, which now preserves existing
locks even without local runs. To make an older retained run restorable, export
it with `docpull export context-pack --target codex --run <run-id>`; this pins an
archive if the selected run has none. A lockfile alone cannot recover content
that was never retained.

## Query locked context

`docpull query` retrieves cited passages from one or more projects' locked
archives. It validates each selected lock and archive before returning evidence.
It does not fetch sources or change project files. An archive can be queried
before frozen installation, including on a fresh machine with only the project
manifest, lockfile, and transferred archive.

```bash
# Query the current project's locked context.
docpull query "retry policy" --max-tokens 4000

# Query two locked packs in one response.
docpull query "retry policy" --project ./payments --project ./client --max-tokens 8000

# Restrict evidence to explicit document versions and configured sources.
docpull query "retry policy" --version 2.0 --source client-docs

# Count the budget in real tokens (pip install 'docpull[tokens]').
docpull query "retry policy" --tokenizer tiktoken

# Also match paraphrases with a local embedding model (pip install 'docpull[vectors]').
docpull query "how do I handle failed requests" --retrieval hybrid

# Read transferred archives from a local or mounted directory.
docpull query "retry policy" --artifact-dir /path/to/transferred-artifacts
```

Repeat `--project`, `--version`, `--pack-version`, `--source`, or `--artifact-dir`
to provide multiple values. Filters accept exact matches; values within one
filter are alternatives, and different filters apply together. `--version`
matches document `metadata.version`. Documents without that field do not match
a version filter. `--pack-version` matches the locked run ID. Neither filter
resolves semantic version ranges or infers versions from URLs. A project exposes
the run pinned by its current lock; query separate project roots to compare
retained locks. `--limit` caps distinct passages at 10 by default, up to 100.

Passages that match a high-confidence prompt-injection pattern ("ignore previous
instructions", "you are now ...", chat-template markers such as `<|im_start|>` or
`[INST]`, "BEGIN SYSTEM PROMPT", long zero-width runs, right-to-left overrides) are
withheld. The result reports them under `withheld` with a count per pattern, and
`reason` is `withheld` when nothing else matched. Broader phrases such as "system
prompt", "act as", or `curl ... | sh` are common in legitimate docs and are not
withheld. `--include-flagged` (MCP `include_flagged`) keeps the passages and marks
each with `injection_flags`.

The Python SDK and MCP call the same implementation:

```python
from docpull import ContextQueryError, query_context

result = query_context(
    "retry policy",
    project_roots=["./payments", "./client"],
    max_tokens=8000,
    versions=["2.0"],
)
```

The MCP tool is `context_query`. Its arguments use the SDK names: `query`,
`project_roots`, `max_tokens`, `versions`, `pack_versions`, `sources`, `limit`,
and `artifact_dirs`. Omit `project_roots` to use the process's current project.

The result is JSON with `schema_version: 1`, `status`, `reason`, `budget`,
`results`, and `omitted_passages`. Each result contains `text`, `citations`, and
`omitted_citations`. Ranking uses local lexical matches. Identical passage text
appears once, with citations from each matching document or pack. Internal
whitespace remains intact. Distinct passages take priority over additional
citations for duplicate text.

`max_tokens` defaults to 4000 and must be at least 256. The budget uses
`utf8_bytes_upper_bound`: one UTF-8 byte counts as one budget token. This is a
conservative bound for byte-based tokenizers, not a model-specific token count.
It covers the complete canonical JSON result, including citations, omission
counts, and budget metadata. The CLI's trailing newline and MCP protocol framing
are excluded. SDK callers can use `docpull.context_query.serialize_query_result`
to reproduce the counted representation. Pretty-printing or adding a prompt
requires additional space. No tokenizer data is downloaded.

Paragraphs and fenced code blocks are returned whole or omitted. `budget.used_tokens`
reports the counted response size. `omitted_passages` counts matching passages
excluded by the budget or result limit; `omitted_citations` counts additional
citations excluded by the budget. When no passage fits, `status` is
`insufficient_evidence` and `reason` is `budget_exhausted`. When no passage
matches the query and filters, the reason is `no_matches`. These statuses
describe retrieval, not whether an answer exists elsewhere.

Each citation identifies the pack, locked run, archive SHA-256, source URL,
document ID, content hash, configured source, and document version (declared
or inferred; see document versions below).
`record_index` is the one-based document ordinal in the archive's
`documents.ndjson`, ignoring blank lines. `char_start` and `char_end` select the
exact passage from that record's `content` using Unicode character offsets,
with an exclusive end. `line_start` and `line_end` are one-based inclusive
line numbers within that content. Citation IDs remain stable for the same
archive, record, and span.

`heading_path` lists the Markdown headings above the passage, outermost first,
so `["Auth", "Tokens", "Expiry"]` places it in that section. Ranking also scores
the nearest heading.

When the selected passages come from different documents or versions and state
different values for the same limit, timeout, expiry, size, quota, or price, the
result gains `conflicts`: each names the term and lists every value with its
citation. DocPull flags these and does not pick a winner. Detection is
deliberately strict, so an empty list is not proof that sources agree. If the
conflicts do not fit the budget, `conflicts_omitted` gives their count instead.
Each conflict names the `rule` that matched. Turn detection off for a project
with `query: {conflicts: false}`.

Missing or tampered archives, invalid locks, and source drift fail the whole
query without partial results. The CLI exits with code 1, the SDK raises
`ContextQueryError`, and MCP returns a tool error. The project artifact directory
is searched before additional directories; a corrupt archive is never silently
replaced. Locks without an archive digest require a new sync or an export of
their retained run, as described under frozen installation.

Each query hashes the pinned archive. When the archive changes, sync writes a
full-text index of its passages to `.docpull/search/<artifact-sha256>.sqlite`.
Queries read that index instead of unpacking and splitting the archive. Queries
only read the index, and only when its stored lock facts match the current lock.
A missing, corrupt, or stale index falls back to scanning the archive, with
identical results. Query never writes project files. Default retrieval is
lexical; see hybrid retrieval below for embeddings.

### Hybrid retrieval

`--retrieval hybrid` ranks passages two ways, by query words and by a local
embedding model, and merges the rankings with reciprocal rank fusion. A passage
that shares the query's words still comes first, and passages that say the same
thing in other words can fill the remaining budget. Budgets, filters, and
citations work the same as the default lexical mode.

The model runs on the machine (ONNX via fastembed). It is downloaded once from
Hugging Face into `.docpull/cache/models` (or `DOCPULL_EMBED_CACHE`); after that
hybrid queries run offline. Passage embeddings are cached per model in
`.docpull/cache/vectors.sqlite`, so each passage is embedded once. Pick another
model with `--embedding-model` or `DOCPULL_EMBED_MODEL`. Results carry
`retrieval: {method, model, rrf_k, source}` in hybrid mode only.

To embed at sync time instead, opt in per project or per run:

```yaml
query:
  vectors: true
  embedding_model: BAAI/bge-small-en-v1.5   # optional
```

```bash
docpull sync --vectors
```

Each run that moves the lock then writes
`.docpull/search/<archive-sha256>.vectors-<model>.sqlite` and records
`vectors: {model, dim, count, sha256}` in the lockfile, so the embeddings are
pinned like the archive. Hybrid queries use the sidecar when its rows hash to the
locked value and the model matches, embedding only the query
(`retrieval.source: sidecar`); otherwise they embed at query time
(`retrieval.source: query_time`). An embedding failure never fails the sync: the
sidecar is skipped with a warning. `install --frozen` does not rebuild sidecars,
since that could download a model. Projects that don't opt in get the same
lockfile as before.

## Lifecycle: update, remove, outdated

```bash
docpull outdated            # probe each source's entry page; exit 1 if any changed
docpull outdated --full     # recrawl and compare every page (writes no lock)
docpull update stripe       # refetch one source, carry the rest, pin a complete lock
docpull remove old-docs     # drop a source and re-pin without fetching
```

`update` with no names refetches everything. A plain `docpull sync --source NAME`
still leaves the lock alone; `update` is the way to move the pin for part of a
project.

`outdated` has three depths:

- default probe: refetches each crawl source's entry page.
- `--sitemap`: compares sitemap `<lastmod>` with each locked page's fetch time,
  sends conditional requests (ETag, Last-Modified) for pages without one, and
  refetches only pages that answer with new content. `--max-probes N` (default
  200) caps network requests per source; pages beyond it count as
  `unchecked_urls`. A locked URL missing from the sitemap is reported under
  `possibly_removed_urls`; only a 404 or 410 puts it in `removed_urls`.
- `--full`: recrawls everything into a scratch directory.

Typed sources are checked in every mode: packages compare the locked version with
the registry's latest (or range-resolved) version, repos compare the locked tag or
commit with the live ref, and OpenAPI sources compare the spec hash. Other typed
sources report `unchecked`.

`docpull diff` adds `typed_changes` when a typed source changed between runs:
OpenAPI endpoints, parameters, schema properties, enum values, and response codes
added or removed, and package version, dependency, and license changes. Changes
that can break clients (removals, new required inputs, type changes, removed enum
values, a major version bump) carry `breaking: true` and are listed in
`PROJECT_DIFF.md`.

## Freshness

Every locked record carries `metadata.dates`:

| Field | Meaning | Rules |
| --- | --- | --- |
| `published_at` | When the page says it was published | `page_metadata`, `filing_metadata`, `source_metadata` |
| `updated_at` | When the page or server says it last changed | `page_metadata`, `source_metadata`, `http_last_modified`, `sitemap_lastmod` |
| `observed_at` | When DocPull fetched it | `fetched_at`, `retrieved_at`, `crawled_at` |
| `valid_as_of` | When the locked text was last confirmed | `observed_at`, else the newest page date |

`rules` names the rule that set each field. Page dates later than the fetch are
clamped to the fetch time.

`stale_after` sets how old a lock may get before its records count as aged:

```yaml
freshness:
  stale_after: 60d          # project default
sources:
  - name: changelog
    url: https://example.com/changelog
    stale_after: 7d         # per source; also `docpull add URL --stale-after 7d`
```

Durations take `h`, `d`, or `w`. Without a setting, `feed` sources default to `7d`,
`product` to `14d`, and `package`, `repo`, `openapi`, and `policy` to `30d`. Plain
websites have no default. `stale_after` is policy, not a fetch option, so changing
it does not invalidate the lock.

```bash
docpull outdated --by-age          # offline; exit 1 when any source is aged
```

`stale_after` measures how long ago DocPull fetched a page. To limit how old the
content itself may be, such as news or release notes, set `max_content_age`
(`docpull add URL --max-content-age 365d`, or `freshness.max_content_age` for the
project). It compares the page's own date (`updated_at`, else `published_at`).
It has no built-in default, because an old reference page can still be correct.
Pages with no date are counted as `undated_count`, never as aged.

Each source is `fresh`, `aged` (with `aged_urls` and, under `max_content_age`,
`old_content_urls`), `unknown` (no fetch time), or `no_policy`. `docpull impact`
marks citations that still hold but come from an aged record with `aged: true`
(plus `old_content: true` when the page date is the reason), and adds `aged` to
the summary when any are.

## Version ranges

Typed sources accept ranges, resolved to one exact version at sync time:

```bash
docpull add npm:react@^18
docpull add "pypi:requests@>=2,<3"
docpull add vercel/next.js@^14       # highest matching release tag
```

Ranges use npm spellings (`^`, `~`, `>=`, `<`, `x`, `||`) plus PEP 440 `~=`.
Pre-releases match only when the range names one. For repos, only refs that start
with an operator are ranges, so branch names like `2.x` keep working. The
resolved version lands in the pack metadata and records, so the lock pins it and
`docpull outdated --full` notices when a newer matching version ships.

## Citation impact

Agents that keep citations from `docpull query` can check them after a sync:

```bash
docpull query "retry policy" > answer.json
docpull update
docpull impact answer.json                 # exit 1 if any citation went stale
docpull impact basis.ndjson --pack packs/docs --fail-on broken
```

A citation is `valid` when its document is unchanged or the cited passage still
appears in the new text (`relocated: true` when it moved), `stale` when the
passage is gone, `contradicted` when the closest new passage states a different
value under the same unit (100 to 1000 requests per minute), and `broken` when
the URL left the corpus. Stale and contradicted items name the closest new
passage (`candidate`) and the section the old passage sat in. With `--semantic`
(`docpull[vectors]`), a paraphrase with unchanged numbers is `reworded` and passes.
Matching is local and passage-level. MCP clients call `context_impact` with the
citations inline.

`--fail-on stale` (default) fails on stale, contradicted, or broken items;
`--fail-on contradicted` only on contradicted or broken; `--fail-on broken` only
on broken.
`--no-values` turns off the numeric check, so changed numbers read as stale or
reworded instead of contradicted. Each classified item names the `rule` behind it.

These heuristics are measured against labeled cases in
`tests/fixtures/heuristics/`; `scripts/eval_heuristics.py` prints precision and
recall per rule, and the test suite fails if precision drops below 0.95 for
versions and conflicts or 0.90 for contradicted citations. The cases were written
for the eval, so treat the numbers as a regression gate rather than a measure on
real sites.

## Inventory (CycloneDX and SPDX)

List what an agent's context depended on next to its code dependencies:

```bash
docpull inventory --format cyclonedx --output web-context.cdx.json   # CycloneDX 1.6
docpull inventory --format spdx --output web-context.spdx.json       # SPDX 2.3
```

Each locked page is a CycloneDX `data` component or an SPDX package with its
URL, the sha256 of the text the agent read, the fetch time, and any license,
paywall or payment signal the page declared. The document identifies the lock
by `lock_hash`, so the same lock always produces the same serial number.

### Record of what the agent knew

```bash
docpull inventory --format record --citations answers/pricing.json --output record.json
```

The record lists every locked page (fetch time, content hash, rights signals,
claim count) and, for each saved citation, the page version it was made from,
whether that version is the one the lock pins (`matches_lock`), and the claims
inside the cited span. It does not include page text. Keep it with the answer
for audits and transparency or record-keeping duties; it records what was
known and when, and does not decide whether a use was compliant.

## Cleaning up old runs

Every sync keeps its run, a frozen archive, and a query index. `docpull gc`
removes the old ones:

```bash
docpull gc                    # dry run: show what would go
docpull gc --keep 3 --yes     # keep the newest 3 runs, delete the rest
docpull gc --older-than 30 --yes
```

It never removes the locked run, the latest run, runs a release points at,
runs that a `ci.citations` file cites, or held runs.

Set retention defaults in `docpull.yaml`; flags override them:

```yaml
retention:
  keep_runs: 10
  max_age_days: 90
```

A legal hold keeps a run, its archive and its index through every gc until it
is released. Holds live in `.docpull/holds.json`; if that file cannot be read,
gc refuses to run rather than risk deleting a held run.

```bash
docpull hold add run_20261130 --reason "matter 42"
docpull hold list
docpull hold release run_20261130
```

## Document versions

`docpull query --version` matches `metadata.version`. When a page declares no
version, DocPull reads one from version meta tags (`docsearch:version`, the
Docusaurus docs tag) or the URL path (`/v2/`, `/docs/3.1/`, `/en/5.0/`,
`pkg@1.4`) and records where it came from in `metadata.version_source`. Moving
aliases (`/stable/`, `/latest/`, `/main/`), dates, and long numeric IDs are never
read as versions.

For sites the guess misses, set a per-source regex with one capture group. It
wins over a guessed version but never over one the page declares:

```yaml
sources:
  - name: platform
    url: https://example.com/docs
    version_pattern: "/release-(\\d+)/"   # metadata.version_source: pattern
```

To turn guessing off for a source, set `version_inference: off`; declared and
`version_pattern` versions are kept. `metadata.version_rule` names the rule that
produced a guessed version.

## Languages and rendering

Records carry `metadata.language` (from `<html lang>`) and
`metadata.alternate_languages` (from hreflang links). Per source:

```yaml
sources:
  - name: docs
    url: https://docs.example.com
    languages: [en]      # keep en, en-US, ...; pages with no lang are kept
    render: fallback     # render JS-only pages with the local agent-browser
```

Rendering stays off unless a source sets `render: fallback`, and it never uses a
cloud backend. Source health reports `js_required_count` so you can see which
sources need it.

## Source readiness

`docpull readiness` maps what the last sync recorded onto
[AgentReady](https://agentready.org) v2.0 practices, per source. It reads the
locked run (or `--run RUN`) and fetches nothing, so it is a local read of the
last sync, not a site scan. For a full scan of a site, use a scanner such as
[is-agentic.com](https://is-agentic.com), [ora.ai](https://ora.ai), or
[mintlify.com/score](https://mintlify.com/score).

```bash
docpull readiness                  # one line per source, fails listed by ID
docpull readiness --json           # checks with id, strength, status, evidence, spec
docpull readiness --fail-on must   # exit 1 if any MUST practice fails
docpull readiness --fail-on should # exit 1 if any MUST or SHOULD practice fails
```

The default `--fail-on none` only reports. Every check carries
`spec: agentready-2.0`, because AgentReady IDs have changed between versions.

| ID | Strength | Read from |
| --- | --- | --- |
| AR-FIND-01 | MUST | `robots_blocked_count` in `source-health.json` |
| AR-FIND-03 | SHOULD | a sitemap source, or `sitemap_found` in `source-health.json` |
| AR-FIND-04 | MAY | a fetched `/.well-known/ai-catalog.json`, or `ai_catalog` in `source-health.json` |
| AR-READ-01 | MUST | `js_required_count` (skip reason `js_only_spa`) and records rendered in a browser |
| AR-READ-02 | MUST | soft 404 counts, and `errors.jsonl` 429s without `retry_after_seconds` |
| AR-READ-07 | SHOULD | a fetched `/llms.txt`, or `llms_txt` in `source-health.json` |
| AR-READ-08 | SHOULD | `metadata.jsonld_only_facts` on records |
| AR-ACT-02 | SHOULD | an `openapi` source for the same site in `docpull.yaml` |

A check is `unknown` when the run did not record its signal: carried or failed
sources, typed sources for crawler-only signals, and any signal an older
DocPull version did not write. A source is `fragile` when any MUST check fails.

Crawls write these signals. Discovery reads `/llms.txt` and
`/.well-known/ai-catalog.json` as extra seeds, and soft 404 detection sends
one request per host to a random `/docpull-probe-*` path after a robots check.
Both are on by default and can be turned off in `docpull.yaml`:

```yaml
crawl:
  agent_files: false
  soft_404: false
```

Sources with an explicit URL list (`single: true` or `discovered_urls`) skip
discovery, so their sitemap and agent-file checks stay `unknown`.

## Context CI

Use `docpull ci` to check whether the latest project run is safe for agent
loops. It validates the lockfile, pack score, audit score, coverage confidence,
citation coverage, rights sidecars, eval-grade artifacts, and optional
context predictions:

```bash
docpull ci --prepare
docpull ci --predictions agent-output.jsonl
```

Project thresholds can be set under the optional `ci:` key in `docpull.yaml`.

An org policy file (the `docpull policy` format) can be shared across repos and
checked against every locked page by the `org_policy` gate: allowed and denied
domains and paths, `freshness.max_age_seconds`, `budget.maximum_paid_cost_usd`
(the project's budget may not exceed it), and declared rights:

```yaml
# org-policy.yaml
allowed_domains: [stripe.com, docs.github.com]
freshness: {max_age_seconds: 2592000}
budget: {maximum_paid_cost_usd: 5}
rights: {block_paywalled: true, require_license: false}
```

```bash
docpull ci --policy ../org/org-policy.yaml   # or ci.policy in docpull.yaml
```
See [Context CI](context-ci.md) for the full workflow and GitHub Actions
recipe, and [Context Pack Contract v3](context-pack-contract-v3.md) for the
artifact shape Context CI expects.

## Context Packs

Project exports keep the existing artifact names and target formats. The
exported `manifest.json` now includes additive identity fields such as pack
name, run-backed version, source count, source aliases, content hash summary,
and the project lockfile path when present.

```bash
docpull export context-pack --target codex
docpull export context-pack --target openai
docpull export context-pack --target langchain
```

Each sync run directory, and `docpull pack publish --target agent-docs`, also
writes `ai-catalog.json` next to `llms.txt` and `llms-full.txt`. Serve it at
`/.well-known/ai-catalog.json` (AgentReady AR-FIND-04). It lists the shipped
agent-facing files with relative URLs:

```json
{
  "schema_version": 1,
  "spec": "agentready-2.0",
  "generator": "docpull",
  "resources": [
    {"url": "llms.txt", "type": "text/plain", "title": "llms.txt", "description": "..."},
    {"url": "llms-full.txt", "type": "text/plain", "title": "llms-full.txt", "description": "..."},
    {"url": "_fetch/api/openapi.spec.json", "type": "application/vnd.oai.openapi+json", "title": "...", "description": "..."},
    {"url": "MCP_SNIPPETS.md", "type": "text/markdown", "title": "DocPull MCP server", "description": "..."}
  ]
}
```

OpenAPI entries appear only when the pack captured a spec.

Typed lanes can create the same v3 pack contract for known sources that do not
naturally fit a docs-site crawl: papers, public GitHub repos, npm/PyPI
packages, standards, local datasets, transcripts, and Wikimedia pages. Use the
standalone commands for one-off packs, or add typed specs to a project when
the source should live in `docpull.yaml`.

```bash
docpull paper-pack doi:10.1038/nphys1170 -o packs/papers
docpull repo-pack psf/requests -o packs/repo
docpull package-pack pypi:requests -o packs/package
docpull standards-pack rfc:9110 -o packs/standard
docpull dataset-pack ./metrics.csv -o packs/dataset
docpull transcript-pack ./meeting.vtt -o packs/transcript
docpull wiki-pack wiki:Web_scraping -o packs/wiki

docpull add pypi:requests --type package
docpull add rfc:9110 --type standards
docpull add ./metrics.csv --type dataset
```

PyPI's robots.txt disallows its JSON API (`/pypi/*/json`) for crawlers, and its
project pages sit behind a JavaScript challenge. `pypi:` sources therefore read
the release feed (`/rss/project/<name>/releases.xml`): recent versions with dates
and the one-line summary. License, repository, Python requirement and the long
description are left empty, and the pack says so in `limitations`. npm packages
are unaffected.

Typed project sources do not support `--discover`; the lane source is already
the explicit dependency. Use `docpull pack prepare --eval-grade` or the lane
`--eval-grade` flag before relying on standalone typed packs in agent CI loops.

## Monorepos

DocPull has no workspace mode yet: there is no shared lockfile or shared fetch
cache across projects. In a monorepo, give each package that needs context its
own `docpull.yaml` and lockfile, and commit each lockfile next to its package.
This keeps each package's context pinned and reviewable on its own.

```bash
# Sync and check each package on its own.
(cd packages/payments && docpull sync && docpull ci)
(cd packages/client && docpull sync && docpull ci)

# Query several packages' locked context in one response.
docpull query "retry policy" --project packages/payments --project packages/client

# Install every package from one shared archive directory on CI.
docpull install --frozen --artifact-dir ./context-archives
```

Set `DOCPULL_EMBED_CACHE` to one directory so hybrid retrieval downloads the
embedding model once for every package. Fetch caches stay per project under
`.docpull/cache`, so two packages that depend on the same site fetch it
separately.

## Boundary

This release does not add a hosted registry, marketplace, remote install,
accounts, proprietary web index, or hidden paid execution. The public contract
is the local artifact workflow: dependency manifest, lockfile, sync, diff,
citations, validation, Context CI, and agent-ready exports.
