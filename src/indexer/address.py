"""The address of a page as the index stores it (crawler_architecture.md 11.202 build fix).

Only the standard library: the ingestion API's image has no `httpx` and works out the page key of a removal (indexer.page_status.page_key), so this must not import
anything that needs it. `indexer.pinecone_store.clean_url` is this function, re-exported.
"""
import urllib.parse

from indexer.config import TRACKING_PARAMS


def clean_url(url: str) -> str:
    """The url without tracking parameters (TRACKING_PARAMS); everything else is kept as it was written."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url

    def tracking(name: str) -> bool:
        return any(name.startswith(entry) if entry == "utm_" else name == entry for entry in TRACKING_PARAMS)

    kept = [pair for pair in parts.query.split("&") if not tracking(pair.partition("=")[0])]
    return urllib.parse.urlunsplit(parts._replace(query="&".join(kept)))
