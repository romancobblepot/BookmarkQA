"""Which browser the browser tests (test_e2e_chat_ui.py, test_e2e_files.py) run in: `E2E_BROWSER=firefox` or `webkit` (Playwright's build of Safari's engine),
and Chrome when it is not set. Install the others once with `uv run playwright install firefox webkit`."""
import os

NAME = os.environ.get("E2E_BROWSER", "chrome").lower()
assert NAME in ("chrome", "firefox", "webkit"), "E2E_BROWSER must be chrome, firefox or webkit"


def launch(playwright):
    if NAME == "firefox":
        return playwright.firefox.launch(headless=True)
    if NAME == "webkit":
        return playwright.webkit.launch(headless=True)
    return playwright.chromium.launch(channel="chrome", headless=True)


def desktop_options(width=1280, height=800, clipboard=False):
    """Context options for a desktop window; reading the clipboard can only be allowed in Chrome (the others have no such permission)."""
    options = {"viewport": {"width": width, "height": height}}
    if clipboard and NAME == "chrome":
        options["permissions"] = ["clipboard-read", "clipboard-write"]
    return options


def phone_options(width=390, height=800):
    """A phone-sized touch window; Firefox has no mobile emulation, so there it is a narrow touch window only."""
    options = {"viewport": {"width": width, "height": height}, "has_touch": True}
    if NAME != "firefox":
        options["is_mobile"] = True
    return options
