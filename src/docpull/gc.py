"""``docpull gc``: prune old project runs, frozen archives, and query indexes.

Runs accumulate under ``.docpull/runs/<run_id>/``, each lock writes a frozen
archive to ``.docpull/artifacts/<sha256>.zip``, and queries build
``.docpull/search/<sha256>.sqlite``. :func:`collect_garbage` keeps the newest
runs plus every run something still points at (the context lock, latest-run,
releases, and citation files listed in ``docpull.yaml`` ``ci.citations``) and
removes the rest. It is a dry run unless ``dry_run=False``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from ._fileutil import file_lock
from .project import (
    _RUN_ID_RE,
    _SYNC_LOCK_FILENAME,
    ProjectError,
    ProjectPaths,
    _connect_index,
    _read_context_lock,
    find_project_root,
    load_project_config,
    project_paths,
)

logger = logging.getLogger(__name__)

__all__ = [
    "GC_SCHEMA_VERSION",
    "GCError",
    "add_hold",
    "collect_garbage",
    "load_holds",
    "release_hold",
    "run_gc_cli",
    "run_hold_cli",
]

GC_SCHEMA_VERSION = 1

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_INDEX_SUFFIXES = (".sqlite", ".sqlite.lock", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal")
# Tables in the project index keyed by run; diffs are keyed by both ends.
_RUN_TABLES = ("documents", "chunks", "errors", "source_health", "reviews", "exports", "runs")


class GCError(ProjectError):
    """Garbage collection cannot proceed safely."""


def collect_garbage(
    root: Path | None = None,
    *,
    keep: int = 5,
    older_than_days: float | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Plan, and unless ``dry_run``, delete unreferenced runs, archives, and indexes.

    The newest ``keep`` runs are kept, plus every protected run. Failed and dry
    runs have no documents and do not count toward ``keep``. With
    ``older_than_days`` a run must also be older than that many days to go.
    ``bytes_freed`` is what was freed, or in a dry run what would be.
    """
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise GCError("keep must be at least 1")
    if older_than_days is not None and older_than_days < 0:
        raise GCError("older_than_days must be zero or more")
    project_root = find_project_root(root or Path.cwd())
    paths = project_paths(project_root)
    if dry_run or not paths.state.is_dir():
        return _collect(project_root, paths, keep, older_than_days, dry_run=True)
    # Same lock as sync: no run, lock, or index write can interleave with deletion.
    with file_lock(paths.state / _SYNC_LOCK_FILENAME):
        return _collect(project_root, paths, keep, older_than_days, dry_run=False)


