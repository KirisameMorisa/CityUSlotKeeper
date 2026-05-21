"""state.json read/write with atomic replace + cross-platform file lock.

Single source of persisted state. Read is lock-free (atomic rename guarantees
either the old or new file content is visible). Write merges patches under a
lock to prevent races between A/B processes (e.g. during cancel_refill).
"""

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Cross-platform file locking
try:
    import msvcrt  # Windows

    def _lock_fd(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

    def _unlock_fd(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

except ImportError:  # POSIX
    import fcntl  # type: ignore[import-not-found]

    def _lock_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _state_path() -> Path:
    from csk.config import ROOT
    p = os.environ.get("CSK_STATE_PATH")
    if p:
        return Path(p)
    return ROOT / "state.json"


def _lock_path() -> Path:
    return _state_path().with_suffix(".lock")


@contextmanager
def state_lock(timeout: float = 5.0):
    """Acquire exclusive lock on .lock sentinel file."""
    lockfile = _lock_path()
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    lockfile.touch(exist_ok=True)
    fd = os.open(str(lockfile), os.O_RDWR)
    deadline = time.time() + timeout
    while True:
        try:
            _lock_fd(fd)
            break
        except OSError:
            if time.time() > deadline:
                os.close(fd)
                raise RuntimeError(f"state_lock timeout after {timeout}s")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            _unlock_fd(fd)
        finally:
            os.close(fd)


def read_state() -> dict[str, Any]:
    p = _state_path()
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def write_state(patch: dict[str, Any], *, replace: bool = False) -> None:
    """Merge patch into state and atomically rewrite state.json.

    replace=True bypasses merge (use for full rewrites).

    Note: read-modify-write callers should prefer update_state() to avoid
    the read-then-write race window. This function remains for append-only
    writes (e.g. last_*).
    """
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with state_lock():
        cur = {} if replace else read_state()
        merged = patch if replace else _deep_merge(cur, patch)
        merged.setdefault("schema_version", 1)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)


@contextmanager
def task_lockfile(lock_path: Path, logger=None):
    """Acquire a non-blocking process-level lockfile. Yields True if acquired,
    False otherwise (caller should exit cleanly without doing the work).

    Used to prevent multiple instances of the same task running concurrently
    (e.g. two cancel_refill processes due to scheduler glitch + manual run).
    OS releases the lock automatically on process exit.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT)
    acquired = False
    try:
        try:
            _try_lock_nb_fd(fd)
            acquired = True
        except OSError:
            if logger:
                logger.info(f"[lock] {lock_path.name}: another instance holds it; skip")
        yield acquired
    finally:
        if acquired:
            try:
                _unlock_fd(fd)
            except OSError:
                pass
        os.close(fd)


def _try_lock_nb_fd(fd: int) -> None:
    """Try non-blocking exclusive lock. Raises OSError if already held."""
    try:
        msvcrt  # type: ignore[name-defined]
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except NameError:
        # POSIX
        import fcntl as _fcntl  # type: ignore[import-not-found]
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)


@contextmanager
def update_state():
    """Atomic read-modify-write under the state lock.

    Yields the current state dict; caller mutates it in place. On context
    exit (no exception), the mutated dict is written back atomically.

    Use this whenever a task needs read-then-write semantics on state
    (e.g. holdings list updates, where deep_merge replacement of lists
    would lose other entries).

    Example:
        with update_state() as s:
            holdings = s.setdefault("holdings", {"A": [], "B": []})
            holdings["A"].append(new_entry)
    """
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with state_lock():
        cur = read_state()
        yield cur
        cur.setdefault("schema_version", 1)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
