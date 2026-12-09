"""The built SPA: index.html and the manifest revalidate on every load (so a Home Screen app picks up
a new release), hashed bundles and icons do not, and unknown /api paths stay JSON 404s."""
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import IMMUTABLE, HashedAssets, spa_response


def _client(static_dir):
    app = FastAPI()

    @app.get("/{full_path:path}")
    async def serve(full_path: str):
        return spa_response(static_dir, full_path)

    return TestClient(app)


def _static(tmp_path):
    (tmp_path / "index.html").write_text("<!doctype html><title>Tallied</title>")
    (tmp_path / "manifest.webmanifest").write_text('{"name": "Tallied"}')
    (tmp_path / "icon-192.png").write_bytes(b"\x89PNG")
    return tmp_path


def test_client_routes_get_index_html_that_revalidates(tmp_path):
    client = _client(_static(tmp_path))
    for path in ("/", "/spending", "/index.html"):
        res = client.get(path)
        assert res.status_code == 200
        assert "Tallied" in res.text
        assert res.headers["cache-control"] == "no-cache"


def test_manifest_revalidates_and_icons_do_not(tmp_path):
    client = _client(_static(tmp_path))
    assert client.get("/manifest.webmanifest").headers["cache-control"] == "no-cache"
    assert "cache-control" not in client.get("/icon-192.png").headers


def test_unknown_api_path_is_json_404(tmp_path):
    res = _client(_static(tmp_path)).get("/api/v2/nothing")
    assert res.status_code == 404
    assert res.json() == {"detail": "Not Found"}


def test_robots_txt_is_served_and_sitemap_is_404(tmp_path):
    static = _static(tmp_path)
    (static / "robots.txt").write_text("User-agent: *\nDisallow:\n")
    client = _client(static)
    res = client.get("/robots.txt")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain")
    assert res.text == "User-agent: *\nDisallow:\n"
    assert client.get("/sitemap.xml").status_code == 404


def test_the_real_robots_txt_allows_crawling_so_noindex_is_seen():
    robots = Path(__file__).parents[2] / "frontend" / "public" / "robots.txt"
    assert robots.read_text() == "User-agent: *\nDisallow:\n"


def test_every_response_is_noindex_outside_demo_mode(client):
    for path in ("/api/v1/health", "/api/v1/auth/config", "/api/v1/nothing"):
        assert client.get(path).headers["X-Robots-Tag"] == "noindex, nofollow", path


def test_index_html_asks_not_to_be_indexed():
    index = (Path(__file__).parents[2] / "frontend" / "index.html").read_text()
    assert '<meta name="robots" content="noindex, nofollow" />' in index


def test_hashed_assets_are_immutable_and_a_missing_chunk_is_not(tmp_path):
    (tmp_path / "index-abc123.js").write_text("export {}")
    app = FastAPI()
    app.mount("/assets", HashedAssets(directory=str(tmp_path)), name="assets")
    client = TestClient(app)
    res = client.get("/assets/index-abc123.js")
    assert res.status_code == 200
    assert res.headers["cache-control"] == IMMUTABLE == "public, max-age=31536000, immutable"
    again = client.get("/assets/index-abc123.js", headers={"If-None-Match": res.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["cache-control"] == IMMUTABLE
    gone = client.get("/assets/RetirementView-old.js")
    assert gone.status_code == 404
    assert "cache-control" not in gone.headers


def test_index_html_loads_no_unhashed_script_or_stylesheet():
    """Cloudflare gives .js/.css a 4-hour browser TTL: an unhashed one would outlive the HTML that names it.
    The only script is the Vite entry, which the build replaces with a hashed /assets file."""
    index = (Path(__file__).parents[2] / "frontend" / "index.html").read_text()
    refs = re.findall(r'<(?:script|link)\b[^>]*\b(?:src|href)="([^"]+)"', index)
    assert [r for r in refs if re.search(r"\.(js|css)(\?|$)", r)] == []
    assert re.findall(r'<script[^>]*src="([^"]+)"', index) == ["/src/main.ts"]


def test_path_outside_static_dir_falls_back_to_index(tmp_path):
    (tmp_path / "static").mkdir()
    static = _static(tmp_path / "static")
    (tmp_path / "secret.txt").write_text("nope")
    res = spa_response(static, "../secret.txt")
    assert str(res.path) == str(static.resolve() / "index.html")
    assert "nope" not in _client(static).get("/%2e%2e/secret.txt").text
