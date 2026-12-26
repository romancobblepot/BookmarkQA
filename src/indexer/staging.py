"""Step A of the ingestion pipeline (crawler_architecture.md 11.94): a file with no public URL is put in S3, to wait for a worker.

Pages that have a URL never come here: their job (tenant, url, title, folder, dates) goes straight to the queue and the crawler worker
fetches the page. Only PDFs are accepted, judged by their first bytes and not by a name, and at most UPLOAD_MAX_BYTES (25 MB, user,
2026-12-18). The tenant comes from the caller's token (indexer.ingest_service), never from the upload, and decides the key:

    staging/{tenant_id}/{random id}.pdf

The bucket is private, the object is encrypted (SSE-S3), and nothing of the file's own name or contents goes into the key or metadata. The name goes (as text) into
the file's row in `bookmark-files` (indexer.files, 11.200) when that store is set: the row is written first, so that a worker always finds it, and is deleted again if the
file cannot be stored; a tenant that already has the most files (FilesLimit) is refused before anything is stored.
The credentials are the ones AWS gives the running service (its task role); this module looks for none.

Run nothing here directly; `indexer.ingest_service` calls `make_staging()` and serves it at POST /upload.
"""

import uuid
from collections.abc import Callable

from indexer.config import STAGING_BUCKET, STAGING_PREFIX, STAGING_REGION, UPLOAD_MAX_BYTES
from indexer.tenants import TENANT_ID

PDF_START = b"%PDF-"


class UploadRefused(ValueError):
    """The upload is not acceptable; the message is meant for the person who sent it."""


class Staging:
    def __init__(self, client, bucket: str, max_bytes: int = UPLOAD_MAX_BYTES, files=None) -> None:
        self.client, self.bucket, self.max_bytes, self.files = client, bucket, max_bytes, files  # `files`: an indexer.files.FileStore, or None

    def key(self, tenant_id: str, file_id: str) -> str:
        if not TENANT_ID.fullmatch(tenant_id):
            raise ValueError("not a tenant id")
        return f"{STAGING_PREFIX}/{tenant_id}/{file_id}.pdf"

    def __call__(self, tenant_id: str, data: bytes, name: str = "") -> str:
        """Store one PDF for a tenant and return its random id. `name` is the file's own name (for the row only)."""
        if len(data) > self.max_bytes:
            raise UploadRefused(f"the file is larger than {self.max_bytes // (1024 * 1024)} MB")
        if not data.startswith(PDF_START):
            raise UploadRefused("only PDF files are accepted")
        file_id = uuid.uuid4().hex
        key = self.key(tenant_id, file_id)
        if self.files is not None:
            self.files.register(tenant_id, file_id, name, len(data))  # raises FilesLimit; a row that cannot be written fails the upload
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType="application/pdf", ServerSideEncryption="AES256")
        except BaseException:
            if self.files is not None:
                try:
                    self.files.delete(tenant_id, file_id)  # no file was stored: no row either
                except Exception:
                    pass
            raise
        return file_id


def make_staging(files=None) -> Callable[..., str] | None:
    """The uploader for the bucket named in INDEXER_STAGING_BUCKET; None without it (the service then has no /upload). `files` is the FileStore, if any."""
    if not STAGING_BUCKET:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("s3", region_name=STAGING_REGION,
                          config=Config(connect_timeout=5, read_timeout=60, retries={"max_attempts": 3, "mode": "standard"}))
    return Staging(client, STAGING_BUCKET, files=files)
