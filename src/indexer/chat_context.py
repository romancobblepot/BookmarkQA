"""What a chat turn is given to work with (11.134, 11.139): the earlier turns, the chunks held from the last answer, and how they meet the
new search. Pure functions plus one Pinecone fetch; nothing here calls a model, logs, or keeps text.

- `history_of(turns)`: the earlier questions and answers the router and the generator read: the last `CHAT_CONTEXT_TURNS` turns, the oldest
  dropped until they fit `CHAT_HISTORY_CHARS` (the newest is always kept).
- `held(turns)`: the chunk ids and page titles of the last answer that used any (an answer that abstained keeps none, so a weak search does
  not wipe what the chat held). At most `CHAT_CARRY_CHUNKS` ids.
- `fetch_held(index, tenant_id, ids)`: the held chunks' texts, read from the tenant's own namespace by id. An id that is gone (the page was
  indexed again, so its chunks have new ids) or still hidden is returned as `missing`: the caller searches again instead of answering from less.
- `merge(found, carried)`: on a search turn the held chunks join the search results before reranking, so the reranker (and the minimum
  score) decides whether they still matter: after a change of topic they fall away, after "tell me more" they stay. New results come first.
- `cache_reads` / `cache_writes`: who may use the response cache (11.140, 11.141): every turn that searches may read (an entry is a standalone
  answer); only the first message of a chat may write, because only its answer cannot depend on the chat.
- `cited_pages(turns)` / `pages_stale(turns, current)`: every turn that searched records the counters of the pages it cited; if any of those pages has
  changed since (a changed or removed page, 11.142), the chat searches again instead of answering from its earlier answers or held chunks.
"""

from indexer import tenant_search
from indexer.config import CHAT_CARRY_CHUNKS, CHAT_CONTEXT_TURNS, CHAT_HISTORY_CHARS
from indexer.hybrid import chunk_key

FETCH_FIELDS = tenant_search.FIELDS + ["pending"]


def history_of(turns: list[dict], keep: int = CHAT_CONTEXT_TURNS, max_chars: int = CHAT_HISTORY_CHARS) -> list[dict]:
    """[{"user", "assistant"}] oldest first, from stored turns (oldest first)."""
    recent = [{"user": turn["user_message"], "assistant": turn.get("answer", "")} for turn in (turns[-keep:] if keep > 0 else [])]
    while len(recent) > 1 and sum(len(t["user"]) + len(t["assistant"]) for t in recent) > max_chars:
        recent.pop(0)
    return recent


def held(turns: list[dict], limit: int = CHAT_CARRY_CHUNKS) -> dict:
    """{"ids": [...], "titles": [...]} of the newest turn that kept chunks; both empty if none did."""
    for turn in reversed(turns):
        ids = list(turn.get("chunk_ids") or [])[:limit]
        if ids:
            titles: list[str] = []
            for source in turn.get("sources") or []:
                name = source.get("title") or source.get("url") or ""
                if name and name not in titles:
                    titles.append(name)
            return {"ids": ids, "titles": titles}
    return {"ids": [], "titles": []}


def fetch_held(index, tenant_id: str, ids: list[str]) -> tuple[list[dict], list[str]]:
    """(hits, missing): the held chunks in the order of `ids`, shaped like search hits (no scores), and the ids that could not be read."""
    if not ids:
        return [], []
    store = tenant_search._scoped(index, tenant_id)  # refuses a bad tenant id; reads only that tenant's namespace
    found = store.fetch(list(ids), FETCH_FIELDS)
    hits, missing = [], []
    for chunk_id in ids:
        fields = found.get(chunk_id)
        if not isinstance(fields, dict) or fields.get("pending") or not fields.get("text"):
            missing.append(chunk_id)
            continue
        hits.append({"id": chunk_id, **{field: fields.get(field, "") for field in tenant_search.FIELDS},
                     "chunk_index": int(fields.get("chunk_index") or 0)})
    return hits, missing


def merge(found: list[dict], carried: list[dict]) -> list[dict]:
    """`found` (this turn's search) followed by the `carried` chunks it does not already hold; a chunk is the same if its id or its (page, place) is."""
    seen_ids = {hit.get("id") for hit in found if hit.get("id")}
    seen_keys = {chunk_key(hit) for hit in found}
    merged = list(found)
    for hit in carried:
        if hit.get("id") in seen_ids or chunk_key(hit) in seen_keys:
            continue
        merged.append(hit)
        seen_ids.add(hit.get("id"))
        seen_keys.add(chunk_key(hit))
    return merged


def cache_reads(searched: bool) -> bool:
    """The first message and every turn the router sends to search look the standalone question up; a turn answered without a search never does."""
    return searched


def cache_writes(first_message: bool, searched: bool) -> bool:
    """Option A (user, 2026-12-23): only the first message of a chat writes the cache. It is answered like `/query`, with no history, so its answer
    is a standalone answer; a follow-up's answer may lean on the chat and is never stored. (An abstained answer is never stored either.)"""
    return first_message and searched


def cited_pages(turns: list[dict], keep: int = CHAT_CONTEXT_TURNS) -> list[str]:
    """The page ids cited by the last `keep` turns (the ones the history gives the router and the generator), without repeats."""
    pages: list[str] = []
    for turn in turns[-keep:] if keep > 0 else []:
        for page in turn.get("page_versions") or {}:
            if page not in pages:
                pages.append(page)
    return pages


def pages_stale(turns: list[dict], current: dict[str, str] | None, keep: int = CHAT_CONTEXT_TURNS) -> bool:
    """True when a page cited in the last `keep` turns has a different counter now than when that turn was answered. Each turn is compared with
    its own record, so an old answer in the history stays flagged after a newer turn searched again. False when the counters could not be read
    (Redis down) or a turn predates the field: the check never blocks a chat on its own failure."""
    if current is None:
        return False
    for turn in turns[-keep:] if keep > 0 else []:
        for page, version in (turn.get("page_versions") or {}).items():
            if page in current and current[page] != str(version):
                return True
    return False