def _collect(
    project_root: Path,
    paths: ProjectPaths,
    keep: int,
    older_than_days: float | None,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    state = paths.state.resolve() if paths.state.exists() else paths.state
    runs = _list_runs(paths, state)
    protected = _protected_runs(project_root, paths)
    newest = [run_id for run_id, _ in sorted(runs.items(), key=lambda item: (-item[1], item[0]))]
    counted = [run_id for run_id in newest if not _has_no_documents(paths.runs / run_id)]
    retained = set(counted[:keep]) | (set(protected) & set(runs))
    cutoff = None if older_than_days is None else time.time() - older_than_days * 86400
    doomed = sorted(
        run_id for run_id in runs if run_id not in retained and (cutoff is None or runs[run_id] < cutoff)
    )
    retained = set(runs) - set(doomed)

    lock = _read_context_lock(paths.context_lock)
    lock_digest = _artifact_digest(lock.get("artifact") if lock else None)
    artifacts = _plan_artifacts(paths, state, retained, lock_digest)
    remaining_digests = {digest for digest in _archive_digests(paths, state) if digest not in artifacts}
    if lock_digest:
        remaining_digests.add(lock_digest)
    indexes = _plan_indexes(paths, state, remaining_digests)

    run_targets = [_safe_target(paths.runs / run_id, state) for run_id in doomed]
    artifact_targets = [_safe_target(paths.state / "artifacts" / f"{d}.zip", state) for d in artifacts]
    bytes_freed = sum(_size(path) for path in (*run_targets, *artifact_targets, *indexes))

    if not dry_run:
        # Rows go first: if gc is interrupted, the folders left behind are found by the next
        # one, but rows without a folder would break `diff`. Clear any such rows too.
        orphaned = _indexed_run_ids(paths.index) - set(runs) - set(protected)
        _delete_index_rows(paths.index, [*doomed, *sorted(orphaned)])
        for path in run_targets:
            _remove(path, state)
        for path in (*artifact_targets, *indexes):
            _remove(path, state)

    return {
        "schema_version": GC_SCHEMA_VERSION,
        "dry_run": dry_run,
        "kept_runs": [run_id for run_id in newest if run_id in retained],
        "protected": dict(sorted(protected.items())),
        "deleted_runs": doomed,
        "deleted_artifacts": sorted(artifacts),
        "deleted_indexes": sorted(path.name for path in indexes),
        "bytes_freed": bytes_freed,
    }


def _list_runs(paths: ProjectPaths, state: Path) -> dict[str, float]:
    """Map each run directory to its completion time (epoch seconds)."""
    if not paths.runs.is_dir():
        return {}
    result: dict[str, float] = {}
    for entry in paths.runs.iterdir():
        if not _RUN_ID_RE.fullmatch(entry.name) or entry.name in {".", ".."}:
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue  # never follow a link out of the project, never treat a file as a run
        _safe_target(entry, state)
        result[entry.name] = _run_time(entry)
    return result


def _run_payload(run_dir: Path) -> dict[str, Any]:
    try:
        payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        # Callers keep such runs and fall back to the directory mtime.
        logger.debug("Unreadable run.json in %s: %s", run_dir, err)
        return {}
    return payload if isinstance(payload, dict) else {}


def _has_no_documents(run_dir: Path) -> bool:
    return _run_payload(run_dir).get("status") in {"failed", "dry_run"}


def _run_time(run_dir: Path) -> float:
    payload = _run_payload(run_dir)
    if payload:
        for key in ("finished_at", "generated_at", "started_at"):
            value = payload.get(key)
            if isinstance(value, str):
                try:
                    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
    return run_dir.stat().st_mtime


def _protected_runs(project_root: Path, paths: ProjectPaths) -> dict[str, str]:
    protected: dict[str, str] = {}

    def protect(run_id: Any, reason: str) -> None:
        if isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id):
            protected.setdefault(run_id, reason)

    lock = _read_context_lock(paths.context_lock)
    if lock:
        protect(lock.get("run_id"), "context_lock")
    if paths.latest_run.is_file():
        protect(paths.latest_run.read_text(encoding="utf-8").strip(), "latest_run")
    for run_id, tag in _release_runs(paths):
        protect(run_id, f"release:{tag}")
    for run_id, hold in load_holds(paths).items():
        protect(run_id, f"hold:{hold.get('reason') or 'unspecified'}")
    for run_id, source in _citation_runs(project_root):
        protect(run_id, f"citation:{source}")
    return protected


# --- legal holds -------------------------------------------------------------
# A hold keeps a run, its frozen archive, and its index rows through every gc,
# whatever the retention settings say, until it is released.

HOLDS_FILENAME = "holds.json"


def _holds_path(paths: ProjectPaths) -> Path:
    return paths.state / HOLDS_FILENAME


def load_holds(paths: ProjectPaths) -> dict[str, dict[str, Any]]:
    path = _holds_path(paths)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        # Fail closed: an unreadable holds file must not let gc delete held runs.
        raise GCError(f"Cannot read {path}: {err}; fix or remove it before running gc") from err
    holds = data.get("holds") if isinstance(data, dict) else None
    if not isinstance(holds, dict) or not all(isinstance(hold, dict) for hold in holds.values()):
        raise GCError(f'{path} must look like {{"holds": {{"RUN_ID": {{...}}}}}}; fix or remove it')
    return holds


def _write_holds(paths: ProjectPaths, holds: dict[str, dict[str, Any]]) -> None:
    path = _holds_path(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"schema_version": 1, "holds": holds}, indent=2, sort_keys=True) + "\n", "utf-8"
    )
    os.replace(tmp, path)


def add_hold(run_id: str, *, reason: str, root: Path | None = None) -> dict[str, Any]:
    if not _RUN_ID_RE.fullmatch(run_id):
        raise GCError(f"Invalid run id: {run_id!r}")
    paths = project_paths(find_project_root(root or Path.cwd()))
    with file_lock(paths.state / _SYNC_LOCK_FILENAME):
        # Checked under the lock: a gc that held it may just have deleted the run.
        if not (paths.runs / run_id).is_dir():
            raise GCError(f"No run {run_id} in {paths.runs}")
        holds = load_holds(paths)
        hold = {
            "reason": reason.strip() or "unspecified",
            "created_at": datetime.now().astimezone().isoformat(),
        }
        holds[run_id] = hold
        _write_holds(paths, holds)
    return hold


def release_hold(run_id: str, *, root: Path | None = None) -> bool:
    paths = project_paths(find_project_root(root or Path.cwd()))
    with file_lock(paths.state / _SYNC_LOCK_FILENAME):
        holds = load_holds(paths)
        if run_id not in holds:
            return False
        del holds[run_id]
        _write_holds(paths, holds)
    return True


