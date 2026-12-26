"""Extract content from a response and name the outcome of a URL."""

import json
import re
from copy import deepcopy
from pathlib import Path
from dataclasses import dataclass, field
from io import BytesIO
from urllib.parse import unquote, urlsplit

import httpx
import trafilatura
from curl_cffi.requests.exceptions import Timeout as CurlTimeout
from playwright.async_api import TimeoutError as PlaywrightTimeout
from pypdf import PdfReader

from crawler import github

MIN_WORDS = 100
MAX_PDF_PAGES = 50
# Local list of URL patterns for pages with no article: carts, searches, apps.
NON_ARTICLE = Path("non_article.txt")
# Short text that stands in for content rather than being it.
PLACEHOLDER = re.compile(
    r"javascript is (required|disabled)|(enable|requires) javascript|if you are not redirected|uses cookies|cookie preferences"
    r"|^\W*l\s*o\s*a\s*d\s*i\s*n\s*g\b|^\W*(\u00a9|copyright\b)",
    re.I,
)
SIGN_IN_PROMPT = re.compile(
    r"you are not logged in|please log ?in|sign in or register|(sign|log) ?in to (continue|view|keep)"
    r"|create (your|an) account to unlock",
    re.I,
)
# `<main>` is only trusted over the extractor when it is clearly an article or list.
MAIN_FALLBACK_WORDS = 500
# Short pages that say they have nothing to show.
GONE_TEXT = re.compile(r"form is missing|job is (now unavailable|no longer available)", re.I)
ERROR_TEXT = re.compile(r"site is temporarily unavailable|unknown error", re.I)
# A title that is, or has a part that is, just "Log in" or "Sign in".
LOGIN_TITLE = re.compile(r"(^|[-|·:–—•]\s*)(log ?in|sign ?in)\s*($|[-|·:–—•])", re.I)
BOT_TEXT = (
    r"verify (that )?(you.?re|you are) (not a robot|human)|performing security verification"
    r"|checking your browser|click the button below to continue shopping"
)
COOKIE_NOTICE = re.compile(
    r"onetrust|ot-sdk|cookiebot|(cookie|consent|gdpr)[-_]?(banner|notice|consent|modal|popup|bar|dialog|law)",
    re.I,
)
BOT_CHECK = re.compile(
    r"just a moment|attention required|are you (a )?(robot|human)|verif(y|ying) (you|that you)"
    r"|access denied|client challenge|security check|captcha",
    re.I,
)
NOT_FOUND = re.compile(r"\b404\b|not found|page (does not|doesn't) exist", re.I)
SIGN_IN_PATH = re.compile(r"(^|/)(login|log-in|signin|sign-in|sign_in|authwall|servicelogin)(/|\.|$)", re.I)
SIGN_IN_HOSTS = {"accounts.google.com", "login.microsoftonline.com"}
JSON_LD = re.compile(rb"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)
DNS_FAILURE = (
    "nodename nor servname", "name or service not known", "no address associated",
    "could not resolve host", "err_name_not_resolved",
)
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
YOUTUBE_GENERIC = (
    "Enjoy the videos and music you love",
    "Enjoy the videos and music that you love",
    "Share your videos with friends",
)


@dataclass(frozen=True)
class Content:
    title: str = ""
    text: str = ""
    description: str = ""
    tree: object = field(default=None, compare=False, repr=False)  # the parsed page, only when `extract(keep_tree=True)` was asked for


def _meta(tree, *names: str) -> str:
    for name in names:
        for value in tree.xpath("//meta[@property=$n or @name=$n]/@content", n=name):
            if value.strip():
                return value.strip()
    return ""


def _notebook_text(text: str) -> str:
    try:
        cells = json.loads(text)["cells"]
        return "\n\n".join("".join(cell.get("source", "")) for cell in cells)
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""


def _github_text(tree, url: str) -> str | None:
    """The README, rendered file or profile only; None to use the general extractor."""
    articles = tree.xpath("//article[contains(concat(' ', @class, ' '), ' markdown-body ')]")
    pinned = tree.xpath("//*[contains(@class, 'pinned-item-list-item-content')]")  # profiles
    blocks = [*articles[:1], *pinned]
    if blocks:
        return " ".join(" ".join(part for block in blocks for part in block.itertext()).split())
    # Without it, a repository or file page is all menus.
    return "" if github.is_repo_root(url) or github.is_file(url) else None


def _main_text(tree) -> str:
    mains = tree.xpath("//main|//*[@role='main']")
    if not mains:
        return ""
    main = deepcopy(mains[0])
    for element in main.xpath(".//nav|.//aside|.//header|.//footer|.//script|.//style"
                              "|.//noscript|.//svg|.//form|.//dialog|.//button"):
        element.drop_tree()
    return " ".join(" ".join(main.itertext()).split())


def _general_text(tree) -> str:
    """The extractor's text; wider passes only when it comes up short."""
    text = trafilatura.extract(deepcopy(tree)) or ""
    if len(text.split()) >= MIN_WORDS:
        return text
    wider = trafilatura.extract(deepcopy(tree), favor_recall=True) or ""
    if len(wider.split()) >= MIN_WORDS:
        return wider
    main = _main_text(tree)
    return main if len(main.split()) >= MAIN_FALLBACK_WORDS else text


def _pdf(body: bytes, url: str) -> Content:
    try:
        reader = PdfReader(BytesIO(body))
        text = "\n".join(page.extract_text() or "" for page in reader.pages[:MAX_PDF_PAGES])
        title = (reader.metadata.title if reader.metadata else None) or ""
    except Exception:  # a malformed PDF is a page without text
        return Content()
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    return Content(title=str(title).strip() or name, text=text.strip())


def _drop_cookie_notices(tree) -> None:
    for element in tree.xpath("//*[@id or @class]"):
        # Page-level containers often carry a class such as "cookie-consent-open".
        if element.tag in ("html", "body", "main", "article") or element.xpath(".//main|.//article|.//h1"):
            continue
        if COOKIE_NOTICE.search(f"{element.get('id', '')} {element.get('class', '')}"):
            element.drop_tree()


def extract(body: bytes, content_type: str, url: str = "", keep_tree: bool = False) -> Content:
    """Return title, main text and description; empty for unsupported types.

    With `keep_tree` an HTML page's parsed tree (cookie notices already dropped) comes back in `Content.tree`, so that the worker's
    converter need not parse the page again. Not for GitHub pages: their README is cut out of the page before it is parsed.

    A YouTube page's text is its description: the page body is only boilerplate.
    """
    if body.startswith(b"%PDF"):
        return _pdf(body, url)
    if content_type.startswith("text/") and "html" not in content_type:
        text = body.decode("utf-8", errors="replace")
        if urlsplit(url).path.endswith(".ipynb"):
            text = _notebook_text(text)
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        title = "/".join(github.parts(url)) or first_line[:200]
        return Content(title=title, text=text)
    if content_type and "html" not in content_type:
        return Content()
    tree = trafilatura.load_html(body) if body else None
    if tree is None:
        return Content()
    title = _meta(tree, "og:title") or (tree.findtext(".//title") or "").strip()
    description = _meta(tree, "og:description", "description")
    _drop_cookie_notices(tree)
    if urlsplit(url).hostname in YOUTUBE_HOSTS:
        text = "" if description.startswith(YOUTUBE_GENERIC) else description
    else:
        text = _github_text(tree, url) if urlsplit(url).hostname in github.HOSTS else None
        if text is None:
            text = _general_text(tree)
    return Content(title, text, description, tree if keep_tree and urlsplit(url).hostname not in github.HOSTS else None)


def _is_sign_in(url: str) -> bool:
    parts = urlsplit(url)
    return parts.hostname in SIGN_IN_HOSTS or bool(SIGN_IN_PATH.search(parts.path))


def _paywalled(body: bytes) -> bool:
    """Whether the page itself, not something it lists, is marked as not free."""
    for block in JSON_LD.findall(body):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict):
            data = data.get("@graph", [data])
        for node in data if isinstance(data, list) else []:
            if isinstance(node, dict) and str(node.get("isAccessibleForFree")).lower() == "false":
                return True
    return False


