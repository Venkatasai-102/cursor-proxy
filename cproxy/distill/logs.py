"""Streaming log-bundle distiller.

Designed for GB-scale inputs: files are streamed line-by-line (never fully
loaded into memory), split into byte-addressable chunks, scanned for anomalies
(errors, stack traces, timeouts, HTTP 5xx, ...), deduplicated, and then the
highest-signal chunks are summarized with the SLM in a map-reduce pass.

Outputs a compact ``digest.md`` plus an ``index.json`` whose chunks point back
to exact raw byte/line ranges for on-demand drill-down.
"""

from __future__ import annotations

import gzip
import lzma
import re
from collections import Counter
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from ..config import Config
from ..logging_setup import get_logger
from ..slm import SLM
from ..utils import estimate_tokens, eprint, human_size
from .index import Chunk, Index, next_chunk_id

log = get_logger("distill.logs")

LOG_EXTS = {".log", ".txt", ".out", ".err", ".json", ".ndjson", ".gz", ".xz", ".csv"}

# Filenames that are logs even without a recognised extension (common on Linux).
KNOWN_LOG_NAMES = {"syslog", "messages", "dmesg", "kern", "auth", "daemon",
                   "cron", "maillog", "secure", "boot"}

# Pattern for rotation suffixes: .log.1, .log.2.gz, .log.3.xz, etc.
_ROTATION_SUFFIX_RE = re.compile(r"\.(\d+)(?:\.(?:gz|xz))?$", re.I)

# Severity-tagged anomaly patterns. Order matters (first match wins for level).
ANOMALY_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("fatal", re.compile(r"\b(FATAL|CRITICAL|SEVERE|PANIC|EMERG)\b", re.I)),
    ("error", re.compile(r"\b(ERROR|ERR|EXCEPTION|TRACEBACK|SEGFAULT)\b", re.I)),
    ("stack", re.compile(r"^\s*(at\s+[\w.$<>]+\(|File \"|Caused by:|\s+\.\.\.\s*\d+ more)")),
    ("failure", re.compile(r"\b(failed|failure|timed?\s*out|timeout|refused|denied|"
                            r"unable to|cannot|could not|unreachable|panic)\b", re.I)),
    ("http5xx", re.compile(r"\b(5\d{2})\b\s+(?:error|status)?|status[=: ]+5\d{2}", re.I)),
    ("warn", re.compile(r"\b(WARN|WARNING|DEPRECATED)\b", re.I)),
]

TIMESTAMP_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})"  # 2024-01-02 03:04:05
    r"|(\d{2}:\d{2}:\d{2})"                        # 03:04:05
)


def _open_text(path: Path):
    ext = path.suffix.lower()
    if ext == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace"), True
    if ext == ".xz":
        return lzma.open(path, "rt", encoding="utf-8", errors="replace"), True
    return path.open("r", encoding="utf-8", errors="replace"), False


def _classify(line: str) -> Optional[str]:
    for level, pattern in ANOMALY_PATTERNS:
        if pattern.search(line):
            return level
    return None


def _is_log_file(path: Path) -> bool:
    """Decide whether a file looks like a log file.

    Handles plain extensions (.log, .txt, .gz, ...), rotated logs
    (app.log.1, app.log.2.gz), and well-known extensionless names
    (syslog, messages, dmesg, ...).
    """
    name = path.name.lower()
    # Direct extension match.
    if path.suffix.lower() in LOG_EXTS:
        return True
    # Rotated logs: strip the trailing .N or .N.gz and re-check the inner ext.
    inner = _ROTATION_SUFFIX_RE.sub("", name)
    if inner != name:
        inner_suffix = Path(inner).suffix.lower()
        if inner_suffix in LOG_EXTS:
            return True
    # Well-known extensionless log filenames.
    stem = path.stem.lower()
    if stem in KNOWN_LOG_NAMES or any(stem.startswith(n) for n in KNOWN_LOG_NAMES):
        return True
    return False


