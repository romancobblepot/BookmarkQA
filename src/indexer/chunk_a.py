"""Strategy A: recursive splitting by size, as in the reference project."""

from collections.abc import Callable

from langchain_text_splitters import RecursiveCharacterTextSplitter

from indexer.chunk import Chunk
from indexer.config import CHUNK_OVERLAP, CHUNK_SIZE
from indexer.pages import Page


def chunk_a(page: Page, strategy: str = "A", fallback: bool = False) -> list[Chunk]:
    splitter = RecursiveCharacterTextSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
    texts = [t for t in splitter.split_text(page.body) if t.strip()]
    return [Chunk(strategy, page.url, page.title, page.category, "", i, text, fallback) for i, text in enumerate(texts)]


def chunk_a_by_tokens(page: Page, count: Callable[[str], int], limit: int) -> list[Chunk]:
    """A page that strategy B cannot split: recursive splitting by tokens, so no chunk is cut off by the model."""
    splitter = RecursiveCharacterTextSplitter(chunk_size=limit, chunk_overlap=limit * CHUNK_OVERLAP // CHUNK_SIZE, length_function=count)
    texts = [t for t in splitter.split_text(page.body) if t.strip()]
    return [Chunk("B", page.url, page.title, page.category, "", i, text, True) for i, text in enumerate(texts)]
