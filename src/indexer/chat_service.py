"""One chat turn, as the events of a stream (11.146): what `POST /chat` does between the request and the reply.

`ChatEngine.open(tenant, session_id, message)` runs before the first byte is sent and raises what the HTTP layer answers with a status:
`SessionNotFound` (404), `TooManySessions` (409), `ChatBusy` (409: this process is already answering another message of the session), and any
storage error (503). It returns a `ChatTurn`; `ChatEngine.run(turn)` then yields `(event, data)` pairs for the SSE stream:

  meta   {"turn": n, "searched": bool}                       once the router has decided
  delta  {"text": "..."}                                     the answer as it is written (a cached answer is one piece)
  done   {"session_id", "turn", "answer", "searched", "cached", "sources", "confidence"?, "replayed"?}   after the turn is stored
  error  {"error": "internal error" | "conflict" | "could not save the turn"}   the stream ends; nothing was stored

A turn that did not search has `sources: []` and no `confidence` (user, 2026-12-23). The steps of a follow-up, in order (11.139 to 11.142):
the last turns are read; the held chunks are fetched by id; the counters of the pages the recent turns cited are read (a changed or removed page, or a held
chunk that is gone, forces a search); the router decides; a search turn looks the cache up by its standalone question, else retrieves (the held chunks join
the candidates before reranking), writes the answer with the chat prompt and, if it was the first message of the chat, stores it in the cache like `/query`
does; a turn that does not search answers from the held chunks and the earlier answers. The turn is stored last, after the answer is complete: a client
that went away mid-answer stores nothing. With a `message_id` (11.149) a resend of a message that was stored is not answered again: `open` finds its
marker and the stream replays the stored answer (`meta`, one `delta`, `done` with `"replayed": true`); the same id with other text is `MessageIdReused` (409);
a resend that ran at the same time in another task loses the transaction and replays the first try's answer. No text is logged: only what telemetry allows (counts, times, the reason for a forced search).
"""

import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import closing

from indexer import chat_context, telemetry
from indexer.chat_store import CHUNK_ID, PAGE_ID, TITLE_CHARS, DuplicateMessage, SessionNotFound, TooManySessions, TurnConflict, message_hash
from indexer.config import CACHE_VERSION, CHAT_CONTEXT_TURNS
from indexer.generate import ABSTAIN, chunk_labels, distinct_pages, link_citations


def public_session(item: dict) -> dict:
    """A session as the client sees it: no tenant id, no keys."""
    out = {k: item[k] for k in ("session_id", "title", "archived", "turn_count", "created_at", "updated_at") if k in item}
    out["pinned"] = bool(item.get("pinned"))  # chats from before pinning have no flag (11.279)
    return out


def public_turn(item: dict) -> dict:
    """A stored turn as the client sees it: what was asked and answered, and (for a turn that searched) its sources and confidence. The chunk ids, the page
    counters and the pipeline version stay inside."""
    out = {k: item[k] for k in ("turn", "created_at", "user_message", "standalone_question", "answer", "searched", "abstained") if k in item}
    out["sources"] = item.get("sources", []) if item.get("searched") else []
    if item.get("searched"):
        out["confidence"] = item.get("confidence", "none")
    return out


class ChatBusy(Exception):
    """A message of the session is being answered (by this process or, through the lease, by another task), or this very message is."""


class MessageIdReused(Exception):
    """The message id was used for another message (or another session) in the last 24 hours."""


def iter_one(text: str) -> Iterator[str]:
    yield text


class ChatTurn:
    """What `open` read for one message. `release()` lets the next message of the session in (safe to call twice)."""

    def __init__(self, engine, tenant_id: str, session_id: str | None, message: str, turns: list[dict], number: int, message_id: str | None = None,
                 replay: dict | None = None, holds_session: bool = True, lease: str | None = None) -> None:
        self.engine, self.tenant_id, self.session_id, self.message, self.turns, self.number = engine, tenant_id, session_id, message, turns, number
        self.message_id, self.replay, self.lease = message_id, replay, lease  # replay: the stored turn to give again (a resend); lease: the owner token held in DynamoDB
        self._holds_session, self._holds_message = holds_session and session_id is not None, message_id is not None

    def release(self) -> None:
        if self._holds_session:
            self._holds_session = False
            self.engine._release(self.tenant_id, self.session_id, self.lease)
        if self._holds_message:
            self._holds_message = False
            self.engine._release_message(self.tenant_id, self.message_id)


