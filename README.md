<p align="center">
  <img src="https://raw.githubusercontent.com/raintree-technology/docpull/main/docs/launch-assets/logo-square-light-400.png" alt="DocPull" width="128" />
</p>

# DocPull

<!-- project-record: docpull -->

**Active open-source project · MIT License**

**Web context for AI agents.** DocPull fetches any public web source, locks exactly
what it fetched, serves agents cited passages from that locked copy, and tells you
when a change upstream breaks something an agent already cited.

A source can be a docs site, a pricing or product page, a changelog, a policy, a
feed, a GitHub repo, an npm or PyPI package, a paper, a standard, a dataset, or a
local PDF. Use DocPull when an agent's answers depend on the live web and you need
to know which pages it used, whether they changed, and how to rebuild the same
context later.

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![PyPI version](https://img.shields.io/pypi/v/docpull.svg?label=package)](https://pypi.org/project/docpull/)
[![License: MIT](https://img.shields.io/github/license/raintree-technology/docpull)](https://github.com/raintree-technology/docpull/blob/main/LICENSE)

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-raintree-technology-docpull-c2b4d54a/badge.svg)](https://www.tensorblock.co/mcp/servers/github-raintree-technology-docpull-c2b4d54a)

<!-- mcp-name: io.github.raintree-technology/docpull -->

## Install and sync your first source

Five commands cover the daily loop:

```bash
pip install docpull
docpull init payments-context                                     # 1. declare sources
docpull add docs.stripe.com stripe.com/pricing npm:stripe github.com/stripe/stripe-node
docpull sync                                                      # 2. fetch and lock
docpull query "retry policy" --max-tokens 4000 > answer.json      # 3. cited passages
docpull impact answer.json                                        # 4. did a change break them?
docpull ci                                                        # 5. gate freshness and quality
```

`docpull add` works out what each input is: a site, a page, a package, a repo, a
paper (`doi:` or arXiv), a feed, an OpenAPI spec, or a PDF.

| Command | What it does |
| --- | --- |
| `init` / `add` | Create `docpull.yaml` and declare web pages, sites, packages, repos, papers, feeds, or files. |
| `sync` | Fetch sources into a new run and pin `.docpull/context.lock.json`. |
| `query` | Return deduplicated passages from locked archives with a token budget and exact source spans. |
| `impact` | Report saved citations that a later source change made stale, contradicted, or broken. |
| `ci` | Check freshness, citation coverage, pack quality, and rights; exit non-zero on a hard gate. |

`docpull --help` lists the core and pack commands. `docpull help --all` lists every
command, and `docpull help <command>` shows its options. No account or paid API is
required: fetching, discovery, extraction, indexing, diffs, and queries run locally.
See [Query locked context](https://github.com/raintree-technology/docpull/blob/main/docs/context-dependencies.md#query-locked-context) for
budget semantics and queries across projects.

![DocPull project diff showing changed pages, local semantic categories, and zero failed URLs](https://raw.githubusercontent.com/raintree-technology/docpull/main/docs/launch-assets/docpull-project-diff-demo.png)

## MCP setup

Install the MCP extra and register the stdio server with the core toolset, which
exposes the query, impact, read, and fetch tools an agent needs day to day:

```bash
pip install 'docpull[mcp]'
claude mcp add --transport stdio docpull -- docpull mcp --toolset core
```

Add `--toolset project` or `--toolset packs` (repeat or comma-separate) for more
tools; the default is `all`. Project writes stay off unless you pass
`--allow-project-writes`. See [MCP server](#mcp-server) for HTTP and the full list.

Without MCP, install the agent skill so Claude Code, Codex or Cursor answer from
the lock through the CLI:

```bash
docpull skills install              # all three; --agent claude|codex|cursor for one
```

## Ready-made packs

Popular sources are prebuilt in the signed public
[registry](https://github.com/raintree-technology/docpull-registry). A pack is a
recipe: source URLs, pinned pages, and content hashes, never content. DocPull
fetches the pages on your machine and reports which still match:

```bash
docpull add stripe@latest
```

With `docpull[provenance]` installed, DocPull checks the registry index against
the built-in signing key and refuses an index that does not verify. On 6.11, set
`DOCPULL_REGISTRY_PUBLIC_KEY=k2wv0zPUlj88D66zXXQD86Knnt66MoJN2ztFitdDg00=` instead.

Packs rebuild daily from [`registry/catalog.yaml`](https://github.com/raintree-technology/docpull/blob/main/registry/catalog.yaml); a new
version appears only when the pages changed.

## GitHub Action

Check saved citations on every pull request. The action runs `docpull ci`, keeps
one comment on the PR ("2 cited claims changed upstream"), and fails on a hard gate:

```yaml
permissions:
  contents: read
  pull-requests: write
steps:
  - uses: actions/checkout@v4
  - uses: raintree-technology/docpull@v6.12.0
    with:
      args: --citations evidence/answers.json
```

See [Context CI](https://github.com/raintree-technology/docpull/blob/main/docs/context-ci.md#github-actions) for inputs and outputs.

## Why use DocPull

- **Reproduce agent context.** Stable IDs, hashes, manifests, and lockfiles show which
  source versions produced an answer or artifact.
- **Detect web drift.** Sync and diff docs, product and pricing pages, changelogs,
  policies, feeds, repositories, packages, standards, and local documents.
- **Catch stale citations.** `docpull impact` marks each saved citation valid, stale,
  contradicted, or broken; on a controlled
  [benchmark](https://github.com/raintree-technology/docpull/blob/main/bench/results/stale-citations/REPORT.md) it caught every changed
  fact that a cache-only agent would have kept serving. On
  [real page histories](https://github.com/raintree-technology/docpull/blob/main/bench/results/stale-citations-wayback/REPORT.md) from the
  Internet Archive it flagged half as many passages as page hashing, at 94% recall
  (labels from a model-reviewed sample).
- **Keep web text from steering agents.** Query results withhold passages that
  match prompt-injection patterns and say how many were withheld.
- **Keep evidence inspectable.** Markdown, NDJSON, SQLite, citations, and provenance
  sidecars remain readable without a hosted service.
- **Choose the downstream surface.** Export context for agent clients, vector import,
  data workflows, or a versioned context-pack release.
- **Keep expensive routes explicit.** Browser and cloud rendering require an explicit
  choice and can be blocked with a zero-dollar budget.

## How it works

```text
declared sources → local acquisition → versioned evidence → diff and validation → export
```

`docpull diff` compares runs with hash-based change reports, and
`docpull export context-pack --target cursor` writes context for an agent client.
Source URLs, content hashes, run IDs, and citations travel with every artifact.

DocPull's v3 pack contract separates raw extraction, agent-ready context, and
eval-grade evidence. Validate the level a downstream system requires:

```bash
docpull pack prepare packs/docs --eval-grade
docpull pack validate packs/docs --level eval
docpull ci --prepare
```

`docpull ci` checks freshness, citation coverage, pack quality, rights metadata, and
other configured gates. It writes `context-ci.report.json` and `CONTEXT_CI.md`, then
exits non-zero when a hard gate fails.

## Supported surfaces

| Surface | Use it for | Start here |
| --- | --- | --- |
| CLI | Fetch, sync, diff, validate, and export | [`docs/cli-recipes.md`](https://github.com/raintree-technology/docpull/blob/main/docs/cli-recipes.md) |
| Python SDK | Embed acquisition in Python applications | [`docs/surface-contract.md`](https://github.com/raintree-technology/docpull/blob/main/docs/surface-contract.md) |
| MCP server | Give local agent clients source tools | [MCP server](#mcp-server) |
| TypeScript SDK | Read local packs and invoke the CLI from Node or Bun | [`sdk/js/README.md`](https://github.com/raintree-technology/docpull/blob/main/sdk/js/README.md) |
| Agent plugin | Install the supported MCP workflow in an agent client | [`plugin/README.md`](https://github.com/raintree-technology/docpull/blob/main/plugin/README.md) |

Common source shapes include static and server-rendered websites, OpenAPI documents,
feeds, papers, public GitHub repositories, npm and PyPI packages, standards, datasets,
transcripts, Wikimedia pages, product and policy pages, and local PDF or office files.
See [context-pack workflows](https://github.com/raintree-technology/docpull/blob/main/docs/context-packs.md) for the complete surface.

## MCP server

```bash
pip install 'docpull[mcp]'
docpull mcp                                   # stdio, every tool
docpull mcp --toolset core,project            # fewer tools for a smaller agent context
```

| Toolset | Tools |
| --- | --- |
| `core` | `context_query`, `context_impact`, `read_doc`, `grep_docs`, `list_indexed`, `ensure_docs`, `list_sources`, `fetch_url`, `project_status` |
| `project` | `project_status`, `project_outdated`, `project_install`, `project_sync`, `project_update` |
| `packs` | Pack builders, `pack_*`, `graph_*`, `export_pack`, `audit_pack`, `refresh_pack`, `intelligence_bundle`, `workflow_run` |
| `all` | Everything above plus `render_url`, `explain_routes`, `validate_policy`, `serve_pack_status`, `add_source`, `remove_source` |

`DOCPULL_MCP_TOOLSET=core` sets the same choice from the environment. Calling a tool
outside the enabled toolsets returns an error that names the toolset to add.

For clients that speak Streamable HTTP, run the same server locally:

```bash
pip install 'docpull[mcp,serve]'
docpull mcp --transport http --toolset core   # http://127.0.0.1:8765/mcp
```

The HTTP server has no authentication. It binds 127.0.0.1 by default, rejects
requests whose Host or Origin header is not a loopback address (DNS rebinding
protection), and refuses a non-loopback `--host` unless you also pass `--allow-remote`.

## Limits and security boundary

DocPull is an evidence-acquisition engine, not a hosted competitive-intelligence
product. It owns fetching, explicit rendering adapters, versioning, citations,
hashing, validation, replay, and export. Downstream products own scheduling, human
review, approved claims, legal conclusions, accounts, and notifications.

The default path does not handle complex interactive browser workflows, CAPTCHAs,
stealth scraping, or private dashboards. JavaScript rendering is explicit. Authenticated
sources require environment-variable references; DocPull does not persist credential
values in project artifacts.

Security defaults include HTTPS-only fetching, robots.txt compliance, SSRF and DNS
rebinding protections, redirect guards, XXE protection, and path-traversal checks. Read
the [web-source boundary](https://github.com/raintree-technology/docpull/blob/main/docs/scraping-boundary.md), [security posture](https://github.com/raintree-technology/docpull/blob/main/docs/compliance.md),
and [evidence-engine decision](https://github.com/raintree-technology/docpull/blob/main/docs/adr/0001-evidence-acquisition-engine.md) before
extending acquisition behavior.

## Documentation and evidence

- [CLI recipes](https://github.com/raintree-technology/docpull/blob/main/docs/cli-recipes.md) — Common commands and advanced workflows.
- [Context dependencies](https://github.com/raintree-technology/docpull/blob/main/docs/context-dependencies.md) — Project and lockfile model.
- [Context Pack Contract v3](https://github.com/raintree-technology/docpull/blob/main/docs/context-pack-contract-v3.md) — Artifact levels and compatibility.
- [Public contracts](https://github.com/raintree-technology/docpull/blob/main/docs/contracts.md) — Schemas and versioning rules.
- [Alternatives](https://github.com/raintree-technology/docpull/blob/main/docs/alternatives.md) — Browser automation and hosted extraction tradeoffs.
- [JavaScript SDK and loaders](https://github.com/raintree-technology/docpull/blob/main/docs/sdk-js.md) — TypeScript client and LangChain/LlamaIndex loaders.
- [Dependency security](https://github.com/raintree-technology/docpull/blob/main/docs/dependency-security.md) — Locked dependency sets and optional parser support.
- [Evaluation lab](https://github.com/raintree-technology/docpull/blob/main/bench/docs/index.md) — Reproducible methods, results, and claim boundaries.
- [Changelog](https://github.com/raintree-technology/docpull/blob/main/docs/CHANGELOG.md) — Release history.

## Raintree open-source system

DocPull owns evidence acquisition and reproducible agent context. It can be used
independently; the sibling projects do not imply a required integration or shared
release cycle.

| Project | Responsibility |
| --- | --- |
| [Raintree Standards](https://github.com/raintree-technology/raintree.standards) | Defines governed requirements and evidence. |
| [Trellis](https://github.com/raintree-technology/trellis) | Enforces shared JavaScript and TypeScript code policy. |
| [HIG Doctor](https://github.com/raintree-technology/hig-doctor) | Audits interface source and provides HIG guidance. |
| [PolicyStrata](https://github.com/raintree-technology/policystrata) | Tests cross-layer policy behavior. |

See the [Raintree open-source portfolio](https://raintree.technology/tools)
for current lifecycle and distribution links.

## Project policies

[Contributing](https://github.com/raintree-technology/docpull/blob/main/.github/CONTRIBUTING.md) · [Code of Conduct](https://github.com/raintree-technology/docpull/blob/main/CODE_OF_CONDUCT.md) · [Security](https://github.com/raintree-technology/docpull/blob/main/.github/SECURITY.md) ·
[Metrics and evidence limits](https://github.com/raintree-technology/docpull/blob/main/METRICS.md) · [Source repository](https://github.com/raintree-technology/docpull) ·
[MIT License](https://github.com/raintree-technology/docpull/blob/main/LICENSE)
