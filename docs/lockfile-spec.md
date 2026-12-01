# Context lock specification, version 1

`.docpull/context.lock.json` records what a DocPull project depends on: its
sources, the run that was pinned, and the content hash of every locked page.
Any tool can read it. The JSON Schema is
[`src/docpull/schemas/context-lock.v1.schema.json`](../src/docpull/schemas/context-lock.v1.schema.json);
`tests/test_lockfile_spec.py` is the conformance suite.

## Fields

| Field | Meaning |
| --- | --- |
| `schema_version` | `1` for this spec |
| `generated_at` | When the lock was written (RFC 3339, UTC). Not part of `lock_hash` |
| `docpull_version` | The writer's version. Not part of `lock_hash` |
| `project` | Project name from `docpull.yaml` |
| `run_id` | The pinned run, or `null` before the first sync |
| `sources[]` | One entry per source: `name`, `url`, `type`, `discover`, `discovered_urls`, and when set `fetch` (per-source fetch options), `search` (query and backend of a search source), `alias` |
| `source_urls` | Every https URL the lock covers: source URLs plus discovered URLs, deduplicated in order |
| `source_specs` | Every source's `url` as written, including typed specs such as `pypi:requests` |
| `content_hashes` | Sorted sha256 of every locked page's content |
| `content_hash_summary` | `{algorithm: "sha256", hash, record_count, content_hash_count}`; `hash` is sha256 of `content_hashes` joined with `\n` |
| `exports` | Context-pack exports made from this lock |
| `artifact` | `{sha256, format, schema_version}` of the frozen run archive in `.docpull/artifacts/` |
| `vectors` | Optional embedding sidecar pin: `{model, dim, count, sha256}` |
| `lock_hash` | See below |

Credentials never appear in a lock. `sources[].auth` names the environment
variable a credential comes from, not its value.

## `lock_hash`

Remove `generated_at`, `docpull_version` and `lock_hash` from the object,
serialize the rest as JSON with keys sorted, no ASCII escaping
(`ensure_ascii=False`), default separators (`", "` and `": "`), encode as UTF-8,
and take the sha256 hex digest. Two locks with the same `lock_hash` pin the same
sources and the same content.

## Versioning policy

- Within version 1, writers may add optional fields. Readers must ignore fields
  they do not know. Required fields are never removed or renamed.
- A change that alters the meaning of an existing field, removes a field, or
  changes `lock_hash` input bumps `schema_version` to 2, with a new schema file.
  DocPull keeps reading version 1 locks for at least one major release after
  version 2 ships.
- `docpull install --frozen` refuses a lock whose `schema_version` it does not
  support, rather than guessing.
