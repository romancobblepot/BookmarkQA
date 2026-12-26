"""GET /pages: the addresses of a tenant's pages (crawler_architecture.md 11.174, 11.175)."""
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import httpx
import pytest

from indexer import service
from indexer.config import SWEEP_TOP_K
from indexer.pinecone_store import clean_url

EXTENSION_TESTS = Path(__file__).resolve().parent.parent / "extension" / "tests"

TENANT = "t_0123456789abcdef"
OTHER = "t_fedcba9876543210"


class FakeStore:
    def __init__(self, matches):
        self.matches, self.asked = matches, []

    def search(self, score_by, top_k, fields, filter=None, include_pending=False):
        self.asked.append({"dimension": len(score_by["values"]), "top_k": top_k, "fields": fields, "filter": filter, "include_pending": include_pending})
        return self.matches


class FakeIndex:
    def __init__(self, matches=()):
        self.stores, self.matches = {}, list(matches)

    def describe(self):
        return {"schema": {"fields": {"embedding": {"dimension": 8}}}}

    def for_namespace(self, namespace):
        return self.stores.setdefault(namespace, FakeStore(self.matches if namespace == TENANT else []))


def pipeline(matches):
    made = service.Pipeline.__new__(service.Pipeline)  # no embedder or models: only the index is used
    made.index = FakeIndex(matches)
    return made


def test_it_lists_one_address_per_page_sorted_from_a_search_on_the_first_chunk_only():
    made = pipeline([{"_id": "1", "url": "https://b.example/"}, {"_id": "2", "url": "https://a.example/x"}, {"_id": "3", "url": "https://b.example/"}, {"_id": "4"}])

    assert made.list_pages(TENANT) == {"urls": ["https://a.example/x", "https://b.example/"], "truncated": False}

    asked = made.index.stores[TENANT].asked[0]
    assert asked == {"dimension": 8, "top_k": SWEEP_TOP_K, "fields": ["url"], "filter": {"chunk_index": {"$eq": 0}}, "include_pending": False}
    assert made.list_pages(OTHER) == {"urls": [], "truncated": False}


def test_a_full_result_says_the_list_may_be_longer():
    made = pipeline([{"_id": str(n), "url": f"https://site{n}.example/"} for n in range(SWEEP_TOP_K)])
    found = made.list_pages(TENANT)
    assert found["truncated"] is True and len(found["urls"]) == SWEEP_TOP_K


def serve(pages, tenant_for=lambda token: TENANT if token == "good" else None):
    server = service.make_server(lambda question, tenant: {"answer": "x", "sources": []}, port=0, authenticate=tenant_for, pages=pages, cors_origins=())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def get(server, token="good", path="/pages"):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.get(f"http://127.0.0.1:{server.server_address[1]}{path}", headers=headers)


def test_the_route_needs_a_token_and_lists_only_the_tokens_tenant():
    seen = []
    server = serve(lambda tenant: seen.append(tenant) or {"urls": ["https://a.example/"], "truncated": False})
    try:
        assert get(server, token=None).status_code == 401
        assert get(server, token="bad").status_code == 401
        assert seen == []
        reply = get(server)
        assert reply.status_code == 200 and reply.json() == {"urls": ["https://a.example/"], "truncated": False} and seen == [TENANT]
        assert get(server, path="/pages/extra").status_code == 404
    finally:
        server.shutdown()


def test_without_a_page_lister_there_is_no_route_and_a_failing_index_is_a_plain_500():
    server = serve(None)
    try:
        assert get(server).status_code == 404
    finally:
        server.shutdown()

    def broken(tenant):
        raise RuntimeError("secret detail")

    server = serve(broken)
    try:
        reply = get(server)
        assert reply.status_code == 500 and "secret" not in reply.text
    finally:
        server.shutdown()


def test_the_address_cleaning_table_that_the_extension_also_checks():
    """extension/tests/clean_url_cases.json is checked by the extension's own tests too: the two cleanings cannot drift apart (11.175)."""
    cases = json.loads((EXTENSION_TESTS / "clean_url_cases.json").read_text())["cases"]
    assert len(cases) >= 20
    for address, expected in cases:
        assert clean_url(address) == expected, address


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_extension_reads_the_real_pages_route_and_acts_on_it():
    stored = ["https://news.example/a?id=7", "https://docs.example/guide", "upload://doc-1", "https://forgotten.example/old"]  # as the index stores them: cleaned
    made = pipeline([{"_id": str(n), "url": address} for n, address in enumerate(stored)])
    server = serve(made.list_pages, tenant_for=lambda token: TENANT if token == "contract-token" else None)
    try:
        done = subprocess.run(["node", str(EXTENSION_TESTS / "contract_pages_driver.mjs")], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "API_URL": f"http://127.0.0.1:{server.server_address[1]}", "API_TOKEN": "contract-token"})
    finally:
        server.shutdown()
    assert done.returncode == 0, done.stderr[-800:]
    out = json.loads(done.stdout)
    assert out["result"]["reconcile"] == {"status": "done", "matched": 2, "held": 1, "truncated": False, "removed": 0}
    assert out["calls"] == [["/bookmarks", ["https://only-here.example/new"]]]  # only the page the server lacks is sent; the tracked address matched its cleaned form
    assert out["held"] == ["https://forgotten.example/old"] and out["result"]["held"] == 1
    assert "https://news.example/a?utm_source=mail&id=7" in out["sent"]
