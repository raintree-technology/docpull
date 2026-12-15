# Scenarios

Replay a docpull project against an in-memory site, with no network, and keep the evidence.

```bash
uv run --locked --all-extras python -m tests.scenario run tests/scenarios/refused-page-keeps-lock.yaml --out /tmp/evidence
```

Exit 0 when every `expect` holds, 1 when one fails, 2 when the file is invalid.
`uv run pytest tests/test_scenarios.py` runs every scenario here.

## Schema

```yaml
name: str
description: str                 # optional
sources:                         # added before step 1 runs
  - name: str
    url: https URL
    discover: bool               # optional, default false
    discovered_urls: [URL]       # optional
steps:
  - name: str                    # optional
    pages:                       # optional; changes the site, then runs
      URL: text                  # wrapped in an article page
      URL: "<html>..."           # text starting with < is served as is
      URL: 401                   # status code; 500 and up raise like the real client
      URL: null                  # remove; unknown URLs answer 404
    run: sync --source a         # a docpull command, or a list of them
    expect:                      # optional; checks the last command of the step
      exit: int
      status: success|partial|failed   # run.json of the run the command created
      lock: moved|kept|absent          # lock run_id against before the command
      lock_has: [URL]                  # URLs in the locked run
      lock_lacks: [URL]
```

## Evidence

`DIR/REPORT.md` has one row per command. `DIR/NN-step/cmd-K/` holds `command.txt`,
`stdout.txt` and `stderr.txt` tails, `run.json`, `errors.jsonl`, `lock.json` (run_id,
lock_hash and sorted URLs before and after), `docpull.yaml.diff` and `expect.json`.
In `lock moved`, `hash` means the run_id held but the lock file changed.

## Example

```yaml
name: refused-page-keeps-lock
sources:
  - name: a
    url: https://a.example.com/
    discovered_urls: [https://a.example.com/1]
steps:
  - pages:
      https://a.example.com/: index
      https://a.example.com/1: one refunds
    run: sync --run-id r1
    expect: {exit: 0, lock: moved}
  - pages:
      https://a.example.com/1: 401
    run: sync --run-id r2
    expect: {exit: 1, status: partial, lock: kept, lock_has: [https://a.example.com/1]}
```
