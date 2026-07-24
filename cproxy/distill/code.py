"""Codebase distiller for large / legacy repositories.

Builds a compact map of a codebase: language mix, file tree, extracted symbols
(functions/classes/imports), then ranks files by relevance to a query and
summarizes the top ones with the SLM. Every summarized region is indexed with a
line range so the agent can ``cproxy fetch`` the real source on demand.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..config import Config
from ..logging_setup import get_logger
from ..slm import SLM
from ..utils import estimate_tokens, eprint, human_size
from .index import Chunk, Index, next_chunk_id

log = get_logger("distill.code")

EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "venv", ".venv", "env",
    "__pycache__", "dist", "build", "target", ".idea", ".vscode",
    ".cproxy_out", ".mypy_cache", ".pytest_cache", "vendor", ".next",
}
EXCLUDE_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf", ".zip",
    ".gz", ".tar", ".jar", ".class", ".o", ".so", ".dylib", ".dll",
    ".exe", ".bin", ".lock", ".woff", ".woff2", ".ttf", ".mp4", ".mp3",
    ".pyc", ".min.js", ".map",
}

LANG_BY_EXT = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".java": "java",
    ".go": "go", ".rb": "ruby", ".rs": "rust", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp", ".cs": "csharp",
    ".php": "php", ".kt": "kotlin", ".scala": "scala", ".swift": "swift",
    ".sh": "shell", ".sql": "sql", ".yaml": "yaml", ".yml": "yaml",
}

SYMBOL_PATTERNS: List[re.Pattern] = [
    re.compile(r"^\s*(?:async\s+)?def\s+(\w+)"),                 # python
    re.compile(r"^\s*class\s+(\w+)"),                             # python/others
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)"),  # js/ts
    re.compile(r"^\s*(?:public|private|protected)\s+(?:static\s+|final\s+|"
               r"synchronized\s+|abstract\s+)*[\w<>\[\],. ]+\s+(\w+)\s*\("),  # java/c#
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)"),            # go
    re.compile(r"^\s*(?:pub\s+)?fn\s+(\w+)"),                    # rust
    re.compile(r"^\s*(?:export\s+)?(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?\("),  # js arrow
]
IMPORT_PATTERNS: List[re.Pattern] = [
    re.compile(r"^\s*import\s+(.+)$"),
    re.compile(r"^\s*from\s+(\S+)\s+import"),
    re.compile(r"^\s*#include\s+[<\"](.+)[>\"]"),
    re.compile(r"^\s*(?:const|let|var)\s+.*=\s*require\(['\"](.+)['\"]\)"),
    re.compile(r"^\s*use\s+(.+);"),
]


def _iter_code_files(root: Path) -> List[Path]:
    if root.is_file():
        return [root]
    out: List[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in EXCLUDE_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in EXCLUDE_EXTS:
            continue
        if path.name.endswith(".min.js"):
            continue
        out.append(path)
    return sorted(out)


class _FileInfo:
    __slots__ = ("path", "lang", "lines", "size", "symbols", "imports", "score")

    def __init__(self, path: Path, lang: str, lines: int, size: int):
        self.path = path
        self.lang = lang
        self.lines = lines
        self.size = size
        self.symbols: List[Tuple[int, str]] = []  # (lineno, name)
        self.imports: List[str] = []
        self.score = 0.0


def _scan_file(path: Path, max_bytes: int) -> Optional[_FileInfo]:
    lang = LANG_BY_EXT.get(path.suffix.lower(), "")
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > max_bytes:
        # Still index metadata but don't deep-scan huge generated files.
        return _FileInfo(path, lang or "text", 0, size)
    info = _FileInfo(path, lang or "text", 0, size)
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, start=1):
                info.lines = lineno
                for pat in SYMBOL_PATTERNS:
                    m = pat.match(line)
                    if m:
                        info.symbols.append((lineno, m.group(1)))
                        break
                for pat in IMPORT_PATTERNS:
                    m = pat.match(line)
                    if m:
                        info.imports.append(m.group(1).strip()[:80])
                        break
    except (OSError, UnicodeError):
        return info
    return info


def _score_files(files: List[_FileInfo], query: Optional[str]) -> None:
    if query:
        terms = [t.lower() for t in re.findall(r"\w+", query) if len(t) > 2]
        for info in files:
            score = 0.0
            path_l = str(info.path).lower()
            for term in terms:
                if term in path_l:
                    score += 5
                for _, name in info.symbols:
                    if term in name.lower():
                        score += 3
            # Content pass only for reasonably sized files.
            if info.size < 200_000:
                try:
                    text = info.path.read_text("utf-8", "replace").lower()
                    for term in terms:
                        score += text.count(term)
                except OSError:
                    pass
            info.score = score
    else:
        # No query: rank by structural richness (symbols + imports).
        for info in files:
            info.score = len(info.symbols) * 2 + len(info.imports)


def distill_code(
    path: Path,
    config: Config,
    slm: SLM,
    query: Optional[str] = None,
) -> Tuple[str, Index]:
    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"No such path: {root}")

    log.info("distill code start: root=%s query=%r slm=%s",
             root, query, "up" if slm.available() else "down")
    index = Index(kind="code", root=str(root))
    max_scan_bytes = 1_500_000
    files: List[_FileInfo] = []
    for fp in _iter_code_files(root):
        info = _scan_file(fp, max_scan_bytes)
        if info is not None:
            files.append(info)

    log.info("scanned %d files; ranking by relevance", len(files))
    _score_files(files, query)
    files_sorted = sorted(files, key=lambda f: f.score, reverse=True)

    # Index chunks for the top files (by symbol windows or whole-file).
    counter = [0]
    top_for_summary = [f for f in files_sorted if f.score > 0][:15] or files_sorted[:8]
    chunk_char_budget = config.tokens_to_chars(config.map_chunk_tokens)
    for info in top_for_summary:
        source_id = index.add_source(info.path, info.size, info.lines)
        _index_file_chunks(index, info, source_id, counter, chunk_char_budget)

    log.info("indexed %d chunks from top %d files", len(index.chunks), len(top_for_summary))
    stats = _repo_stats(files)
    digest = _build_code_digest(index, files_sorted, stats, config, slm, query)
    return digest, index


def _index_file_chunks(index: Index, info: _FileInfo, source_id: int,
                       counter: List[int], chunk_char_budget: int) -> None:
    # One chunk per file if small; otherwise split on ~char budget windows.
    if info.lines == 0:
        return
    approx_chars = max(info.size, 1)
    if approx_chars <= chunk_char_budget or not info.symbols:
        chunk = Chunk(
            id=next_chunk_id(counter[0]), source_id=source_id, path=str(info.path),
            start_line=1, end_line=info.lines, byte_start=-1, byte_end=-1,
            tags=[info.lang], score=info.score,
            symbol=", ".join(n for _, n in info.symbols[:8]),
        )
        counter[0] += 1
        index.add_chunk(chunk)
        return
    # Split by symbol boundaries into windows.
    boundaries = [ln for ln, _ in info.symbols] + [info.lines + 1]
    start = 1
    names: List[str] = []
    for i, ln in enumerate(boundaries):
        names_here = [n for l, n in info.symbols if start <= l < ln]
        span_lines = ln - start
        if span_lines * 60 >= chunk_char_budget or i == len(boundaries) - 1:
            chunk = Chunk(
                id=next_chunk_id(counter[0]), source_id=source_id, path=str(info.path),
                start_line=start, end_line=min(ln - 1, info.lines),
                byte_start=-1, byte_end=-1, tags=[info.lang], score=info.score,
                symbol=", ".join(names_here[:8]),
            )
            counter[0] += 1
            index.add_chunk(chunk)
            start = ln


def _repo_stats(files: List[_FileInfo]) -> Dict:
    langs: Counter = Counter()
    total_lines = 0
    total_size = 0
    total_symbols = 0
    for info in files:
        langs[info.lang] += 1
        total_lines += info.lines
        total_size += info.size
        total_symbols += len(info.symbols)
    return {
        "file_count": len(files),
        "langs": langs,
        "total_lines": total_lines,
        "total_size": total_size,
        "total_symbols": total_symbols,
    }


def _build_code_digest(
    index: Index,
    files_sorted: List[_FileInfo],
    stats: Dict,
    config: Config,
    slm: SLM,
    query: Optional[str],
) -> str:
    langs: Counter = stats["langs"]
    lines: List[str] = []
    lines.append("# Codebase digest")
    lines.append("")
    lang_str = ", ".join(f"{k}={v}" for k, v in langs.most_common(8))
    lines.append(
        f"- Files: {stats['file_count']} | Lines: {stats['total_lines']:,} | "
        f"Size: {human_size(stats['total_size'])} | Symbols: {stats['total_symbols']}"
    )
    lines.append(f"- Languages: {lang_str}")
    if query:
        lines.append(f"- Focus query: {query}")
    lines.append(f"- Chunks indexed: {len(index.chunks)} (see index.json for raw refs)")
    lines.append("")

    lines.append("## Most relevant files")
    lines.append("")
    for info in [f for f in files_sorted if f.score > 0][:15] or files_sorted[:10]:
        rel = _rel(str(info.path), index.root)
        syms = ", ".join(n for _, n in info.symbols[:8])
        extra = f" — symbols: {syms}" if syms else ""
        lines.append(f"- `{rel}` ({info.lang}, {info.lines} lines, score={info.score:.0f}){extra}")
    lines.append("")

    summarized = _summarize_code_chunks(index, config, slm, query)
    if summarized:
        lines.append("## Model overview of key regions")
        lines.append("")
        lines.append(summarized)
        lines.append("")

    lines.append("## Indexed chunks (drill down with `cproxy fetch <id>`)")
    lines.append("")
    for chunk in index.chunks[:40]:
        rel = _rel(chunk.path, index.root)
        sym = f" [{chunk.symbol}]" if chunk.symbol else ""
        lines.append(f"- `{chunk.id}` {rel}:{chunk.start_line}-{chunk.end_line}{sym}")
    lines.append("")
    lines.append("---")
    lines.append(
        "_Digest generated by cproxy. Need the real code? Run "
        "`cproxy fetch <chunk-id>` or `cproxy grep <pattern> --index <index.json>`._"
    )
    return "\n".join(lines)


def _summarize_code_chunks(index: Index, config: Config, slm: SLM,
                           query: Optional[str]) -> str:
    if not slm.available():
        return ""
    from .fetch import read_chunk_raw

    focus = f"Focus on: {query}\n" if query else ""
    summaries: List[str] = []
    log.info("summarizing top %d code chunks", min(8, len(index.chunks)))
    for chunk in index.chunks[:8]:
        raw = read_chunk_raw(index, chunk, config)
        if not raw.strip():
            continue
        log.info("summarizing chunk %s (%s)", chunk.id, _rel(chunk.path, index.root))
        prompt = (
            f"{focus}Summarize what this code region does in 1-3 terse bullets: "
            f"responsibility, key functions, and notable side effects/dependencies. "
            f"No preamble.\n\n[{chunk.id}] {_rel(chunk.path, index.root)}:"
            f"{chunk.start_line}-{chunk.end_line}\n```\n"
            f"{raw[:config.tokens_to_chars(config.map_chunk_tokens)]}\n```"
        )
        result = slm.generate(prompt)
        if result.text:
            summaries.append(f"[{chunk.id}] {result.text}")
    return "\n\n".join(summaries)


def _rel(path: str, root: str) -> str:
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return Path(path).name
