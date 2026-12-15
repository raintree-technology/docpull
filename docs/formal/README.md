# Flow statecharts

Each page draws one user-visible flow as a statechart and lists the bugs found
in it. The statecharts are documentation, not a proof: nothing checks them
against the code.

What runs against the real code:

- `tests/test_sync_properties.py` drives `sync`, scoped and dry-run syncs,
  `remove`, `add`, `export` and `install --frozen` in random order against an
  offline site whose pages change and fail, and checks the lock invariants in
  [cache-lock.md](cache-lock.md) after every step. Run
  `HYPOTHESIS_PROFILE=deep uv run --locked --all-extras python -m pytest tests/test_sync_properties.py`
  for 500 sequences instead of 40.
- The regression tests below, one or more per fixed bug.

| Flow | Statechart | Tests against the code |
| --- | --- | --- |
| Fetch run lifecycle | [fetch-pipeline.md](fetch-pipeline.md) | `tests/test_fetch_lifecycle.py` |
| Crawl and politeness | [crawl-politeness.md](crawl-politeness.md) | `tests/test_crawl_regressions.py` |
| Cache and lockfile | [cache-lock.md](cache-lock.md) | `tests/test_sync_properties.py`, `tests/test_cache_lock_regressions.py` |
| Jobs, monitor, MCP | [jobs-monitor-mcp.md](jobs-monitor-mcp.md) | `tests/test_monitor_fetch_failures.py` |

The fetch, crawl and jobs flows have no property test yet.
