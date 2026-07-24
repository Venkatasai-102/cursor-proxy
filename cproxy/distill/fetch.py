"""Drill-down layer: return exact raw slices from indexed sources.

This is what preserves the agent's freedom to read raw logs/code itself.
Given an ``index.json`` produced by a distiller, callers can:

- ``fetch`` the raw bytes/lines behind a specific chunk id, or
- ``grep`` across the indexed raw sources and get matches annotated with the
  chunk id they belong to (so results can be expanded further).

Byte ranges are used for fast random access on plain files; gzipped or
byte-unknown sources fall back to a line scan.
"""

from __future__ import annotations

import gzip
import lzma
import re
from pathlib import Path
from typing import List, Optional, Tuple

from ..config import Config
from ..logging_setup import get_logger
from ..utils import clamp_lines
from .index import Chunk, Index

log = get_logger("fetch")


def _compressed_opener(path: Path):
    ext = path.suffix.lower()
    if ext == ".gz":
        return lambda: gzip.open(path, "rt", encoding="utf-8", errors="replace")
    if ext == ".xz":
        return lambda: lzma.open(path, "rt", encoding="utf-8", errors="replace")
    return lambda: path.open("r", encoding="utf-8", errors="replace")


def _read_lines_range(path: Path, start_line: int, end_line: int) -> str:
    opener = _compressed_opener(path)
    out: List[str] = []
    with opener() as fh:
        for lineno, line in enumerate(fh, start=1):
            if lineno < start_line:
                continue
            if lineno > end_line:
                break
            out.append(line.rstrip("\n"))
    return "\n".join(out)


def _read_byte_range(path: Path, byte_start: int, byte_end: int) -> str:
    with path.open("rb") as fh:
        fh.seek(max(0, byte_start))
        data = fh.read(max(0, byte_end - byte_start))
    return data.decode("utf-8", "replace").rstrip("\n")


def read_chunk_raw(index: Index, chunk: Chunk, config: Config) -> str:
    path = Path(chunk.path)
    if not path.exists():
        return f"[cproxy] source no longer exists: {chunk.path}"
    if chunk.byte_start >= 0 and chunk.byte_end > chunk.byte_start and path.suffix.lower() not in (".gz", ".xz"):
        text = _read_byte_range(path, chunk.byte_start, chunk.byte_end)
    else:
        text = _read_lines_range(path, chunk.start_line, chunk.end_line)
    return clamp_lines(text, config.max_raw_slice_lines)


def fetch_chunk(index_path: Path, chunk_id: str, config: Config,
                expand: int = 0) -> str:
    """Return the raw slice for ``chunk_id``.

    ``expand`` optionally widens the range by N lines on each side to give
    the agent surrounding context.
    """
    index = Index.load(Path(index_path))
    chunk = index.get_chunk(chunk_id)
    if chunk is None:
        log.warning("fetch miss: chunk %s not in %s", chunk_id, index_path)
        raise KeyError(f"chunk id '{chunk_id}' not found in {index_path}")
    log.info("fetch %s (%s:%d-%d) expand=%d",
             chunk.id, chunk.path, chunk.start_line, chunk.end_line, expand)
    if expand > 0:
        chunk = Chunk(**{**chunk.__dict__})
        chunk.start_line = max(1, chunk.start_line - expand)
        chunk.end_line = chunk.end_line + expand
        chunk.byte_start = -1  # force line-based read for the widened window
        chunk.byte_end = -1
    header = (f"# {chunk.id}  {chunk.path}:{chunk.start_line}-{chunk.end_line}"
              f"  tags=[{','.join(chunk.tags)}]")
    return f"{header}\n{read_chunk_raw(index, chunk, config)}"


def grep_index(
    index_path: Path,
    pattern: str,
    config: Config,
    ignore_case: bool = True,
    max_matches: int = 200,
    context: int = 0,
) -> str:
    """Grep across the raw sources referenced by an index.

    Each match is annotated with the chunk id whose range contains it, so the
    caller can drill further with ``fetch``.
    """
    index = Index.load(Path(index_path))
    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        log.warning("grep invalid regex %r: %s", pattern, exc)
        return f"[cproxy] invalid regex: {exc}"
    log.info("grep /%s/ across %d sources (context=%d)",
             pattern, len(index.sources), context)

    # Build a per-source line -> chunk id map lazily by scanning chunk ranges.
    def chunk_for(source_path: str, lineno: int) -> Optional[str]:
        for c in index.chunks:
            if c.path == source_path and c.start_line <= lineno <= c.end_line:
                return c.id
        return None

    results: List[str] = []
    match_count = 0
    for source in index.sources:
        path = Path(source.path)
        if not path.exists():
            continue
        opener = _compressed_opener(path)
        buffer: List[Tuple[int, str]] = []
        with opener() as fh:
            for lineno, line in enumerate(fh, start=1):
                line = line.rstrip("\n")
                if context > 0:
                    buffer.append((lineno, line))
                    if len(buffer) > context * 2 + 1:
                        buffer.pop(0)
                if regex.search(line):
                    cid = chunk_for(source.path, lineno) or "-"
                    rel = _rel(source.path, index.root)
                    if context > 0:
                        for bl, bt in buffer:
                            marker = ">>" if bl == lineno else "  "
                            results.append(f"{marker} {rel}:{bl} [{cid}] {bt}")
                        results.append("")
                    else:
                        results.append(f"{rel}:{lineno} [{cid}] {line}")
                    match_count += 1
                    if match_count >= max_matches:
                        results.append(f"... [stopped at {max_matches} matches]")
                        return "\n".join(results)
    log.info("grep /%s/ -> %d matches", pattern, match_count)
    if not results:
        return f"[cproxy] no matches for /{pattern}/"
    return "\n".join(results)


def _rel(path: str, root: str) -> str:
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return Path(path).name
