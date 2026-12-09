import socket
from types import SimpleNamespace

import pytest

from open_notebook.sources import network
from open_notebook.sources.base import SourceError, SourceInput
from open_notebook.sources.network import PublicWebFetcher, WebResponse, canonical_url
from open_notebook.sources.web import WebExtractor

ARTICLE = b"""<!doctype html>
<html lang="en"><head><title>Field notes</title>
<meta name="author" content="Alice Jones">
<meta property="article:published_time" content="2025-03-14T12:00:00Z">
</head><body><nav>Menu labels should not be extracted</nav>
<main><article><h1>Field notes</h1><p>We observed different species along the coastline on a cloudy day.
There were three individual herons. Our measurements were recorded at eight observations points.</p>
<h2>Counts</h2><p>The survey covered a full kilometre and all counts were independently reviewed.</p>
</article></main><footer>Footer links</footer></body></html>"""
URL = "https://example.org/article"


def response(data, status=200):
    return WebResponse(URL, status, {"content-type": "text/html"}, data)


def test_article_metadata_headings_and_navigation_removal():
    fetcher = SimpleNamespace(fetch=lambda _: response(ARTICLE))
    extractor = WebExtractor(fetcher=fetcher)
    result = extractor.extract(SourceInput(url=URL))
    assert result.title == "Field notes"
    assert result.author == "Alice Jones" and result.published_at == "2025-03-14"
    assert result.language == "en" and result.metadata["final_url"] == URL
    normalized = extractor.normalize(result)
    assert "Menu labels" not in normalized.text and "Footer links" not in normalized.text
    assert result.segments[-1].section_title == "Counts"
    assert result.segments[-2].metadata["heading_level"] == 2


def test_web_detects_js_and_uses_opt_in_rendering(monkeypatch):
    html = b'<html><head><title>Shell</title></head><body><div id="root"></div><noscript>Enable JavaScript</noscript></body></html>'
    source = SourceInput(url=URL)
    fetcher = SimpleNamespace(fetch=lambda _: response(html))
    with pytest.raises(SourceError) as caught:
        WebExtractor(fetcher=fetcher).extract(source)
    assert caught.value.code == "javascript_required"
    extractor = WebExtractor(fetcher=fetcher, browser=True)
    monkeypatch.setattr(extractor, "_render", lambda _: ARTICLE.decode())
    assert extractor.extract(source).method == "playwright+trafilatura"


@pytest.mark.parametrize("data,status", [
    (b"<html><body>Forbidden</body></html>", 403),
    (b'<html><script type="application/ld+json">{"isAccessibleForFree":false}</script><body>Article</body></html>', 200),
])
def test_web_never_renders_paywall_or_access_failure(data, status, monkeypatch):
    extractor = WebExtractor(browser=True, fetcher=SimpleNamespace(fetch=lambda _: response(data, status)))
    monkeypatch.setattr(extractor, "_render", lambda *_: pytest.fail("Rendered a restricted resource"))
    with pytest.raises(SourceError, match="HTTP 403|paywall"):
        extractor.extract(SourceInput(url=URL))


@pytest.mark.parametrize("url", [
    "https://127.0.0.1/", "http://169.254.169.254/", "https://[::1]/",
    "https://[64:ff9b::a00:1]/", "https://[::ffff:7f00:1]/", "https://localhost/",
    "https://public.example:8080/", "file:///etc/hosts", "http://user@example.com/",
    "https://public.example\\@127.0.0.1/",
])
def test_url_validation_blocks_unsafe_targets(url):
    with pytest.raises(SourceError):
        canonical_url(url)


def test_fetch_rejects_mixed_public_private_dns(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (None, None, None, None, ("93.184.216.34", 443)),
        (None, None, None, None, ("10.0.0.7", 443)),
    ])
    with pytest.raises(SourceError, match="DNS returned"):
        PublicWebFetcher().fetch(URL)


def test_fetch_pins_tls_and_revalidates_location_on_redirect(monkeypatch):
    calls = []

    class Response:
        status = 302
        headers = {"Location": "http://127.0.0.1/api/health"}

        def close(self):
            pass

    class Pool:
        def __init__(self, address, port, **kwargs):
            calls.append((address, port, kwargs["server_hostname"], kwargs["assert_hostname"]))

        def urlopen(self, method, path, **kwargs):
            assert (method, path, kwargs["headers"]["Host"]) == ("GET", "/article", "example.org")
            assert kwargs["redirect"] is False
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(network, "resolve_public", lambda *_: ["93.184.216.34"])
    monkeypatch.setattr(network, "HTTPSConnectionPool", Pool)
    with pytest.raises(SourceError, match="private network"):
        PublicWebFetcher().fetch(URL)
    assert calls == [("93.184.216.34", 443, "example.org", "example.org")]
