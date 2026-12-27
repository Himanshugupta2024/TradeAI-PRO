"""Atomic file I/O helpers for JSON persistence."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any


def _open_unique_temp(
    parent: Path,
    prefix: str,
    suffix: str,
    *,
    max_attempts: int = 8,
) -> tuple[int, str]:
    """Create a unique temp file without CPython tempfile's PermissionError spin-loop.

    On Windows Low Mandatory Level tokens, ``os.access(dir, os.W_OK)`` returns True
    even when creating a file fails with ``PermissionError(13)``. CPython's
    ``tempfile.mkstemp`` catches ``PermissionError`` and retries ``TMP_MAX`` times.
    Opening directly with ``O_CREAT | O_EXCL`` retries only on ``FileExistsError``.
    """
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOINHERIT", 0)
    )
    for _ in range(max_attempts):
        candidate = str(parent / f"{prefix}{uuid.uuid4().hex}{suffix}")
        try:
            fd = os.open(candidate, flags, 0o600)
            return fd, candidate
        except FileExistsError:
            continue
    raise FileExistsError(f"Could not create unique temp file in {parent} after {max_attempts} attempts")


def atomic_write_json(
    path: str | Path,
    data: Any,
    *,
    indent: int | None = None,
    ensure_ascii: bool = True,
    default: Any = None,
    encoding: str = "utf-8",
) -> None:
    """Write JSON atomically using temp-file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = _open_unique_temp(target.parent, f".{target.name}.", ".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            json.dump(data, f, indent=indent, ensure_ascii=ensure_ascii, default=default)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise
