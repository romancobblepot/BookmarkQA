import json
import threading

import httpx
import pytest

from extension.receiver import make_server


def bookmark(url, title="t", folder="Bookmarks bar"):
    return {"url": url, "title": title, "folder": folder}


@pytest.fixture
def post(tmp_path):
    server = make_server(0, store=tmp_path / "received.json", token="t")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def send(path, body, token="t", **headers):
        return httpx.post(base + path, json=body, headers={"Authorization": f"Bearer {token}", **headers})

    send.store = lambda: {
        b["url"].split("//")[1].split(".")[0]
        for b in json.loads((tmp_path / "received.json").read_text())["bookmarks"]
    }
    yield send
    server.shutdown()
    server.server_close()


def test_asks_for_the_list_only_when_the_hash_is_new(post):
    assert post("/sync/check", {"hash": "x1"}).json() == {"need_list": True}

    post("/sync/list", {"hash": "x1", "bookmarks": [bookmark("https://a.example/")]})

    assert post("/sync/check", {"hash": "x1"}).json() == {"need_list": False}
    assert post("/sync/check", {"hash": "y7"}).json() == {"need_list": True}


def test_compares_a_new_list_url_by_url(post):
    first = [bookmark("https://a.example/"), bookmark("https://b.example/")]
    second = [bookmark("https://a.example/", title="renamed"), bookmark("https://c.example/")]
    post("/sync/list", {"hash": "1", "bookmarks": first})

    reply = post("/sync/list", {"hash": "2", "bookmarks": second}).json()

    assert reply == {"added": 1, "deleted": 1, "updated": 1, "held_deletions": 0}


@pytest.mark.parametrize(
    "token, headers, status",
    [("wrong", {}, 401), ("t", {"Origin": "https://site.example"}, 403)],
)
def test_refuses_other_senders(post, token, headers, status):
    assert post("/sync/check", {"hash": "x"}, token=token, **headers).status_code == status


def test_accepts_the_extension_origin(post):
    assert post("/sync/check", {"hash": "x"}, Origin="chrome-extension://abc").status_code == 200


@pytest.mark.parametrize("path, body", [("/sync/list", {"hash": "x"}), ("/sync/check", [])])
def test_rejects_a_malformed_body(post, path, body):
    assert post(path, body).status_code == 400


def send(post, number, *names):
    urls = [bookmark(f"https://{name}.example/") for name in names]
    return post("/sync/list", {"hash": str(number), "bookmarks": urls}).json()


def stored(post):
    return post.store()


def test_holds_a_deletion_of_more_than_half_but_still_adds(post):
    send(post, 1, "a", "b", "c", "d")

    reply = send(post, 2, "a", "e")

    assert reply == {"added": 1, "deleted": 0, "updated": 0, "held_deletions": 3}
    assert stored(post) == {"a", "b", "c", "d", "e"}
    assert post("/status", {}).json() == {"held_deletions": 3, "held_hash": "2", "changes": []}
    assert post("/sync/check", {"hash": "2"}).json() == {"need_list": False}


def test_confirming_deletes_what_was_held(post):
    send(post, 1, "a", "b", "c", "d")
    send(post, 2, "a")

    assert post("/deletions/confirm", {"hash": "2"}).json() == {"deleted": 3}
    assert stored(post) == {"a"}
    assert post("/status", {}).json()["held_deletions"] == 0


def test_cancelling_keeps_them_and_does_not_ask_again(post):
    send(post, 1, "a", "b", "c", "d")
    send(post, 2, "a")

    assert post("/deletions/cancel", {"hash": "2"}).json() == {"kept": 3}
    reply = send(post, 3, "e")

    assert (reply["deleted"], reply["held_deletions"]) == (1, 0)  # only "a"
    assert stored(post) == {"b", "c", "d", "e"}


def test_a_correct_list_replaces_the_held_one(post):
    send(post, 1, "a", "b", "c", "d")
    send(post, 2, "a")

    reply = send(post, 3, "a", "b", "c", "d")

    assert reply == {"added": 0, "deleted": 0, "updated": 0, "held_deletions": 0}


def test_held_urls_are_not_deleted_by_a_later_list_without_an_answer(post):
    send(post, 1, "a", "b", "c", "d")
    send(post, 2, "a")

    reply = send(post, 3, "a", *"efghijklm")

    assert (reply["deleted"], reply["held_deletions"]) == (0, 3)


def test_an_answer_to_an_outdated_question_is_refused(post):
    send(post, 1, "a", "b", "c", "d")
    send(post, 2, "a")
    send(post, 3, "b")

    assert post("/deletions/confirm", {"hash": "2"}).status_code == 409
    assert stored(post) == {"a", "b", "c", "d"}


def test_status_returns_recorded_changes(post, tmp_path):
    change = {"url": "https://a.example/", "title": "A", "changed_at": "2026-12-10T10:00:00Z", "change_percent": 12}
    (tmp_path / "extension_changes.json").write_text(json.dumps([change]))

    assert post("/status", {}).json()["changes"] == [change]


def test_unknown_path(post):
    assert post("/other", {}).status_code == 404
