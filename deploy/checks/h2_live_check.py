"""H2: the live check of the per-account budgets (crawler_architecture.md 11.211, 11.236) against https://api.bookmarkqa.com, on the TEST tenant only.

Run by hand from a directory holding pkce_state.json and pasted_callback.txt (both are deleted when read), with the project root on the path:

    PYTHONPATH=src:. python deploy/checks/h2_live_check.py A C      # then read the two items in the console
    PYTHONPATH=src:. python deploy/checks/h2_live_check.py B        # a second login: it uses up the hourly token budget of the test tenant

  A  one chat turn and one /query, answered 200: the person then reads the `tokens` item in DynamoDB (`bookmark-limits`): `hour_used` about 3,000 to 5,000.
  C  20 simultaneous POST /bookmarks/remove with 5 made-up addresses each (100 units, no real page is touched): the `jobs` item's `hour_used` must rise by exactly 100.
  B  chat turns in ONE chat (a new chat per turn hits the 10-active-chats limit, found 2026-12-27) until the first 429 (at most 45): checks the answer's shape
     and Retry-After, that /query is refused too (one pool), and that reading (GET /pages) still works. The chat it made is deleted at the end.
  Q  one /query with a never-asked question while B's lock is on: must be 429 (the pool is shared with chat).
  X  deletes the chats this check made (title starts with the check's question); run it first if an earlier run left some.

It stops unless the login belongs to the test tenant. The token is never printed or kept; only statuses and counts are printed.
"""
import json
import sys
import threading
import time

import httpx

from h7_attack_check import api, login, note  # the login helper stops unless the tenant is the test tenant; `api` is the shared client

AUTH: dict = {}  # set once after the login
QUESTION = "Which pages do I have about programming?"


def chats() -> list[dict]:
    response = api.get("/chat/sessions?limit=50", headers=AUTH)  # 50 is the largest page the API gives (100 was refused with 400 and read as "no chats")
    if response.status_code != 200:
        sys.exit(f"listing the chats failed: {response.status_code}")
    return response.json().get("sessions", [])


def delete_chat(session_id: str) -> int:
    return api.delete(f"/chat/sessions/{session_id}", headers=AUTH).status_code


def part_q(auth: dict) -> None:
    print("\n-- Q: /query with a question nobody asked before (an answer from the cache is not charged, so it is never refused: 11.241)")
    fresh = f"{QUESTION} (check {int(time.time())})"
    response = api.post("/query", headers={**auth, "Content-Type": "application/json"}, content=json.dumps({"question": fresh}))
    print(f"status {response.status_code} | X-Cache: {response.headers.get('x-cache')} | Retry-After: {response.headers.get('retry-after')}")
    print("RESULT Q:", "pass (refused: one pool)" if response.status_code == 429 else "NOT refused: read the line above")


def part_x(auth: dict) -> None:
    print("\n-- X: delete the chats this check made")
    mine = [c for c in chats() if str(c.get("title", "")).startswith(QUESTION[:25])]
    print(f"active chats: {len(chats())}, made by this check: {len(mine)}")
    print("deleted:", sorted(delete_chat(c["session_id"]) for c in mine))


def chat_turn(auth: dict, message: str, session_id: str | None = None) -> tuple[int, dict, str]:
    """One /chat request, read to its end. Returns (status, headers, the body text of a refusal or the number of events of an answer)."""
    body = {"message": message, **({"session_id": session_id} if session_id else {})}
    with api.stream("POST", "/chat", headers={**auth, "Content-Type": "application/json"}, content=json.dumps(body)) as response:
        if response.status_code != 200:
            return response.status_code, dict(response.headers), response.read().decode()
        events = sum(1 for line in response.iter_lines() if line.startswith("event:"))
        return 200, dict(response.headers), f"{events} events"


def part_a(auth: dict) -> None:
    print("\n-- A: one chat turn and one /query (then read the `tokens` item: hour_used about 3,000 to 5,000)")
    status, _, text = chat_turn(auth, QUESTION)
    print(f"chat: {status} ({text[:60]})")
    response = api.post("/query", headers={**auth, "Content-Type": "application/json"}, content=json.dumps({"question": QUESTION}))
    print(f"query: {response.status_code}")
    print("RESULT A:", "both answered" if status == 200 and response.status_code == 200 else "NOT both answered: read the statuses above")


def part_c(auth: dict) -> None:
    print("\n-- C: 20 simultaneous removals of 5 made-up addresses each (then read the `jobs` item: hour_used must rise by exactly 100)")
    stamp = int(time.time())
    gate = threading.Barrier(20)
    answers: list[int] = []

    def one(number: int) -> None:
        urls = [f"https://h2-check-{stamp}-{number}-{k}.example/page" for k in range(5)]
        gate.wait()  # all 20 leave together
        try:
            response = api.post("/bookmarks/remove", headers={**auth, "Content-Type": "application/json"}, content=json.dumps({"urls": urls}))
            answers.append(response.status_code)
        except httpx.HTTPError as error:
            answers.append(0)
            note("a request gave no answer", type(error).__name__)

    threads = [threading.Thread(target=one, args=(n,)) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    accepted = answers.count(202)
    print(f"statuses: {sorted(answers)} | accepted (202): {accepted} of 20 = {accepted * 5} units")
    print("RESULT C:", f"read the `jobs` item: hour_used must have risen by exactly {accepted * 5}")


def part_b(auth: dict) -> None:
    print("\n-- B: chat turns until the first 429 (at most 45)")
    before = {c["session_id"] for c in chats()}
    session_id = None
    for turn in range(1, 46):
        status, headers, text = chat_turn(auth, QUESTION, session_id)
        if status == 200:
            if session_id is None:
                new = [c["session_id"] for c in chats() if c["session_id"] not in before]
                session_id = new[0] if len(new) == 1 else None
                if session_id is None:
                    print("could not tell which chat was made: stopping"), sys.exit(1)
            continue
        print(f"turn {turn}: status {status}")
        break
    else:
        print("no 429 after 45 turns: the budget was not reached (read the `tokens` item)")
        return
    if status != 429:
        print("RESULT B: stopped by a status that is not 429:", status, text[:80])
        return
    body = json.loads(text)
    retry_after = headers.get("retry-after")
    print("Retry-After header:", retry_after, "| keys of the body:", sorted(body))
    print("sentence:", body.get("error"))
    ok_shape = retry_after is not None and retry_after.isdigit() and {"error", "retry_after", "resets_at"} <= set(body) and "limit" in body["error"].lower()
    query = api.post("/query", headers={**auth, "Content-Type": "application/json"}, content=json.dumps({"question": QUESTION}))
    pages = api.get("/pages", headers=auth)
    print(f"/query now: {query.status_code} (429 expected: one pool) | GET /pages: {pages.status_code} (200 expected: reading is not budgeted)")
    print("RESULT B:", "pass" if ok_shape and query.status_code == 429 and pages.status_code == 200 else "check the lines above")
    if session_id:
        print("chat deleted:", delete_chat(session_id))


def main() -> None:
    parts = [p for p in sys.argv[1:] if p in ("A", "B", "C", "Q", "X")]
    if not parts:
        sys.exit("usage: h2_live_check.py A C   (or B, or X)")
    token = login()
    auth = {"Authorization": f"Bearer {token}"}
    AUTH.update(auth)
    for part in parts:
        {"A": part_a, "B": part_b, "C": part_c, "Q": part_q, "X": part_x}[part](auth)


if __name__ == "__main__":
    main()