def _site(url: str) -> str:
    return ".".join((urlsplit(url).hostname or "").split(".")[-2:])


def non_article_patterns(source: Path = NON_ARTICLE) -> list[str]:
    lines = source.read_text(encoding="utf-8").splitlines() if source.exists() else []
    return [line for line in lines if line.strip() and not line.startswith("#")]


def is_article(url: str, patterns: list[str]) -> bool:
    return not any(re.search(pattern, url) for pattern in patterns)


def has_own_text(content: Content) -> bool:
    """Whether a short page gave real text, not a placeholder."""
    return bool(content.title and content.text) and not PLACEHOLDER.search(content.text)


def classify(url: str, status: int, final_url: str, body: bytes, content: Content) -> str:
    """Name the outcome of a URL that returned a response."""
    if status in (404, 410):
        return "dead"
    if status in (401, 402):
        return "login_required"
    if status in (403, 429, 999):
        return "blocked"
    if status >= 400:
        return "error"
    if _is_sign_in(final_url) and not _is_sign_in(url):
        return "login_required"
    if _paywalled(body):
        return "login_required"
    if urlsplit(url).hostname not in github.HOSTS and LOGIN_TITLE.search(content.title):
        return "login_required"
    short = len(content.text.split()) < MIN_WORDS
    # GitHub titles carry repository descriptions, and its status codes are reliable.
    guess_from_title = short and urlsplit(url).hostname not in github.HOSTS
    if guess_from_title and (
        BOT_CHECK.search(content.title) or re.search(BOT_TEXT, content.text, re.I)
    ):
        return "blocked"
    screen = f"{content.title} {content.text}"
    if guess_from_title and SIGN_IN_PROMPT.search(content.text):
        return "login_required"
    if guess_from_title and (NOT_FOUND.search(content.title) or GONE_TEXT.search(screen)):
        return "dead"
    if guess_from_title and ERROR_TEXT.search(screen):
        return "error"
    if not content.title and not content.text and _site(final_url) != _site(url):
        return "error"  # redirected to another site that shows nothing
    if urlsplit(url).hostname in YOUTUBE_HOSTS:
        return "success" if content.text else "thin"
    return "thin" if short or not content.title else "success"


def classify_error(error: Exception) -> str:
    """Name the outcome of a URL that returned no response."""
    if isinstance(error, (TimeoutError, httpx.TimeoutException, CurlTimeout, PlaywrightTimeout)):
        return "timeout"
    if any(marker in str(error).lower() for marker in DNS_FAILURE):
        return "dead"
    return "error"