def run_hold_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull hold", description="Keep runs through gc and retention (legal holds)"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("add", help="Hold a run")
    add.add_argument("run_id")
    add.add_argument("--reason", required=True, help="Why the run is held, e.g. a matter or ticket id")
    release = sub.add_parser("release", help="Release a hold")
    release.add_argument("run_id")
    sub.add_parser("list", help="List holds")
    args = parser.parse_args(argv)
    try:
        if args.action == "add":
            add_hold(args.run_id, reason=args.reason)
            print(f"Held {args.run_id}: {args.reason}")
        elif args.action == "release":
            if not release_hold(args.run_id):
                print(f"docpull hold: {args.run_id} is not held", file=sys.stderr)
                return 1
            print(f"Released {args.run_id}")
        else:
            holds = load_holds(project_paths(find_project_root(Path.cwd())))
            for run_id, hold in sorted(holds.items()):
                print(f"{run_id}\t{hold.get('created_at', '')}\t{hold.get('reason', '')}")
            if not holds:
                print("No holds")
    except (GCError, ProjectError) as err:
        print(f"docpull hold: {err}", file=sys.stderr)
        return 1
    return 0


def _release_runs(paths: ProjectPaths) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if paths.releases.is_dir():
        for release_json in sorted(paths.releases.glob("*/release.json")):
            try:
                payload = json.loads(release_json.read_text(encoding="utf-8"))
            except (OSError, ValueError) as err:
                logger.warning(
                    "Unreadable release file %s; its run is not protected by it: %s", release_json, err
                )
                continue
            if isinstance(payload, dict):
                found.append((str(payload.get("run_id") or ""), release_json.parent.name))
    if paths.index.is_file():
        try:
            conn = _connect_index(paths.index)
            try:
                if _table_exists(conn, "releases"):
                    found.extend(
                        (str(row[0]), str(row[1])) for row in conn.execute("SELECT run_id, tag FROM releases")
                    )
            finally:
                conn.close()
        except sqlite3.Error as err:
            # Without the release list a released run could be deleted; refuse instead.
            raise GCError(f"Cannot read releases from {paths.index}: {err}") from err
    return found


def _citation_runs(project_root: Path) -> list[tuple[str, str]]:
    from .impact import ImpactError, _load_inputs

    if not project_paths(project_root).config.exists():
        return []
    config = load_project_config(project_root)
    found: list[tuple[str, str]] = []
    for item in config.ci.citations:
        path = (project_root / item).resolve()
        if not path.is_file():
            continue  # a missing citation file references nothing
        try:
            citations, _ = _load_inputs([path], [])
        except ImpactError as err:
            raise GCError(f"Cannot read citation file {item}: {err}") from err
        for citation in citations:
            found.append((str(citation.get("pack_version") or ""), item))
    return found


def _artifact_digest(artifact: Any) -> str | None:
    digest = artifact.get("sha256") if isinstance(artifact, dict) else None
    return digest if isinstance(digest, str) and _DIGEST_RE.fullmatch(digest) else None


def _archive_digests(paths: ProjectPaths, state: Path) -> list[str]:
    directory = paths.state / "artifacts"
    if not directory.is_dir():
        return []
    digests = []
    for entry in sorted(directory.glob("*.zip")):
        if entry.is_file() and not entry.is_symlink() and _DIGEST_RE.fullmatch(entry.stem):
            _safe_target(entry, state)
            digests.append(entry.stem)
    return digests


def _plan_artifacts(
    paths: ProjectPaths, state: Path, retained: set[str], lock_digest: str | None
) -> list[str]:
    """Archives whose snapshotted run is gone and that the lock does not pin."""
    doomed = []
    for digest in _archive_digests(paths, state):
        if digest == lock_digest:
            continue
        run_id = _archive_run_id(paths.state / "artifacts" / f"{digest}.zip")
        if run_id is None or run_id in retained:
            continue  # unreadable archives are kept: we cannot prove they are unused
        doomed.append(digest)
    return doomed


def _archive_run_id(archive: Path) -> str | None:
    try:
        with zipfile.ZipFile(archive) as bundle:
            payload = json.loads(bundle.read("run.json").decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile, RuntimeError):
        return None
    run_id = payload.get("run_id") if isinstance(payload, dict) else None
    return run_id if isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id) else None


