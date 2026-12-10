"""An exclusive lock for read-validate-modify-write cycles on the job log and the free-reset inventory."""

from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def lock_path(path: Path) -> Path:
    """A stable sibling, so the lock survives the atomic replace of the file it guards."""
    return path.with_name(path.name + ".lock")


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Hold an exclusive `flock` on `<path>.lock` (created, with its directory, if missing)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path(path).open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
