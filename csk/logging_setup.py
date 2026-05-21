"""Per-day rotating file logger plus stderr console handler."""

import logging
import sys
from datetime import date
from pathlib import Path

_CONFIGURED: dict[str, logging.Logger] = {}


def get_logger(name: str, logs_dir: Path | str = "logs",
               level: int = logging.INFO) -> logging.Logger:
    """Return a logger writing to logs/YYYY-MM-DD.log + stderr.

    Same `name` returns the same logger instance (idempotent).
    File handler appends; one log file per calendar day; rotation is
    implicit (next-day's call opens a different file).
    """
    if name in _CONFIGURED:
        return _CONFIGURED[name]

    logs_path = Path(logs_dir)
    logs_path.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    log_file = logs_path / f"{today}.log"

    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    # `%(msecs)03d` appends .NNN to asctime → "2026-05-02 00:00:00.123".
    # Useful for BOOK debugging (7 workers fire within ms of each other).
    # Note: `default_msec_format` is ignored when datefmt is explicit, so we
    # embed msecs in the format string instead.
    fmt = logging.Formatter(
        "%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    ch = logging.StreamHandler(sys.stderr)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    _CONFIGURED[name] = logger
    return logger