def _iter_log_files(root: Path) -> Iterator[Path]:
    if root.is_file():
        yield root
        return
    for path in sorted(root.rglob("*")):
        if path.is_file() and _is_log_file(path):
            yield path


class _ChunkAccumulator:
    """Accumulates streamed lines into byte-addressable chunks."""

    def __init__(self, index: Index, source_id: int, path: Path, is_gz: bool,
                 chunk_char_budget: int, context_lines: int):
        self.index = index
        self.source_id = source_id
        self.path = path
        self.is_gz = is_gz
        self.budget = chunk_char_budget
        self.context_lines = context_lines
        self.counter_ref = None  # set by caller

        self.cur_chars = 0
        self.cur_start_line = 1
        self.cur_byte_start = 0
        self.cur_lines: List[str] = []
        self.cur_levels: Counter = Counter()
        self.cur_anomaly_lines: List[Tuple[int, str, str]] = []  # (lineno, level, text)

    def _flush(self, end_line: int, byte_end: int, chunk_ids: List[str], counter: List[int]) -> None:
        if not self.cur_lines:
            return
        cid = next_chunk_id(counter[0])
        counter[0] += 1
        score = float(
            self.cur_levels.get("fatal", 0) * 5
            + self.cur_levels.get("error", 0) * 3
            + self.cur_levels.get("stack", 0) * 2
            + self.cur_levels.get("failure", 0) * 2
            + self.cur_levels.get("http5xx", 0) * 2
            + self.cur_levels.get("warn", 0) * 1
        )
        tags = [lvl for lvl, _ in ANOMALY_PATTERNS if self.cur_levels.get(lvl)]
        chunk = Chunk(
            id=cid,
            source_id=self.source_id,
            path=str(self.path),
            start_line=self.cur_start_line,
            end_line=end_line,
            byte_start=-1 if self.is_gz else self.cur_byte_start,
            byte_end=-1 if self.is_gz else byte_end,
            tags=tags,
            score=score,
        )
        # Stash anomaly sample on the chunk summary field for heuristic digest.
        chunk.summary = self._anomaly_sample()
        self.index.add_chunk(chunk)
        chunk_ids.append(cid)
        # reset
        self.cur_chars = 0
        self.cur_start_line = end_line + 1
        self.cur_byte_start = byte_end
        self.cur_lines = []
        self.cur_levels = Counter()
        self.cur_anomaly_lines = []

    def _anomaly_sample(self, max_samples: int = 6) -> str:
        if not self.cur_anomaly_lines:
            return ""
        picked = self.cur_anomaly_lines[:max_samples]
        return "\n".join(f"L{ln} [{lvl}] {txt.strip()[:200]}" for ln, lvl, txt in picked)


