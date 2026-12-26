"""Tenants: who may query, and which part of the index is theirs.

A tenant has a random id (`t_` and 16 hex digits), which is also the name of its Pinecone namespace, and a random token. The registry
(data/tenants.json, readable only by the owner) keeps the SHA-256 of each token, never the token: the token is shown, or written to a
file, once, when the tenant is created. The query service gets the tenant id from the token and from nothing else. A file is enough
while this runs on one machine; a database replaces it at deployment.

Run: PYTHONPATH=src uv run python -m indexer.tenants create [--name NAME] [--token-file FILE]
     PYTHONPATH=src uv run python -m indexer.tenants list
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from indexer.config import TENANTS_FILE

TENANT_ID = re.compile(r"t_[0-9a-f]{16}")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def load(path: Path = TENANTS_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["tenants"] if path.exists() else {}


def _write_private(path: Path, text: str) -> None:
    """Replace `path` with `text` in one step, readable and writable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
        file.write(text)
    os.replace(temporary, path)


def create(name: str = "", path: Path = TENANTS_FILE) -> tuple[str, str]:
    """A new tenant: (tenant id, token). The token cannot be read back later."""
    tenants = load(path)
    tenant_id, token = f"t_{secrets.token_hex(8)}", secrets.token_urlsafe(32)
    tenants[_digest(token)] = {"tenant_id": tenant_id, "name": name, "created": datetime.date.today().isoformat()}
    _write_private(path, json.dumps({"tenants": tenants}, indent=1))
    return tenant_id, token


def resolve(token: str, path: Path = TENANTS_FILE) -> str | None:
    """The tenant id of this token, or None. The lookup is by the token's hash, so its timing tells nothing about real tokens."""
    entry = load(path).get(_digest(token)) if token else None
    return entry["tenant_id"] if entry else None


def exists(tenant_id: str, path: Path = TENANTS_FILE) -> bool:
    return any(entry["tenant_id"] == tenant_id for entry in load(path).values())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("create")
    make.add_argument("--name", default="")
    make.add_argument("--token-file", type=Path, help="write the token here (owner-only) instead of printing it")
    sub.add_parser("list")
    args = parser.parse_args()
    if args.command == "list":
        for entry in load().values():
            print(f"{entry['tenant_id']}  {entry['created']}  {entry['name']}")
        return
    if args.token_file and args.token_file.exists():
        raise SystemExit(f"{args.token_file} exists already; nothing was created")
    tenant_id, token = create(args.name)
    print(f"tenant {tenant_id} created")
    if args.token_file:
        _write_private(args.token_file, token + "\n")
        print(f"token written to {args.token_file}")
    else:
        print(f"token (shown only now): {token}")


if __name__ == "__main__":
    main()
