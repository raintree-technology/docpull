"""Small filesystem helpers: atomic writes and advisory file locks."""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

try:  # POSIX
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt as _msvcrt
except ImportError:  # not Windows
    _msvcrt = None  # type: ignore[assignment]


@contextlib.contextmanager
def atomic_open(path: Path | str, mode: str = "w", *, encoding: str = "utf-8") -> Iterator[IO[Any]]:
    """Open a unique temp file next to ``path``; on clean exit fsync it and replace ``path``.

    If the body raises, the temp file is removed and ``path`` keeps its old
    content. Each writer gets its own temp file, so concurrent writers never
    clobber each other's half-written temp; the last replace wins atomically.
    """
    if mode not in ("w", "wb"):
        raise ValueError(f"atomic_open supports 'w' and 'wb', not {mode!r}")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode,
            encoding=None if mode == "wb" else encoding,
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        replace_keeping_mode(tmp_name, target)
    except BaseException:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
        raise


def atomic_write_text(path: Path | str, text: str, *, encoding: str = "utf-8") -> None:
    """Write ``text`` to ``path`` atomically (see :func:`atomic_open`)."""
    with atomic_open(path, "w", encoding=encoding) as handle:
        handle.write(text)


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically (see :func:`atomic_open`)."""
    with atomic_open(path, "wb") as handle:
        handle.write(data)


def replace_keeping_mode(temporary: Path | str, target: Path) -> None:
    """``os.replace`` that keeps the permissions of ``target``; temp files are owner-only."""
    with contextlib.suppress(FileNotFoundError):
        os.chmod(temporary, stat.S_IMODE(target.stat().st_mode))
    os.replace(temporary, target)


def _lock(handle: IO[Any]) -> None:
    if _fcntl is not None:
        _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX)
    elif _msvcrt is not None:  # pragma: no cover - Windows
        handle.seek(0)
        while True:
            try:
                _msvcrt.locking(handle.fileno(), _msvcrt.LK_LOCK, 1)
                return
            except OSError:
                continue


def _unlock(handle: IO[Any]) -> None:
    if _fcntl is not None:
        _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
    elif _msvcrt is not None:  # pragma: no cover - Windows
        handle.seek(0)
        with contextlib.suppress(OSError):
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def file_lock(path: Path | str) -> Iterator[None]:
    """Exclusive advisory lock on ``path`` (created if missing), blocking.

    Uses ``fcntl.flock`` on POSIX and ``msvcrt.locking`` on Windows; a no-op
    where neither exists. Advisory only: cooperating writers must all use it.
    """
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as handle:
        _lock(handle)
        try:
            yield
        finally:
            _unlock(handle)


def file_sha256(path: Path) -> str:
    """Stream ``path`` through SHA-256 in 1 MiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
