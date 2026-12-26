"""Puts the pages that Part B of the chat quality evals needs into the TEST tenant, and takes exactly those out again (11.204, 11.205).

`add`: reads data/eval/chat_b_pages_needed.txt (category, address, golden ids, held or MISSING), takes the chunks of the MISSING pages from the local index
(strategy B, the snapshot the goldens were made from, embeddings already computed: no embedding call) and upserts them into the test tenant's namespace on Pinecone.
It records the page addresses and chunk ids it added in data/eval/chat_b_added_pages.json. Pages the tenant already holds are not touched.
`remove`: deletes exactly the chunks recorded there (and only those), then the record.

WHAT LEAVES THIS MACHINE: the text, vectors and metadata of those pages go to Pinecone (approved, as for every indexed page). Nothing else. The real tenant is refused.

Run:  PYTHONPATH=src uv run python -m evals.chat_b_pages add|remove [--dry-run]
"""
import argparse
import json
import sys
import time
from pathlib import Path

from indexer.address import clean_url
from indexer.pinecone_store import PineconeStore, batches, load_records

ROOT = Path(__file__).resolve().parent.parent
NEEDED = ROOT / "data" / "eval" / "chat_b_pages_needed.txt"
ADDED = ROOT / "data" / "eval" / "chat_b_added_pages.json"
TEST_TENANT, REAL_TENANT = "t_bbbbbbbbbbbbbbbb", "t_aaaaaaaaaaaaaaaa"


def pages_in(store: PineconeStore) -> set[str]:
    """The addresses of the pages the tenant holds (a search for each page's first chunk, as GET /pages does)."""
    dimension = store.describe()["schema"]["fields"]["embedding"]["dimension"]
    found = store.search({"type": "dense_vector", "fields": ["embedding"], "values": [1.0] + [0.0] * (dimension - 1)}, 10000, ["url"], filter={"chunk_index": {"$eq": 0}})
    return {m["url"] for m in found if m.get("url")}


def wanted() -> list[str]:
    rows = [line.rstrip("\n").split("\t") for line in NEEDED.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [clean_url(row[1]) for row in rows if row[-1] == "MISSING"]


def add(store: PineconeStore, dry_run: bool) -> None:
    if ADDED.exists():
        raise SystemExit(f"{ADDED.name} exists: remove the pages added before (`remove`) first")
    held = pages_in(store)
    urls = {u for u in wanted() if u not in held}
    records = [r for r in load_records("B") if r["url"] in urls]
    found = {r["url"] for r in records}
    print(f"{len(urls)} pages to add, {len(found)} found in the local index with {len(records)} chunks; missing locally: {sorted(urls - found)}")
    if dry_run or not records:
        return
    ids = [r["_id"] for r in records]
    ADDED.write_text(json.dumps({"tenant": TEST_TENANT, "urls": sorted(found), "ids": ids}, indent=1), encoding="utf-8")  # first: so a stop half-way can still be undone
    sent = 0
    for part in batches(records):
        sent += store.upsert(part)
    print(f"upserted {sent} chunks; waiting until the pages can be seen")
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline:
        if found <= pages_in(store):
            print("all pages visible")
            return
        time.sleep(10)
    raise SystemExit("not all pages visible after 7 minutes (writes are indexed after the answer); look again later or run `remove`")


def remove(store: PineconeStore, dry_run: bool) -> None:
    record = json.loads(ADDED.read_text(encoding="utf-8"))
    assert record["tenant"] == TEST_TENANT
    print(f"{len(record['ids'])} chunks of {len(record['urls'])} pages to delete")
    if dry_run:
        return
    store.delete(record["ids"])
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline:
        if not set(record["urls"]) & pages_in(store):
            ADDED.unlink()
            print("deleted; the record is removed")
            return
        time.sleep(10)
    raise SystemExit("some pages still visible after 7 minutes; the record is kept: run `remove` again")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["add", "remove"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if TEST_TENANT == REAL_TENANT:
        sys.exit("the test tenant must not be the real one")
    store = PineconeStore().for_namespace(TEST_TENANT)
    (add if args.command == "add" else remove)(store, args.dry_run)


if __name__ == "__main__":
    main()