def _plan_indexes(paths: ProjectPaths, state: Path, remaining_digests: set[str]) -> list[Path]:
    """Query index files whose archive is deleted or was never there."""
    directory = paths.state / "search"
    if not directory.is_dir():
        return []
    doomed = []
    for entry in sorted(directory.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        digest, suffix = entry.name[:64], entry.name[64:]
        if _index_suffix(suffix) and _DIGEST_RE.fullmatch(digest) and digest not in remaining_digests:
            doomed.append(_safe_target(entry, state))
    return doomed


_VECTOR_SIDECAR_RE = re.compile(r"^\.vectors-[a-z0-9._-]+\.sqlite(?:-wal|-shm|-journal)?$")


def _index_suffix(suffix: str) -> bool:
    """Query index files and vector sidecars (``<digest>.vectors-<model>.sqlite``)."""
    return suffix in _INDEX_SUFFIXES or bool(_VECTOR_SIDECAR_RE.fullmatch(suffix))


def _safe_target(path: Path, state: Path) -> Path:
    """Resolve ``path`` and refuse anything that is not strictly inside ``.docpull``."""
    resolved = path.resolve()
    state_root = state.resolve()
    if resolved == state_root or not resolved.is_relative_to(state_root):
        raise GCError(f"Refusing to delete outside the project state directory: {path}")
    return resolved


def _size(path: Path) -> int:
    if path.is_symlink() or not path.exists():
        return 0
    if path.is_file():
        return path.lstat().st_size
    total = 0
    for directory, _, files in os.walk(path):
        for name in files:
            try:
                total += (Path(directory) / name).lstat().st_size
            except OSError:
                continue  # removed mid-scan: the size is an estimate
    return total


def _remove(path: Path, state: Path) -> None:
    target = _safe_target(path, state)
    if target.is_symlink():
        raise GCError(f"Refusing to delete a symbolic link: {target}")
    if target.is_dir():
        shutil.rmtree(target)
    elif target.exists():
        target.unlink()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    return row is not None


def _indexed_run_ids(index: Path) -> set[str]:
    if not index.is_file():
        return set()
    conn = _connect_index(index)
    try:
        if not _table_exists(conn, "runs"):
            return set()
        return {str(row[0]) for row in conn.execute("SELECT run_id FROM runs")}
    finally:
        conn.close()


def _delete_index_rows(index: Path, run_ids: list[str]) -> None:
    """Drop index rows for deleted runs so history, diff, and status never name them."""
    if not run_ids or not index.is_file():
        return
    conn = _connect_index(index)
    try:
        with conn:  # one transaction: all rows go, or none do
            marks = ",".join("?" for _ in run_ids)
            for table in _RUN_TABLES:
                if _table_exists(conn, table):
                    conn.execute(f"DELETE FROM {table} WHERE run_id IN ({marks})", run_ids)  # nosec B608
            if _table_exists(conn, "diffs"):
                conn.execute(
                    f"DELETE FROM diffs WHERE from_run_id IN ({marks}) OR to_run_id IN ({marks})",  # nosec B608
                    [*run_ids, *run_ids],
                )
    finally:
        conn.close()


def _format_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"


def _retention_defaults() -> dict[str, Any]:
    try:
        config = load_project_config(find_project_root(Path.cwd()))
    except ProjectError:
        return {}  # no readable project config: use the built-in retention defaults
    return config.retention.model_dump() if config.retention is not None else {}


def run_gc_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull gc",
        description="Remove old project runs, frozen archives, and query indexes (dry run unless --yes)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=None,
        help="Newest runs to keep (default: retention.keep_runs in docpull.yaml, else 5)",
    )
    parser.add_argument(
        "--older-than",
        type=float,
        dest="older_than_days",
        metavar="DAYS",
        help="Only delete runs older than DAYS (default: retention.max_age_days)",
    )
    parser.add_argument("--yes", action="store_true", help="Delete; without it nothing is removed")
    parser.add_argument("--json", action="store_true", help="Print the plan or result as JSON")
    args = parser.parse_args(argv)
    retention = _retention_defaults()
    if args.keep is None:
        args.keep = retention.get("keep_runs") or 5
    if args.older_than_days is None:
        args.older_than_days = retention.get("max_age_days")
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    if args.older_than_days is not None and args.older_than_days < 0:
        parser.error("--older-than must be zero or more")
    try:
        payload = collect_garbage(keep=args.keep, older_than_days=args.older_than_days, dry_run=not args.yes)
    except ProjectError as err:
        print(f"docpull gc: {err}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    verb = "Would delete" if payload["dry_run"] else "Deleted"
    print(
        f"{verb} {len(payload['deleted_runs'])} run(s), {len(payload['deleted_artifacts'])} archive(s), "
        f"{len(payload['deleted_indexes'])} index file(s), {_format_bytes(payload['bytes_freed'])}"
    )
    for run_id in payload["deleted_runs"]:
        print(f"  run {run_id}")
    for run_id, reason in payload["protected"].items():
        print(f"  protected {run_id} ({reason})")
    planned = payload["deleted_runs"] or payload["deleted_artifacts"] or payload["deleted_indexes"]
    if payload["dry_run"] and planned:
        print("Dry run: nothing was removed. Re-run with --yes to delete.")
    return 0
