"""Reference index (manifest) shared by distillers and the drill-down layer.

The index is the mechanism that lets Cursor's agent keep its "freedom to go
through the raw logs itself": every chunk in a digest carries an exact pointer
back to the raw source (path + line range + byte range), so the agent can
``cproxy fetch`` or ``cproxy grep`` to pull only the raw bytes it needs.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class Source:
    id: int
    path: str
    size: int
    lines: int


@dataclass
class Chunk:
    id: str
    source_id: int
    path: str
    start_line: int
    end_line: int
    byte_start: int
    byte_end: int
    summary: str = ""
    tags: List[str] = field(default_factory=list)
    score: float = 0.0
    symbol: str = ""


@dataclass
class Index:
    kind: str  # "logs" or "code"
    root: str
    version: int = 1
    created: float = field(default_factory=time.time)
    sources: List[Source] = field(default_factory=list)
    chunks: List[Chunk] = field(default_factory=list)

    # ------------------------------------------------------------- mutation
    def add_source(self, path: Path, size: int, lines: int) -> int:
        source_id = len(self.sources)
        self.sources.append(
            Source(id=source_id, path=str(path), size=size, lines=lines)
        )
        return source_id

    def add_chunk(self, chunk: Chunk) -> None:
        self.chunks.append(chunk)

    # --------------------------------------------------------------- lookup
    def get_chunk(self, chunk_id: str) -> Optional[Chunk]:
        for chunk in self.chunks:
            if chunk.id == chunk_id:
                return chunk
        return None

    # ---------------------------------------------------------- persistence
    def to_dict(self) -> Dict:
        return {
            "version": self.version,
            "kind": self.kind,
            "root": self.root,
            "created": self.created,
            "sources": [asdict(s) for s in self.sources],
            "chunks": [asdict(c) for c in self.chunks],
        }

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, indent=2)
        return path

    @classmethod
    def load(cls, path: Path) -> "Index":
        with Path(path).open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        idx = cls(
            kind=data["kind"],
            root=data["root"],
            version=data.get("version", 1),
            created=data.get("created", 0.0),
        )
        idx.sources = [Source(**s) for s in data.get("sources", [])]
        idx.chunks = [Chunk(**c) for c in data.get("chunks", [])]
        return idx


def next_chunk_id(counter: int) -> str:
    return f"c{counter:05d}"