def distill_logs(
    path: Path,
    config: Config,
    slm: SLM,
    query: Optional[str] = None,
) -> Tuple[str, Index]:
    """Distill a log file or directory bundle into (digest_text, index)."""

    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"No such path: {root}")

    log.info("distill logs start: root=%s query=%r slm=%s",
             root, query, "up" if slm.available() else "down")
    index = Index(kind="logs", root=str(root))
    chunk_char_budget = config.tokens_to_chars(config.map_chunk_tokens)
    counter = [0]

    total_lines = 0
    total_bytes = 0
    global_level_counts: Counter = Counter()
    repeated_messages: Counter = Counter()
    time_bucket_errors: Counter = Counter()
    files_scanned = 0

    for file_path in _iter_log_files(root):
        try:
            size = file_path.stat().st_size
        except OSError:
            continue
        files_scanned += 1
        fh, is_gz = _open_text(file_path)
        line_count = 0
        with fh:
            # Pre-count is skipped for scalability; lines counted while streaming.
            acc = _ChunkAccumulator(
                index, -1, file_path, is_gz, chunk_char_budget, config.log_context_lines
            )
            source_id = index.add_source(file_path, size, 0)
            acc.source_id = source_id

            byte_pos = 0
            prev_line = None
            repeat_run = 0
            for lineno, raw in enumerate(fh, start=1):
                line_bytes = len(raw.encode("utf-8", "replace"))
                line_count = lineno

                # Dedup: collapse consecutive identical lines.
                stripped = raw.rstrip("\n")
                if config.log_dedup and stripped == prev_line:
                    repeat_run += 1
                    byte_pos += line_bytes
                    acc.cur_chars += 0  # collapsed
                    continue
                if repeat_run > 0:
                    acc.cur_lines.append(f"    [x{repeat_run + 1} repeated]")
                    repeat_run = 0
                prev_line = stripped

                level = _classify(raw)
                if level:
                    global_level_counts[level] += 1
                    acc.cur_levels[level] += 1
                    acc.cur_anomaly_lines.append((lineno, level, raw))
                    if level in ("error", "fatal", "failure", "http5xx"):
                        norm = _normalize_message(raw)
                        repeated_messages[norm] += 1
                        ts = _extract_timestamp(raw)
                        if ts:
                            time_bucket_errors[ts[:16]] += 1

                acc.cur_lines.append(stripped)
                acc.cur_chars += len(stripped) + 1

                if acc.cur_chars >= chunk_char_budget:
                    acc._flush(lineno, byte_pos + line_bytes, [], counter)
                byte_pos += line_bytes

            if repeat_run > 0:
                acc.cur_lines.append(f"    [x{repeat_run + 1} repeated]")
            acc._flush(line_count, byte_pos, [], counter)
            index.sources[source_id].lines = line_count

        total_lines += line_count
        total_bytes += size
        log.info("scanned %s (%s, %d lines)", file_path.name, human_size(size), line_count)

    log.info("indexing complete: %d files, %d lines, %s, %d chunks",
             files_scanned, total_lines, human_size(total_bytes), len(index.chunks))

    stats = {
        "files_scanned": files_scanned,
        "total_lines": total_lines,
        "total_bytes": total_bytes,
        "level_counts": global_level_counts,
        "repeated_messages": repeated_messages,
        "time_bucket_errors": time_bucket_errors,
    }

    digest = _build_digest(index, stats, config, slm, query)
    return digest, index


def _normalize_message(line: str) -> str:
    """Strip timestamps/ids/numbers so similar errors group together."""
    s = TIMESTAMP_RE.sub("<ts>", line)
    s = re.sub(r"0x[0-9a-fA-F]+", "<hex>", s)
    s = re.sub(r"\b\d+\b", "<n>", s)
    s = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<uuid>", s)
    return s.strip()[:200]


def _extract_timestamp(line: str) -> Optional[str]:
    m = TIMESTAMP_RE.search(line)
    if not m:
        return None
    return m.group(1) or m.group(2)


def _select_top_chunks(index: Index, limit: int) -> List[Chunk]:
    scored = [c for c in index.chunks if c.score > 0]
    scored.sort(key=lambda c: c.score, reverse=True)
    return scored[:limit]