class ChatEngine:
    """`store` is an indexer.chat_store.ChatStore; `pipeline` has `.rag`, `.generator`, `.index`, `.cache` and `.candidates_for(tenant_id)` (indexer.service.Pipeline);
    `router` is an indexer.chat.Router."""

    def __init__(self, store, pipeline, router, titler=None) -> None:
        self.store, self.pipeline, self.router, self.titler = store, pipeline, router, titler  # titler: indexer.chat.Titler, or None for no model titles
        self._busy: set[tuple[str, str]] = set()
        self._sending: set[tuple[str, str]] = set()  # (tenant, message id) of the messages being answered by this process
        self._lock = threading.Lock()

    # -- before the stream ---------------------------------------------------------------------------------------------------------
    def open(self, tenant_id: str, session_id: str | None, message: str, message_id: str | None = None) -> ChatTurn:
        if message_id is None:
            return self._open(tenant_id, session_id, message)
        with self._lock:
            if (tenant_id, message_id) in self._sending:
                raise ChatBusy(message_id)  # the first try of this very message is still running here
            self._sending.add((tenant_id, message_id))
        try:
            stored = self._stored(tenant_id, session_id, message, message_id)
            if stored is not None:  # a resend: no session lock, nothing to read but the stored turn
                return ChatTurn(self, tenant_id, stored["session_id"], message, [], stored["turn"], message_id, stored, holds_session=False)
            turn = self._open(tenant_id, session_id, message)
        except BaseException:
            self._release_message(tenant_id, message_id)
            raise
        turn.message_id, turn._holds_message = message_id, True
        return turn

    def _stored(self, tenant_id: str, session_id: str | None, message: str, message_id: str) -> dict | None:
        """The turn already stored for this message id: {"session_id", "turn", "stored"}, or None (never stored, or its session is gone: the stale marker is removed)."""
        marker = self.store.find_message(tenant_id, message_id)
        if marker is None:
            return None
        if marker["text_hash"] != message_hash(message) or (session_id is not None and session_id != marker["session_id"]):
            raise MessageIdReused(message_id)
        try:
            stored = self.store.get_turn(tenant_id, marker["session_id"], marker["turn"])
        except SessionNotFound:
            stored = None
        if stored is None:
            self.store.forget_message(tenant_id, message_id)
            return None
        return {"session_id": marker["session_id"], "turn": marker["turn"], "stored": stored}

    def _release_message(self, tenant_id: str, message_id: str) -> None:
        with self._lock:
            self._sending.discard((tenant_id, message_id))

    def _open(self, tenant_id: str, session_id: str | None, message: str) -> ChatTurn:
        if session_id is None:
            if self.store.count_active(tenant_id) >= self.store.max_active:
                raise TooManySessions(tenant_id)
            return ChatTurn(self, tenant_id, None, message, [], 1)
        with self._lock:
            if (tenant_id, session_id) in self._busy:
                raise ChatBusy(session_id)
            self._busy.add((tenant_id, session_id))
        lease = uuid.uuid4().hex
        taken = False
        try:
            count = self.store.get_session(tenant_id, session_id)["turn_count"]  # SessionNotFound for a session that is not this tenant's, before anything is written
            taken = self.store.acquire_lease(tenant_id, session_id, lease)
            if not taken:  # another task is answering this chat: refused now, not after a wasted answer (11.152)
                raise ChatBusy(session_id)
            turns = self.store.recent_turns(tenant_id, session_id, CHAT_CONTEXT_TURNS)  # read after the lease: it holds what the turn before stored
            number = turns[-1]["turn"] + 1 if turns else count + 1
        except BaseException:
            self._release(tenant_id, session_id, lease if taken else None)
            raise
        return ChatTurn(self, tenant_id, session_id, message, turns, number, lease=lease)

    def _release(self, tenant_id: str, session_id: str, lease: str | None = None) -> None:
        with self._lock:
            self._busy.discard((tenant_id, session_id))
        if lease is not None:
            try:
                self.store.release_lease(tenant_id, session_id, lease)
            except Exception as error:  # it runs out by itself within CHAT_LEASE_SECONDS
                telemetry.note(lease_release_error=type(error).__name__)

    # -- the stream ----------------------------------------------------------------------------------------------------------------
    def run(self, turn: ChatTurn) -> Iterator[tuple[str, dict]]:
        try:
            yield from self._run(turn)
        except (Exception, SystemExit) as error:  # a missing key exits elsewhere; here it must not stop the server
            telemetry.note(error=type(error).__name__, status=500)
            print(f"chat failed for {turn.tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
            yield "error", {"error": "internal error"}
        finally:
            turn.release()

    def _replay(self, session_id: str, stored: dict) -> Iterator[tuple[str, dict]]:
        """A resend of a message that was stored: the stored answer again, no model call, nothing stored."""
        telemetry.note(replayed=True, turn=stored["turn"])
        yield "meta", {"turn": stored["turn"], "searched": bool(stored.get("searched"))}
        yield "delta", {"text": stored["answer"]}
        yield "done", self._done(session_id, stored["turn"], stored, replayed=True)

    @staticmethod
    def _done(session_id: str, number: int, stored: dict, replayed: bool = False) -> dict:
        searched = bool(stored.get("searched"))
        done = {"session_id": session_id, "turn": number, "answer": stored["answer"], "searched": searched, "cached": bool(stored.get("cached")),
                "sources": stored.get("sources", []) if searched else []}
        if searched:
            done["confidence"] = stored.get("confidence", "none")
        if replayed:
            done["replayed"] = True
        return done

    def _run(self, turn: ChatTurn) -> Iterator[tuple[str, dict]]:
        if turn.replay:
            yield from self._replay(turn.replay["session_id"], turn.replay["stored"])
            return
        tenant_id, message, turns = turn.tenant_id, turn.message, turn.turns
        first = not turns
        history, held = chat_context.history_of(turns), chat_context.held(turns)
        telemetry.note(first=first, turn=turn.number, question_chars=len(message), history_turns=len(history))
        carried, missing = self._held_chunks(tenant_id, held["ids"])
        stale = self._stale(tenant_id, turns)
        reason = "page changed" if stale else "held chunk gone" if missing else None
        decision = self.router.decide(message, history, held["titles"], force_search=reason is not None)
        searched, question = decision["search"], decision["question"] if decision["search"] else ""
        telemetry.note(searched=searched, decided_by=decision["decided_by"], **({"forced": reason} if turns else {}))
        if decision["decided_by"] == "model" and self.router.last:
            telemetry.note(router_prompt_tokens=self.router.last.get("prompt_tokens", 0), router_completion_tokens=self.router.last.get("completion_tokens", 0),
                           router_cost=self.router.last.get("cost", 0.0))
        yield "meta", {"turn": turn.number, "searched": searched}

        result: dict = {}
        parts: list[str] = []
        cached = False
        key = self.pipeline.cache.key(tenant_id, question) if searched and self.pipeline.cache else None
        entry = self.pipeline.cache.get_fresh(tenant_id, key) if key and chat_context.cache_reads(searched) else None
        if entry:
            cached = True
            result = {"answer": entry["answer"], "sources": entry.get("sources", []), "confidence": entry.get("confidence", "none"),
                      "chunk_ids": entry.get("chunk_ids", []), "pages": entry.get("pages", {})}
            parts.append(entry["answer"])
            telemetry.note(cache="hit", first_token_ms=self._since_start())
            yield "delta", {"text": entry["answer"]}
        else:
            if key:
                telemetry.note(cache="miss")
            plan = None
            if searched:
                plan = self.pipeline.rag.plan(question, self._candidates(tenant_id, carried), self._page_versions(tenant_id))
                pieces = self._search_pieces(plan, history, message, first, question)
            else:
                context = [hit["text"] for hit in carried]
                labels = chunk_labels([hit["url"] for hit in carried], [hit["chunk_index"] for hit in carried], [hit.get("title", "") for hit in carried]) if carried else None
                pieces = self.pipeline.generator.stream_chat(message, history, context, labels)
            with closing(pieces), telemetry.stage("generate"):
                for piece in pieces:
                    if not parts:
                        telemetry.note(first_token_ms=self._since_start())
                    parts.append(piece)
                    yield "delta", {"text": piece}
            answer = "".join(parts).strip()
            result = (self.pipeline.rag.finish(plan, answer, self.pipeline.cache is not None) if plan
                      else {"answer": link_citations(answer, distinct_pages(carried)) if carried and not answer.startswith(ABSTAIN) else answer})
            if key and chat_context.cache_writes(first, searched) and result.get("pages") and result.get("confidence") != "none":
                self.pipeline.cache.set(key, {"answer": result["answer"], "sources": result["sources"], "confidence": result["confidence"],
                                              "chunk_ids": result.get("chunk_ids", []), "pages": result["pages"]})
        answer = result["answer"]
        abstained = answer.startswith(ABSTAIN)
        stored = {"user_message": message, "standalone_question": question, "searched": searched, "answer": answer, "abstained": abstained, "cached": cached,
                  "confidence": "none", "chunk_ids": [], "sources": [], "page_versions": {}, "pipeline_version": CACHE_VERSION}
        if searched and not abstained:  # an abstained answer holds nothing: the chat keeps what it held before (11.139)
            stored.update(confidence=result.get("confidence", "none"), sources=result.get("sources", []),
                          chunk_ids=[i for i in result.get("chunk_ids", []) if isinstance(i, str) and CHUNK_ID.fullmatch(i)][:50],
                          page_versions={p: str(v) for p, v in (result.get("pages") or {}).items() if PAGE_ID.fullmatch(p) and str(v).isdigit()})
        telemetry.note(answer_chars=len(answer), sources=len(stored["sources"]), abstained=abstained, **({"confidence": stored["confidence"]} if searched else {}))
        try:
            if turn.session_id is None:
                session_id, number = self.store.create_session(tenant_id, stored, message_id=turn.message_id), 1
            else:
                session_id, number = turn.session_id, self.store.append_turn(tenant_id, turn.session_id, stored, expected_turn=turn.number, message_id=turn.message_id)
        except (DuplicateMessage, TurnConflict) as clash:
            # The same message was stored by a try running in another task (the turn number it expected is taken too): give that answer, there is nothing more to
            # write. Anything else that took the turn number first is a real conflict.
            winner = self._winner(tenant_id, message, turn.message_id) if turn.message_id is not None else None
            if winner is not None:
                telemetry.note(replayed=True)
                yield "done", self._done(winner["session_id"], winner["turn"], winner["stored"], replayed=True)
                return
            telemetry.note(error=type(clash).__name__, status=409)
            yield "error", {"error": "conflict"}
            return
        except Exception as error:  # DynamoDB unreachable, throttled, a refused turn: the answer is on the client's screen but not stored
            telemetry.note(error=type(error).__name__, status=503)
            print(f"chat turn not saved for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
            yield "error", {"error": "could not save the turn"}
            return
        yield "done", self._done(session_id, number, stored)
        if first and turn.session_id is None:  # the title comes after `done`: the answer is complete on the screen first (11.271)
            title = self._title(tenant_id, session_id, message, "" if abstained else answer)
            if title:
                yield "title", {"session_id": session_id, "title": title}

    # -- the steps -----------------------------------------------------------------------------------------------------------------
    def _title(self, tenant_id: str, session_id: str, message: str, answer: str) -> str | None:
        """A model-written title for a chat that has just got its first answer, stored only if the title is still the first-message one. None: no
        model, a failed call or a rename in the meantime (the existing title stays). Never raises, never counts against the token limits."""
        if self.titler is None:
            return None
        try:
            title = self.titler.title(message, answer)
            if self.titler.last:
                telemetry.note(title_prompt_tokens=self.titler.last.get("prompt_tokens", 0), title_completion_tokens=self.titler.last.get("completion_tokens", 0),
                               title_cost=self.titler.last.get("cost", 0.0))
            if not title:
                telemetry.note(title="none")
                return None
            changed = self.store.retitle(tenant_id, session_id, title, message.strip()[:TITLE_CHARS])
            telemetry.note(title="set" if changed else "kept")
            return title if changed else None
        except (Exception, SystemExit) as error:
            telemetry.note(title_error=type(error).__name__)
            return None

    def _winner(self, tenant_id: str, message: str, message_id: str) -> dict | None:
        try:
            return self._stored(tenant_id, None, message, message_id)
        except (MessageIdReused, Exception):
            return None

    def _since_start(self) -> int:
        trace = telemetry.current()
        return round((time.monotonic() - trace.started) * 1000) if trace is not None else 0

    def _held_chunks(self, tenant_id: str, ids: list[str]) -> tuple[list[dict], list[str]]:
        """The held chunks, and the ids that could not be read. A failing read counts as every id missing: the turn then searches."""
        if not ids:
            return [], []
        try:
            return chat_context.fetch_held(self.pipeline.index, tenant_id, ids)
        except (Exception, SystemExit) as error:
            telemetry.note(held_fetch_error=type(error).__name__)
            return [], list(ids)

    def _stale(self, tenant_id: str, turns: list[dict]) -> bool:
        cache = self.pipeline.cache
        pages = chat_context.cited_pages(turns)
        if cache is None or not pages:
            return False
        return chat_context.pages_stale(turns, cache.versions_by_id(tenant_id, pages))  # None (Redis down) is not stale

    def _page_versions(self, tenant_id: str):
        cache = self.pipeline.cache
        return (lambda urls: cache.page_versions(tenant_id, urls)) if cache else None

    def _candidates(self, tenant_id: str, carried: list[dict]):
        search = self.pipeline.candidates_for(tenant_id)
        return lambda query: chat_context.merge(search(query), carried)

    def _search_pieces(self, plan: dict, history: list[dict], message: str, first: bool, question: str) -> Iterator[str]:
        """The answer of a search turn as it is written. No chunk passed the minimum score: the one piece is ABSTAIN, no call. The first message of a chat is
        answered as `/query` answers (no chat prompt), so its answer can go to the shared cache."""
        generator, extra = self.pipeline.generator, plan["extra"]
        if not plan["hits"]:
            return iter_one(ABSTAIN)
        if first:
            return generator.stream_generate(question, plan["context"], plan["labels"], **extra)
        return generator.stream_chat(question, history, plan["context"], plan["labels"], extra.get("confidence"), message)
