import os
from types import SimpleNamespace

import pytest

from open_notebook.sources.base import SourceInput
from open_notebook.sources.network import WebResponse
from open_notebook.sources.web import WebExtractor

CHROMIUM = os.environ.get("OPEN_NOTEBOOK_CHROMIUM_BIN")


@pytest.mark.skipif(not CHROMIUM, reason="Set OPEN_NOTEBOOK_CHROMIUM_BIN to exercise sandboxed Chromium")
def test_real_chromium_renders_javascript_with_same_origin_resources():
    url = "https://example.org/article"
    html = b"""<html><title>Rendered HTML</title><body><main id="root"></main>
<noscript>Enable JavaScript</noscript>
<script src="https://elsewhere.test/blocked.js"></script><script src="/app.js"></script>
</body></html>"""
    script = b"""document.querySelector('#root').innerHTML =
'<article><h1>Rendered article</h1><p>We observed different species along the coastline on a cloudy day. There were three individual herons and a crane in the wetland.</p></article>';"""
    requested = []

    def fixture_fetch(target, **options):
        requested.append(target)
        if target == url:
            return WebResponse(target, 200, {"content-type": "text/html"}, html)
        assert target == "https://example.org/app.js"
        assert options["same_origin"] == ("https", "example.org")
        return WebResponse(target, 200, {"content-type": "application/javascript"}, script)

    extractor = WebExtractor(browser=True, chromium_executable=CHROMIUM, fetcher=SimpleNamespace(fetch=fixture_fetch))
    result = extractor.extract(SourceInput(url=url))
    assert result.method == "playwright+trafilatura"
    assert "three individual herons" in " ".join(segment.text for segment in result.segments)
    assert requested == [url, "https://example.org/app.js"]
