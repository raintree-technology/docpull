# Cache and lock flow

What a user sees from `docpull sync` to `docpull install --frozen`, and which
steps were found broken.

```mermaid
stateDiagram-v2
    [*] --> Configured: init / add source
    Configured --> Syncing: sync
    Configured --> DryRun: sync --dry-run
    DryRun --> Configured: nothing written
    Syncing --> FullGood: every source fetched
    Syncing --> Scoped: sync --source one
    Syncing --> LostSource: one source raised
    Syncing --> Failed: no documents and errors
    FullGood --> Pinned: archive, lock, latest-run
    Scoped --> OldPin: lock kept
    LostSource --> OldPin: lock kept
    Failed --> OldPin: lock kept
    Pinned --> Exported: export a run
    OldPin --> Exported: export a run
    Exported --> Pinned: pin unchanged
    Pinned --> Restored: install --frozen
    Restored --> Pinned: offline, lock untouched
    Pinned --> Crashed: crash mid write
    Crashed --> Pinned: old file survives

    class DryRun fixed
    class Scoped fixed
    class LostSource fixed
    class Failed fixed
    class Exported fixed
    class Crashed fixed
    class FullGood works
    class Pinned works
    class Restored works
    classDef works stroke:#393
    classDef bug stroke:#c33,color:#c33
    classDef fixed stroke:#393,color:#393
```

Works: full successful sync pins; frozen install is offline and read-only;
a 304 or fetch error never empties cached content (project runs fetch into a
fresh run directory, so no conditional request is sent).

Fixed (bug found, fixed, regression test in `tests/test_cache_lock_regressions.py`):

| Step | Symptom before the fix | Fix in `src/docpull/project.py` |
| --- | --- | --- |
| Dry run | `sync --dry-run` refreshed discovery over the network and rewrote `docpull.yaml`; it also rewrote the lock with no documents | skip discovery on dry run; lock only moves on success |
| Failed run | A run with no documents replaced the lock and `latest-run` | lock moves only when status is `success` |
| Crash mid write | A torn `docpull.yaml` or `context.lock.json` | write through a temp file and `os.replace` |
| Scoped sync | `sync --source a` repinned the lock to a's documents only; b's evidence vanished from the lock and frozen installs | scoped runs keep the old pin |
| Lost source | A source that raised was dropped from the lock while still listed under `sources` | runs with `source_sync_failed` keep the old pin |
| Export | `export --run old` repinned the lock to the old run; with no lock it pinned a partial run | export records itself and never changes the pinned run |

`tests/test_sync_properties.py` runs random sequences of sync, scoped and
dry-run syncs, remove, add, export and frozen install against the real code,
while pages publish new versions or answer 401, 403, 404, 410, 429, 500 or 503.
After every step it checks:

1. A sync never drops a locked page that is still live. Only a 404 or 410, or
   removing its source, takes a page out of the lock.
2. Scoped syncs, dry runs and export never move the pinned run.
3. Frozen install never writes `docpull.yaml` or the lock.
4. Remove takes the source out of the lock and keeps every other source's pages.
5. The pinned run exists and has documents for every source the lock names.
6. `docpull.yaml` always parses.

Not checked by it: crash mid write, cache contents and conditional requests.
Those have regression tests only.
