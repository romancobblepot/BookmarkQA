"""Sending a stream of events as server-sent events, with a keep-alive (11.147).

`pump(events, write)` runs the event generator in a helper thread and writes each event as `event: <name>` / `data: <json>` / blank line; while the generator
is busy (a slow search or model call) it writes a comment line `: keep-alive` every `keepalive_s`, so a load balancer's idle timeout (60 s) does not cut the
stream. The helper thread carries the request's telemetry context. If a write fails (the client went away) the helper stops after its current step, closes the
generator (which frees what it holds), and `pump` returns False.
"""

import contextvars
import json
import queue
import threading
from collections.abc import Callable, Iterator

KEEPALIVE_SECONDS = 15.0
CLIENT_GONE = (BrokenPipeError, ConnectionResetError, TimeoutError)
_DONE = object()


def encode(name: str, data: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


def pump(events: Iterator[tuple[str, dict]], write: Callable[[bytes], None], keepalive_s: float = KEEPALIVE_SECONDS) -> bool:
    """True when every event was written; False when the client went away."""
    items: queue.Queue = queue.Queue()
    stop = threading.Event()

    def work() -> None:
        try:
            for item in events:
                items.put(item)
                if stop.is_set():
                    break
        except BaseException as error:  # handed to the caller's thread
            items.put(error)
        finally:
            try:
                events.close()  # from this thread: a running generator cannot be closed from another
            except Exception:
                pass
            items.put(_DONE)

    thread = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
    thread.start()
    gone = False
    try:
        while True:
            try:
                item = items.get(timeout=keepalive_s)
            except queue.Empty:
                write(b": keep-alive\n\n")
                continue
            if item is _DONE:
                break
            if isinstance(item, BaseException):
                raise item
            write(encode(*item))
    except CLIENT_GONE:
        gone = True
    finally:
        stop.set()
        thread.join()
    return not gone
