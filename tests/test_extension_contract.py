"""The extension's hosted mode against the real ingestion API (crawler_architecture.md 11.168): the two cannot drift apart."""
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from indexer import jobs
from indexer.ingest_service import make_server

TENANT = "t_0123456789abcdef"
DRIVER = Path(__file__).resolve().parent.parent / "extension" / "tests" / "contract_driver.mjs"


class FakeSqs:
    def __init__(self):
        self.sent = []

    def send_message_batch(self, QueueUrl, Entries):
        self.sent += [json.loads(entry["MessageBody"]) for entry in Entries]
        return {}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_extension_and_the_ingestion_api_agree_on_every_request():
    sqs = FakeSqs()
    queue = jobs.Jobs(sqs, "q")
    server = make_server(None, queue, port=0, authenticate=lambda token: TENANT if token == "contract-token" else None, remove=queue.remove, cors_origins=())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = subprocess.run(["node", str(DRIVER)], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "API_URL": f"http://127.0.0.1:{server.server_address[1]}", "API_TOKEN": "contract-token"})
    finally:
        server.shutdown()
    assert done.returncode == 0, done.stderr[-800:]
    out = json.loads(done.stdout)
    first, second, third = out["results"]
    assert [first["added"], first["removed"], first.get("error"), first["refused"]] == [5, 0, None, 2]  # the two odd addresses are kept back by the extension, not refused by the API
    assert [second["added"], second["removed"], second.get("error")] == [1, 2, None]
    assert [third["added"], third["removed"], third["status"]] == [0, 0, "unchanged"]
    indexed = [m for m in sqs.sent if "url" in m]
    removed = [m["remove_url"] for m in sqs.sent if "remove_url" in m]
    assert sorted(m["url"] for m in indexed) == sorted([f"https://page{n}.example/article" for n in range(5)] + ["https://page9.example/new"])
    assert sorted(removed) == ["https://page3.example/article", "https://page4.example/article"]
    assert all(m["tenant_id"] == TENANT for m in sqs.sent) and all(set(m) == {"job_id", "tenant_id", "sent_ms", "url", "title", "folder", "date_added", "date_last_used"} for m in indexed)
    assert indexed[0]["folder"] == "Bookmarks bar/AI" and indexed[0]["date_added"].startswith("2023-11-14")
    assert sorted(out["sent"]) == sorted(["https://page0.example/article", "https://page1.example/article", "https://page2.example/article", "https://page9.example/new"])
