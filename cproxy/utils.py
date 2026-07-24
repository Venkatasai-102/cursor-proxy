"""Small shared helpers for cproxy."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Iterable, Iterator, List


def estimate_tokens(text: str, chars_per_token: int = 4) -> int:
    """Cheap token estimate (no tokenizer dependency)."""
    if not text:
        return 0
    return max(1, len(text) // max(1, chars_per_token))


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{int(size)}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def short_hash(text: str, length: int = 8) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:length]


def eprint(*args, **kwargs) -> None:
    """Print to stderr so stdout stays clean for piping."""
    kwargs.setdefault("file", sys.stderr)
    print(*args, **kwargs)


def iter_files(root: Path, exclude_dirs: Iterable[str], exclude_exts: Iterable[str]) -> Iterator[Path]:
    """Yield files under ``root`` skipping excluded dirs / extensions."""
    exclude_dirs = set(exclude_dirs)
    exclude_exts = {e.lower() for e in exclude_exts}
    if root.is_file():
        yield root
        return
    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        if any(part in exclude_dirs for part in path.parts):
            continue
        if path.suffix.lower() in exclude_exts:
            continue
        yield path


def clamp_lines(text: str, max_lines: int) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    head = lines[: max_lines]
    return "\n".join(head) + f"\n... [truncated {len(lines) - max_lines} more lines]"


def read_stdin() -> str:
    if sys.stdin.isatty():
        return ""
    return sys.stdin.read()


def dedupe_preserve_order(items: Iterable[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
