"""HTTP cache header policy and missing static asset 404 handling for Host static/file routes."""

from __future__ import annotations

import json
import os

from fastapi.testclient import TestClient

from host import server as host_server
from host.app import Host, HostConfig
from host.files import PLATFORM_LOCALES
from host.secrets import MemorySecrets
from host.server import create_app


def _build_static_app(tmp_path):
    web_dist = tmp_path / "web_dist"
    (web_dist / "assets").mkdir(parents=True)
    (web_dist / "shared").mkdir(parents=True)
    (web_dist / "entries").mkdir(parents=True)
    (web_dist / "fonts").mkdir(parents=True)

    (web_dist / "index.html").write_text("<!doctype html><div id='root'>DIST-OK</div>", encoding="utf-8")
    (web_dist / "assets" / "index-D3xK9p1q.js").write_text("console.log('app');\n", encoding="utf-8")
    (web_dist / "assets" / "style-Ab12_cD3.css").write_text("body{color:#fff}\n", encoding="utf-8")
    (web_dist / "shared" / "0-a1b2c3d4.js").write_text("export default {};\n", encoding="utf-8")
    (web_dist / "shared" / "0.js").write_text("export default {};\n", encoding="utf-8")
    (web_dist / "shared" / "versions.json").write_text('{"react":"18.3.1"}', encoding="utf-8")
    (web_dist / "entries" / "market-Ck8_x9Q2.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "entries" / "agent-DZJ9s-v3.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "entries" / "demo.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "entries" / "agent.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "entries" / "my-mod.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "fonts" / "inter-latin-400-normal.woff2").write_bytes(b"wOF2")

    mod_dir = tmp_path / "modules" / "demo"
    (mod_dir / "frontend").mkdir(parents=True)
    (mod_dir / "public").mkdir(parents=True)
    (mod_dir / "frontend" / "app.js").write_text("export function activate() {}\n", encoding="utf-8")
    (mod_dir / "talyx.module.json").write_text(
        json.dumps(
            {
                "manifestVersion": 5,
                "id": "demo",
                "name": "Demo",
                "version": "1.0.0",
                "entries": {"frontend": "frontend/app.js"},
            }
        ),
        encoding="utf-8",
    )
    (mod_dir / "public" / "contract.json").write_text(
        json.dumps(
            {
                "contractVersion": "1",
                "module": "demo",
                "actions": {},
                "streams": {},
                "events": {},
                "extensionPoints": {},
                "settings": {},
                "$defs": {},
            }
        ),
        encoding="utf-8",
    )

    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            port=8019,
            ui_url="http://127.0.0.1:8019/",
            secrets_store=MemorySecrets(),
            web_dist=web_dist,
            only=set(),
        )
    )
    return create_app(host)


def test_static_cache_headers_and_missing_asset_404(tmp_path):
    app = _build_static_app(tmp_path)
    locale_path = next(iter(PLATFORM_LOCALES.values()))

    with TestClient(app, base_url="http://127.0.0.1:8019") as client:
        # index.html and SPA fallback routes: no-store
        for spa_url in ("/", "/index.html", "/design-system", "/workspace/ws-1"):
            resp = client.get(spa_url)
            assert resp.status_code == 200, spa_url
            assert "DIST-OK" in resp.text, spa_url
            assert resp.headers["cache-control"] == "no-store", spa_url

        # Content-hashed bundles: immutable 1-year cache
        for hashed_url in (
            "/assets/index-D3xK9p1q.js",
            "/assets/style-Ab12_cD3.css",
            "/shared/0-a1b2c3d4.js",
            "/entries/market-Ck8_x9Q2.js",
            "/entries/agent-DZJ9s-v3.js",
            "/entries/market-Ck8_x9Q2.js?v=20261218b",
        ):
            resp = client.get(hashed_url)
            assert resp.status_code == 200, hashed_url
            assert resp.headers["cache-control"] == "public, max-age=31536000, immutable", hashed_url

        # Unhashed static, font, platform, and module files: no-cache
        for unhashed_url in (
            "/fonts/inter-latin-400-normal.woff2",
            "/shared/0.js",
            "/shared/versions.json",
            "/entries/demo.js",
            "/entries/my-mod.js",
            "/entries/agent.js?v=20261218b",
            f"/api/platform/files/{locale_path}",
            "/api/modules/demo/files/v1/frontend/app.js",
        ):
            resp = client.get(unhashed_url)
            assert resp.status_code == 200, unhashed_url
            assert resp.headers["cache-control"] == "no-cache", unhashed_url

        # Missing static assets under asset prefixes or with file extensions: 404 + no-store (never HTML fallback)
        for missing_url in (
            "/assets/missing-12345678.js",
            "/assets/no-extension",
            "/entries/stale-12345678.js",
            "/shared/0-stale123.js",
            "/fonts/missing.woff2",
            "/favicon.ico",
            "/nested/missing.css",
        ):
            resp = client.get(missing_url)
            assert resp.status_code == 404, missing_url
            assert resp.headers["cache-control"] == "no-store", missing_url
            assert "text/html" not in resp.headers.get("content-type", ""), missing_url
            assert "DIST-OK" not in resp.text, missing_url

        head_missing = client.head("/assets/missing-12345678.js")
        assert head_missing.status_code == 404
        assert head_missing.headers["cache-control"] == "no-store"


