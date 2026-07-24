"""Central logging configuration for cproxy.

All commands append structured, timestamped events to a single log file
(default ``.cproxy_out/cproxy.log`` in the project dir) so you can watch the
framework work in real time with ``tail -f`` or ``cproxy logs -f``. Pass
``-v/--verbose`` to also mirror the log to stderr.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Optional

from .config import Config

_CONFIGURED = False
LOGGER_NAME = "cproxy"


def setup_logging(config: Config, verbose: bool = False,
                  log_file: Optional[str] = None) -> logging.Logger:
    """Configure and return the shared ``cproxy`` logger (idempotent)."""
    global _CONFIGURED
    logger = logging.getLogger(LOGGER_NAME)
    if _CONFIGURED:
        return logger

    logger.setLevel(logging.DEBUG)  # handlers do the filtering
    logger.propagate = False
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    target = Path(log_file or config.get("log_file", ".cproxy_out/cproxy.log")).expanduser()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(target, encoding="utf-8")
        file_level = getattr(logging, str(config.get("log_level", "INFO")).upper(), logging.INFO)
        file_handler.setLevel(file_level)
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)
    except OSError as exc:  # pragma: no cover - unusual FS errors
        print(f"[cproxy] could not open log file {target}: {exc}", file=sys.stderr)

    if verbose:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setLevel(logging.DEBUG)
        stream_handler.setFormatter(fmt)
        logger.addHandler(stream_handler)

    _CONFIGURED = True
    logger.debug("logging initialised -> %s (verbose=%s)", target, verbose)
    return logger


def get_logger(suffix: str = "") -> logging.Logger:
    """Return a child logger; safe to call before setup (no-op handlers)."""
    name = LOGGER_NAME if not suffix else f"{LOGGER_NAME}.{suffix}"
    return logging.getLogger(name)


def resolve_log_file(config: Config, override: Optional[str] = None) -> Path:
    return Path(override or config.get("log_file", ".cproxy_out/cproxy.log")).expanduser()
