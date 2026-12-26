"""The record both strategies produce."""

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Chunk:
    strategy: str  # "A" or "B": the collection the chunk is stored in
    url: str
    title: str
    category: str
    heading_path: str  # "Raft > Leader election"; empty for strategy A
    chunk_index: int  # position within the page
    text: str
    fallback: bool = False  # a strategy-B page chunked by A (no headings, or an unbalanced code fence)

    @property
    def chunk_id(self) -> str:
        """The same strategy, page, position and text always give the same id."""
        key = "\x1f".join([self.strategy, self.url, str(self.chunk_index), self.text])
        return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]
