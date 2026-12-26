"""GitHub URLs: pages there are mostly menus, and files have a plain-text form."""

from urllib.parse import urlsplit

HOSTS = {"github.com", "www.github.com"}
NOT_OWNERS = {
    "about", "apps", "collections", "features", "login", "marketplace", "orgs",
    "search", "settings", "sponsors", "topics",
}
RAW = "https://raw.githubusercontent.com"


def parts(url: str) -> list[str]:
    split = urlsplit(url)
    return [p for p in split.path.split("/") if p] if split.hostname in HOSTS else []


def is_repo_root(url: str) -> bool:
    path = parts(url)
    return len(path) == 2 and path[0] not in NOT_OWNERS


def is_file(url: str) -> bool:
    path = parts(url)
    return len(path) >= 5 and path[2] == "blob"


def raw_url(url: str) -> str | None:
    """Return the plain-text address of a repository's README or of a file."""
    path = parts(url)
    if is_repo_root(url):
        return f"{RAW}/{path[0]}/{path[1].removesuffix('.git')}/HEAD/README.md"
    if is_file(url):
        return "/".join([RAW, *path[:2], *path[3:]])
    return None
