"""The extension release files (11.293): the Chrome zip the site serves must be the current extension/src, packing is repeatable, the headers file serves the
Firefox files as add-on files, and (once the signed Firefox file exists) updates.json must describe exactly that file."""
import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("extension_package", REPO / "extension" / "package.py")
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


def manifest():
    return json.loads((REPO / "extension" / "src" / "manifest.json").read_text())


def test_the_chrome_zip_on_the_site_is_the_current_extension(tmp_path):
    served = REPO / "webapp" / "chrome" / "bookmarkqa-chrome.zip"
    assert served.exists(), "run: python3 extension/package.py chrome"
    fresh = package.pack(tmp_path / "fresh.zip")
    with zipfile.ZipFile(served) as old, zipfile.ZipFile(fresh) as new:
        assert old.namelist() == new.namelist()
        stale = [name for name in new.namelist() if old.read(name) != new.read(name)]
    assert not stale, f"the zip is out of date for {stale}: run python3 extension/package.py chrome"


def test_packing_is_repeatable_and_holds_the_manifest_at_the_top(tmp_path):
    first, second = package.pack(tmp_path / "a.zip"), package.pack(tmp_path / "b.zip")
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert "manifest.json" in names and "background.js" in names and "popup.html" in names
        assert not any(name.startswith((".", "__")) or "/." in name or "__pycache__" in name for name in names)


def test_the_upload_zip_for_mozilla_is_named_after_the_version(tmp_path):
    made = package.pack(tmp_path / f"bookmarkqa-{package.version()}.zip")
    assert made.name == f"bookmarkqa-{manifest()['version']}.zip"


def test_the_site_serves_the_firefox_files_as_add_on_files():
    rules = (REPO / "webapp" / "_headers").read_text()
    assert "/firefox/*.xpi\n  Content-Type: application/x-xpinstall" in rules
    assert "/firefox/updates.json\n  Content-Type: application/json" in rules


def test_updates_json_describes_exactly_the_signed_file_when_there_is_one():
    updates = REPO / "webapp" / "firefox" / "updates.json"
    signed = REPO / "webapp" / "firefox" / "bookmarkqa.xpi"
    if not updates.exists() and not signed.exists():
        pytest.skip("no signed Firefox file yet (docs/extension_release.md)")
    assert updates.exists() and signed.exists(), "updates.json and bookmarkqa.xpi go together"
    entry = json.loads(updates.read_text())["addons"]["bookmarkqa@bookmarkqa.com"]["updates"][-1]
    assert entry["version"] == manifest()["version"]
    assert entry["update_link"] == "https://www.bookmarkqa.com/firefox/bookmarkqa.xpi"
    assert entry["update_hash"] == "sha256:" + hashlib.sha256(signed.read_bytes()).hexdigest()
    assert manifest()["browser_specific_settings"]["gecko"]["update_url"] == "https://www.bookmarkqa.com/firefox/updates.json"


def fake_xpi(path, *, signed=True, version=None, add_on_id="bookmarkqa@bookmarkqa.com"):
    inner = manifest()
    inner["version"] = version or inner["version"]
    inner["browser_specific_settings"]["gecko"]["id"] = add_on_id
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(inner))
        if signed:
            archive.writestr("META-INF/mozilla.rsa", b"signature")
    return path


def test_publishing_the_signed_firefox_file_writes_the_file_and_updates_json_with_its_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(package, "FIREFOX_DIR", tmp_path / "site-firefox")
    signed = fake_xpi(tmp_path / "from-mozilla.xpi")
    package.publish_firefox(signed)
    placed = (tmp_path / "site-firefox" / "bookmarkqa.xpi").read_bytes()
    assert placed == signed.read_bytes()
    updates = json.loads((tmp_path / "site-firefox" / "updates.json").read_text())
    assert updates == {"addons": {"bookmarkqa@bookmarkqa.com": {"updates": [{
        "version": manifest()["version"], "update_link": "https://www.bookmarkqa.com/firefox/bookmarkqa.xpi", "update_hash": "sha256:" + hashlib.sha256(placed).hexdigest()}]}}}


def test_publishing_refuses_an_unsigned_file_an_old_version_and_another_add_on(tmp_path, monkeypatch):
    monkeypatch.setattr(package, "FIREFOX_DIR", tmp_path / "site-firefox")
    with pytest.raises(AssertionError, match="not signed"):
        package.publish_firefox(fake_xpi(tmp_path / "a.xpi", signed=False))
    with pytest.raises(AssertionError, match="pack and sign again"):
        package.publish_firefox(fake_xpi(tmp_path / "b.xpi", version="0.0.1"))
    with pytest.raises(AssertionError):
        package.publish_firefox(fake_xpi(tmp_path / "c.xpi", add_on_id="someone@else.example"))
    assert not (tmp_path / "site-firefox").exists()  # nothing was written


def test_the_chrome_web_store_zip_has_no_key_no_firefox_entries_and_no_localhost_addresses_but_is_otherwise_the_same(tmp_path):
    store = package.pack(tmp_path / "store.zip", package.store_manifest())
    plain = package.pack(tmp_path / "plain.zip")
    with zipfile.ZipFile(store) as a, zipfile.ZipFile(plain) as b:
        assert a.namelist() == b.namelist()
        inner = json.loads(a.read("manifest.json"))
        for name in a.namelist():
            if name != "manifest.json":
                assert a.read(name) == b.read(name), name
    assert "key" not in inner and "browser_specific_settings" not in inner and "scripts" not in inner["background"]
    assert inner["background"]["service_worker"] == manifest()["background"]["service_worker"]
    assert inner["host_permissions"] and all(origin.startswith("https://") for origin in inner["host_permissions"])
    assert inner["permissions"] == manifest()["permissions"]
    assert (inner["version"], inner["icons"], inner["description"]) == (manifest()["version"], manifest()["icons"], manifest()["description"])