def _modify_static_file(path, text):
    path.write_text(text, encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))


def test_conditional_requests_revalidate_static_module_and_locale_files(tmp_path, monkeypatch):
    app = _build_static_app(tmp_path)
    platform_dir = tmp_path / "platform"
    locale_rel = next(iter(PLATFORM_LOCALES.values()))
    locale_file = platform_dir / locale_rel
    locale_file.parent.mkdir(parents=True)
    locale_file.write_text('{"language":"zh-CN"}', encoding="utf-8")
    monkeypatch.setattr(host_server, "PLATFORM_DIRECTORY", platform_dir)

    targets = {
        "/entries/agent.js?v=20261218b": (
            tmp_path / "web_dist" / "entries" / "agent.js",
            "export function activate() { /* fixed entry v2 */ }\n",
        ),
        "/api/modules/demo/files/v1/frontend/app.js?digest=abc": (
            tmp_path / "modules" / "demo" / "frontend" / "app.js",
            "export function activate() { /* module file v2 */ }\n",
        ),
        f"/api/platform/files/{locale_rel}": (
            locale_file,
            '{"language":"zh-CN-v2"}',
        ),
    }
    validators = {}

    with TestClient(app, base_url="http://127.0.0.1:8019") as client:
        for url in targets:
            first = client.get(url)
            assert first.status_code == 200, url
            assert first.headers["cache-control"] == "no-cache", url
            etag = first.headers["etag"]
            last_modified = first.headers["last-modified"]
            validators[url] = (etag, last_modified, first.text)

            # Unchanged GET/HEAD: 304 with no body and revalidation headers preserved.
            for headers in (
                {"If-None-Match": etag},
                {"If-None-Match": f"W/{etag}"},
                {"If-None-Match": f'"other", {etag}'},
                {"If-Modified-Since": last_modified},
            ):
                revalidated = client.get(url, headers=headers)
                assert revalidated.status_code == 304, (url, headers)
                assert revalidated.content == b"", (url, headers)
                assert revalidated.headers["cache-control"] == "no-cache", (url, headers)
                assert revalidated.headers["etag"] == etag, (url, headers)
                assert revalidated.headers["last-modified"] == last_modified, (url, headers)

            # A stale validator still gets the full representation.
            stale = client.get(url, headers={"If-None-Match": '"stale"'})
            assert stale.status_code == 200, url
            assert stale.text == first.text, url
            # If-None-Match takes precedence over If-Modified-Since.
            precedence = client.get(url, headers={"If-None-Match": '"stale"', "If-Modified-Since": last_modified})
            assert precedence.status_code == 200, url

        fixed_etag = validators["/entries/agent.js?v=20261218b"][0]
        head = client.head("/entries/agent.js?v=20261218b", headers={"If-None-Match": fixed_etag})
        assert head.status_code == 304
        assert head.content == b""

        # A content change under the same fixed URL (even with the same query) is visible: 200 + new body/validator.
        for url, (path, new_text) in targets.items():
            old_etag, old_last_modified, old_text = validators[url]
            _modify_static_file(path, new_text)
            changed = client.get(url, headers={"If-None-Match": old_etag})
            assert changed.status_code == 200, url
            assert changed.text == new_text, url
            assert changed.headers["cache-control"] == "no-cache", url
            assert changed.headers["etag"] != old_etag, url
            changed_by_date = client.get(url, headers={"If-Modified-Since": old_last_modified})
            assert changed_by_date.status_code == 200, url
            assert changed_by_date.text == new_text, url
            assert changed_by_date.text != old_text, url

        # Hashed resources keep their long-lived immutable cache and also answer conditional requests.
        hashed_url = "/entries/market-Ck8_x9Q2.js"
        hashed = client.get(hashed_url)
        assert hashed.status_code == 200
        assert hashed.headers["cache-control"] == "public, max-age=31536000, immutable"
        revalidated_hash = client.get(hashed_url, headers={"If-None-Match": hashed.headers["etag"]})
        assert revalidated_hash.status_code == 304
        assert revalidated_hash.content == b""
        assert revalidated_hash.headers["cache-control"] == "public, max-age=31536000, immutable"