def _build_digest(
    index: Index,
    stats: Dict,
    config: Config,
    slm: SLM,
    query: Optional[str],
) -> str:
    level_counts: Counter = stats["level_counts"]
    repeated: Counter = stats["repeated_messages"]
    time_buckets: Counter = stats["time_bucket_errors"]

    lines: List[str] = []
    lines.append("# Log bundle digest")
    lines.append("")
    lines.append(
        f"- Files scanned: {stats['files_scanned']} | "
        f"Lines: {stats['total_lines']:,} | Size: {human_size(stats['total_bytes'])}"
    )
    if query:
        lines.append(f"- Focus query: {query}")
    if level_counts:
        counts = ", ".join(f"{k}={v}" for k, v in level_counts.most_common())
        lines.append(f"- Anomaly counts: {counts}")
    lines.append(f"- Chunks indexed: {len(index.chunks)} (see index.json for raw refs)")
    lines.append("")

    if repeated:
        lines.append("## Top recurring error signatures")
        lines.append("")
        for msg, count in repeated.most_common(12):
            lines.append(f"- ({count}x) {msg}")
        lines.append("")

    if time_buckets:
        lines.append("## Error bursts over time (per minute)")
        lines.append("")
        for bucket, count in sorted(time_buckets.items(), key=lambda x: x[1], reverse=True)[:8]:
            lines.append(f"- {bucket}: {count} errors")
        lines.append("")

    top_chunks = _select_top_chunks(index, limit=12)

    # Map-reduce SLM summarization of the highest-signal chunks.
    summarized = _summarize_chunks(top_chunks, index, config, slm, query)
    if summarized:
        lines.append("## What the model found in the highest-signal regions")
        lines.append("")
        lines.append(summarized)
        lines.append("")

    lines.append("## Highest-signal chunks (drill down with `cproxy fetch <id>`)")
    lines.append("")
    for chunk in top_chunks:
        rel = _rel(chunk.path, index.root)
        tag_str = ",".join(chunk.tags) if chunk.tags else "-"
        lines.append(
            f"- `{chunk.id}` score={chunk.score:.0f} [{tag_str}] "
            f"{rel}:{chunk.start_line}-{chunk.end_line}"
        )
        if chunk.summary:
            for sample in chunk.summary.splitlines()[:3]:
                lines.append(f"    - {sample}")
    lines.append("")
    lines.append("---")
    lines.append(
        "_Digest generated by cproxy. If a chunk summary is insufficient, run "
        "`cproxy fetch <chunk-id>` or `cproxy grep <pattern> --index <index.json>` "
        "to read the exact raw lines._"
    )
    return "\n".join(lines)


def _summarize_chunks(
    chunks: List[Chunk],
    index: Index,
    config: Config,
    slm: SLM,
    query: Optional[str],
) -> str:
    if not chunks:
        return ""
    if not slm.available():
        log.info("SLM unavailable; using heuristic extractive summary")
        eprint("[cproxy] SLM unavailable; using heuristic extractive summary.")
        # Heuristic: just surface the anomaly samples already captured.
        parts = []
        for chunk in chunks[:6]:
            if chunk.summary:
                parts.append(f"[{chunk.id} @ {_rel(chunk.path, index.root)}]\n{chunk.summary}")
        return "\n\n".join(parts)

    from .fetch import read_chunk_raw  # local import to avoid cycle

    map_summaries: List[str] = []
    focus = f"Focus on: {query}\n" if query else ""
    log.info("map-reduce over %d high-signal chunks", len(chunks))
    for chunk in chunks:
        raw = read_chunk_raw(index, chunk, config)
        if not raw.strip():
            continue
        log.info("summarizing chunk %s (%s:%d-%d)",
                 chunk.id, _rel(chunk.path, index.root), chunk.start_line, chunk.end_line)
        prompt = (
            f"{focus}You are analyzing a slice of application logs. "
            f"In 2-4 terse bullet points, state the concrete problem(s), root-cause "
            f"signals, and affected component. No preamble.\n\n"
            f"Chunk id {chunk.id} ({_rel(chunk.path, index.root)}:"
            f"{chunk.start_line}-{chunk.end_line}):\n```\n{raw[:config.tokens_to_chars(config.map_chunk_tokens)]}\n```"
        )
        result = slm.generate(prompt)
        if result.text:
            map_summaries.append(f"[{chunk.id}] {result.text}")

    if not map_summaries:
        return ""

    reduce_input = "\n\n".join(map_summaries)
    reduce_prompt = (
        f"{focus}Below are per-chunk findings from a large log bundle. "
        f"Synthesize a single prioritized incident summary in under "
        f"{config.digest_token_budget // 4} words: likely root cause(s), the order "
        f"of failures, and which chunk ids to inspect first. Keep chunk id references.\n\n"
        f"{reduce_input[:config.tokens_to_chars(config.digest_token_budget)]}"
    )
    log.info("reducing %d chunk summaries into final incident summary", len(map_summaries))
    reduced = slm.generate(reduce_prompt)
    return reduced.text or reduce_input


def _rel(path: str, root: str) -> str:
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return str(Path(path).name)
