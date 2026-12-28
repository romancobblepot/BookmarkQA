"""Pack extension/src into the two zips a release needs (docs/extension_release.md).

    python3 extension/package.py chrome            -> webapp/chrome/bookmarkqa-chrome.zip  (the "Get the extension" popup links to it)
    python3 extension/package.py amo OUTPUT_DIR    -> OUTPUT_DIR/bookmarkqa-<version>.zip   (what you upload to addons.mozilla.org to get it signed)
    python3 extension/package.py firefox SIGNED    -> webapp/firefox/bookmarkqa.xpi + updates.json (SIGNED = the file Mozilla gives back)
    python3 extension/package.py store OUTPUT_DIR  -> OUTPUT_DIR/bookmarkqa-store-<version>.zip (what you upload to the Chrome Web Store: a manifest without the
                                                      pinned key, the Firefox-only entries and the localhost addresses, which only the developer settings use)

Both hold the same files from extension/src, at the top of the zip, with a fixed date and order, so packing the same source twice gives the same bytes.
"""
import hashlib
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "src"
CHROME_ZIP = ROOT.parent / "webapp" / "chrome" / "bookmarkqa-chrome.zip"
FIXED_DATE = (2026, 1, 1, 0, 0, 0)


def source_files():
    """The files that go into a zip: everything in src, no hidden files and no caches."""
    return sorted(path for path in SOURCE.rglob("*") if path.is_file() and not any(part.startswith((".", "__")) for part in path.relative_to(SOURCE).parts))


def version():
    return json.loads((SOURCE / "manifest.json").read_text())["version"]


def store_manifest():
    """The manifest for the Chrome Web Store: the store gives the extension its own key and ID, wants only the permissions the store build uses,
    and has no use for the Firefox entries."""
    manifest = json.loads((SOURCE / "manifest.json").read_text())
    for name in ("key", "browser_specific_settings"):
        manifest.pop(name, None)
    manifest["background"].pop("scripts", None)
    manifest["host_permissions"] = [origin for origin in manifest["host_permissions"] if origin.startswith("https://")]
    return json.dumps(manifest, indent=2) + "\n"


def pack(target, manifest=None):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in source_files():
            name = path.relative_to(SOURCE).as_posix()
            entry = zipfile.ZipInfo(name, FIXED_DATE)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, manifest.encode() if manifest is not None and name == "manifest.json" else path.read_bytes())
    return target


FIREFOX_DIR = ROOT.parent / "webapp" / "firefox"
FIREFOX_ID = "bookmarkqa@bookmarkqa.com"
SITE = "https://www.bookmarkqa.com"


def publish_firefox(signed):
    """Check the file Mozilla signed, put it on the site and write updates.json (the file installed copies ask about new versions)."""
    signed = Path(signed)
    with zipfile.ZipFile(signed) as archive:
        inner = json.loads(archive.read("manifest.json"))
        assert any(name.startswith("META-INF/") for name in archive.namelist()), "this file is not signed (no META-INF folder): upload the zip to Mozilla and download the signed file"
    assert inner["version"] == version(), f"the signed file is version {inner['version']} but extension/src is {version()}: pack and sign again"
    assert inner["browser_specific_settings"]["gecko"]["id"] == FIREFOX_ID
    FIREFOX_DIR.mkdir(parents=True, exist_ok=True)
    data = signed.read_bytes()
    (FIREFOX_DIR / "bookmarkqa.xpi").write_bytes(data)
    entry = {"version": version(), "update_link": f"{SITE}/firefox/bookmarkqa.xpi", "update_hash": "sha256:" + hashlib.sha256(data).hexdigest()}
    (FIREFOX_DIR / "updates.json").write_text(json.dumps({"addons": {FIREFOX_ID: {"updates": [entry]}}}, indent=2) + "\n")
    return FIREFOX_DIR


if __name__ == "__main__":
    kind = sys.argv[1] if len(sys.argv) > 1 else ""
    if kind == "chrome":
        print(pack(CHROME_ZIP))
    elif kind == "amo" and len(sys.argv) == 3:
        print(pack(Path(sys.argv[2]) / f"bookmarkqa-{version()}.zip"))
    elif kind == "store" and len(sys.argv) == 3:
        print(pack(Path(sys.argv[2]) / f"bookmarkqa-store-{version()}.zip", store_manifest()))
    elif kind == "firefox" and len(sys.argv) == 3:
        print(publish_firefox(sys.argv[2]))
    else:
        sys.exit(__doc__)
