"""The jobs and uploads budgets on the ingestion API (crawler_architecture.md 11.211): one unit per address and per file, a 429 before any work, units given
back for what was not taken."""
import threading

import boto3
import httpx
import moto
import pytest

from indexer import ingest_service, jobs, staging, tenants
from indexer.files import FilesLimit
from indexer.limits import TABLE_SPEC, Limiter

LIMITS = {"jobs": {"hour": 5, "day": 8}, "uploads": {"hour": 2, "day": None}}
NOW = 1_800_000_000


@pytest.fixture
def world(monkeypatch, tmp_path):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="bookmark-limits", **TABLE_SPEC)
        path = tmp_path / "tenants.json"
        alice_id, alice = tenants.create("alice", path)
        _, bob = tenants.create("bob", path)
        w = type("World", (), {})()
        w.client, w.alice_id, w.tokens = client, alice_id, {"alice": alice, "bob": bob}
        w.queued, w.removed, w.staged, w.fail = [], [], [], None

        def enqueue(tenant_id, bookmarks):
            if w.fail:
                raise w.fail
            if not isinstance(bookmarks, list) or len(bookmarks) > 100:
                raise jobs.JobsRefused("send 1 to 100 bookmarks")
            w.queued.append(len(bookmarks))
            return [f"id{i}" for i, b in enumerate(bookmarks) if "dup" not in b["url"]]  # a duplicate is not queued

        def remove(tenant_id, urls, keep_removed=False):
            w.removed.append(len(urls))
            return [f"id{i}" for i in range(len(urls))]

        def stage(tenant_id, data, name=None):
            if w.fail:
                raise w.fail
            w.staged.append(len(data))
            return "f" * 32

        w.limiter = Limiter(client, "bookmark-limits", LIMITS, lambda: NOW)
        server = ingest_service.make_server(stage, enqueue, port=0, tenants_file=path, remove=remove, limiter=w.limiter)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        w.post = lambda route, body=None, content=None, token="alice": httpx.post(base + route, json=body, content=content,
                                                                                  headers={"Authorization": f"Bearer {w.tokens[token]}"})
        w.used = lambda meter="jobs": int(client.get_item(TableName="bookmark-limits", Key={"tenant_id": {"S": w.alice_id}, "meter": {"S": meter}})
                                          .get("Item", {}).get("hour_used", {"N": "0"})["N"])
        yield w
        server.shutdown()
        server.server_close()


def marks(n, prefix="https://a.example/"):
    return {"bookmarks": [{"url": f"{prefix}{i}", "title": "t", "folder": "f"} for i in range(n)]}


def test_every_address_is_a_unit_and_the_hour_runs_out_with_a_429(world):
    assert world.post("/bookmarks", marks(3)).status_code == 202
    assert world.used() == 3
    refused = world.post("/bookmarks", marks(3))
    assert refused.status_code == 429 and refused.headers["Retry-After"] == "3600"
    assert refused.json()["error"].startswith("You have reached your hourly limit") and refused.json()["retry_after"] == 3_600
    assert world.queued == [3] and world.used() == 3  # the refused request queued nothing and charged nothing
    assert world.post("/bookmarks", marks(2)).status_code == 202  # exactly the limit
    assert world.post("/bookmarks", marks(1)).status_code == 429
    assert world.post("/bookmarks", marks(1), token="bob").status_code == 202  # another account


def test_removals_share_the_jobs_budget(world):
    assert world.post("/bookmarks/remove", {"urls": ["https://a.example/1", "https://a.example/2", "https://a.example/3"]}).status_code == 202
    assert world.post("/bookmarks", marks(3)).status_code == 429
    assert world.post("/bookmarks", marks(2)).status_code == 202


def test_addresses_the_queue_did_not_take_are_given_back(world):
    body = {"bookmarks": [{"url": "https://dup.example/1", "title": "t", "folder": "f"}, {"url": "https://a.example/2", "title": "t", "folder": "f"}]}
    assert world.post("/bookmarks", body).json()["queued"] == 1
    assert world.used() == 1


def test_a_refused_or_failed_request_costs_nothing(world):
    assert world.post("/bookmarks", {"bookmarks": "no"}).status_code == 400 and world.used() == 0
    assert world.post("/bookmarks", marks(101)).status_code == 400 and world.used() == 0  # too long: 400 as before, not a 429
    world.fail = RuntimeError("queue down")
    assert world.post("/bookmarks", marks(2)).status_code == 500 and world.used() == 0
    world.fail = None
    assert world.post("/bookmarks", marks(5)).status_code == 202


def test_uploads_count_one_unit_each_and_a_refused_file_is_not_counted(world):
    for _ in range(2):
        assert world.post("/upload", content=b"%PDF-1.4 x").status_code == 201
    refused = world.post("/upload", content=b"%PDF-1.4 x")
    assert refused.status_code == 429 and refused.headers["Retry-After"] == "3600" and world.staged == [10, 10]
    assert world.used("uploads") == 2


def test_a_file_the_server_does_not_take_gives_its_unit_back(world):
    world.fail = staging.UploadRefused("not a PDF")
    assert world.post("/upload", content=b"x").status_code == 400 and world.used("uploads") == 0
    world.fail = FilesLimit("200 files at most")
    assert world.post("/upload", content=b"x").status_code == 409 and world.used("uploads") == 0
    world.fail = RuntimeError("s3 down")
    assert world.post("/upload", content=b"x").status_code == 500 and world.used("uploads") == 0
    world.fail = None
    assert world.post("/upload", content=b"%PDF-1.4 x").status_code == 201 and world.used("uploads") == 1


def test_a_failing_limits_table_lets_everything_through(world):
    world.client.delete_table(TableName="bookmark-limits")
    assert world.post("/bookmarks", marks(3)).status_code == 202
    assert world.post("/upload", content=b"%PDF-1.4 x").status_code == 201
