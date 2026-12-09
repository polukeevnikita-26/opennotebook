import re
from time import monotonic
from urllib.parse import urlsplit

from lxml import etree
from trafilatura import bare_extraction
from trafilatura.settings import use_config
from trafilatura.utils import load_html

from open_notebook.models.research import SegmentLocation
from open_notebook.sources.base import BaseSourceExtractor, ExtractedSource, SourceError, SourceInput
from open_notebook.sources.network import PublicWebFetcher, WebResponse, canonical_url

_PAYWALL = re.compile(r'"isAccessibleForFree"\s*:\s*(false\b|"false"|0\b)', re.I)
_GATE = re.compile(r"subscribe to continue reading|sign in to continue reading|enable cookies to continue|verify (?:that )?you are human", re.I)
_JS = re.compile(r"enable javascript|javascript (?:is )?required|requires javascript", re.I)
_ATTRS = {"content-type", "content-security-policy", "x-content-type-options", "referrer-policy"}


def _block_text(element) -> str:
    return " ".join("".join(element.itertext()).split())


def _check_access(response: WebResponse) -> None:
    if response.status in {401, 402, 403, 407, 429, 451}:
        raise SourceError("access_restricted", f"The page returned HTTP {response.status}.", {"http_status": response.status})
    if not 200 <= response.status < 300:
        raise SourceError("web_http_error", f"The page returned HTTP {response.status}.", {"http_status": response.status})
    mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if mime and mime not in {"text/html", "application/xhtml+xml"}:
        raise SourceError("invalid_web_content", "The URL must point to an HTML page.")


def _article(data, url, *, rendered=False):
    tree = load_html(data)
    if tree is None:
        raise SourceError("empty_web_page", "The URL returned no readable HTML.")
    structured = tree.xpath('//script[@type="application/ld+json"]/text()')
    gate_text = " ".join(
        tree.xpath("//body//text()[not(ancestor::script or ancestor::style or ancestor::noscript)]")
    )
    if any(_PAYWALL.search(item) for item in structured) or _GATE.search(gate_text):
        raise SourceError("access_restricted", "The page indicates a paywall, login, or verification requirement.")
    js_signal = not rendered and bool(
        _JS.search(" ".join(tree.xpath("//noscript//text()")) + " " + gate_text[:4000])
        or (
            tree.xpath("//script[@src] | //script[@type='module']")
            and tree.xpath("//*[@id='root' or @id='app' or @id='__next' or @id='__nuxt'][not(normalize-space())]")
        )
    )
    config = use_config()
    config["DEFAULT"]["MIN_EXTRACTED_SIZE"] = "35"
    output = bare_extraction(
        tree, url=url, output_format="xml", with_metadata=True, include_comments=False,
        include_tables=True, include_formatting=True,
        prune_xpath="//header | //nav | //aside | //footer | //noscript | //*[@role='navigation' or @role='banner']",
        config=config,
    )
    if js_signal and (output is None or len(gate_text.strip()) < 220 or _JS.search(output.text or "")):
        raise SourceError("javascript_required", "The public page requires JavaScript to expose its article.")
    if output is None or output.body is None:
        raise SourceError("empty_web_page", "No article content could be extracted.")
    return tree, output


def _content_blocks(body):
    segments = []
    tables = []
    section = None

    def add(text, element, **details):
        if text:
            segments.append(SegmentLocation(
                text=text, section_title=section,
                metadata={"kind": element.tag, "block_index": len(segments), **details},
            ))

    def walk(element, list_level=0):
        nonlocal section
        if element.tag == "head":
            text = _block_text(element)
            if text:
                section = text
                rend = element.get("rend", "")
                level = int(rend[1:]) if re.fullmatch(r"h[1-6]", rend) else None
                add(text, element, heading_level=level)
        elif element.tag == "table":
            rows = [[_block_text(cell) for cell in row] for row in element.findall("row")]
            table = {"section_title": section, "rows": rows, "table_index": len(tables)}
            tables.append(table)
            for index, row in enumerate(rows, 1):
                add(" | ".join(row), element, table_index=table["table_index"], row=index)
        elif element.tag == "item":
            text = " ".join("".join(element.xpath("./text() | ./*[not(self::list)]//text()")).split())
            add(text, element, list_level=list_level)
            for child in element.findall("list"):
                walk(child, list_level + 1)
        elif element.tag in {"p", "quote", "code", "ab"}:
            add(_block_text(element), element)
        else:
            for child in element:
                walk(child, list_level)

    walk(body)
    return segments, tables


class WebExtractor(BaseSourceExtractor):
    source_type = "web"
    accepts_url = True

    def __init__(
        self, *, browser: bool = False, chromium_executable: str | None = None,
        fetcher: PublicWebFetcher | None = None,
    ):
        self.browser = browser
        self.chromium_executable = chromium_executable
        self.fetcher = fetcher or PublicWebFetcher()

    def validate(self, source: SourceInput) -> None:
        canonical_url(source.url or "")

    def extract(self, source: SourceInput) -> ExtractedSource:
        response = self.fetcher.fetch(source.url)
        _check_access(response)
        method = "trafilatura"
        try:
            tree, article = _article(response.body, response.url)
        except SourceError as exc:
            if exc.code != "javascript_required" or not self.browser:
                raise
            rendered = self._render(response)
            tree, article = _article(rendered, response.url, rendered=True)
            method = "playwright+trafilatura"
        segments, tables = _content_blocks(article.body)
        if not segments:
            raise SourceError("empty_web_page", "No article text or tables were extracted.")
        return ExtractedSource(
            method,
            {"html": etree.tostring(tree, method="html", encoding="unicode"),
             "article_xml": etree.tostring(article.body, encoding="unicode")},
            segments, title=article.title, author=article.author, published_at=article.date,
            language=tree.get("lang") or article.language,
            metadata={"final_url": response.url, "sitename": article.sitename, "description": article.description},
            tables=tables,
        )

    def _render(self, initial: WebResponse) -> str:
        try:
            from playwright.sync_api import Error as BrowserError, sync_playwright
        except ImportError as exc:
            raise SourceError("missing_dependency", "Install the browser extra and Playwright Chromium.") from exc

        scheme, netloc = urlsplit(initial.url)[:2]
        deadline = monotonic() + 16
        remaining_bytes = 12 * 1024**2
        requests_left = 48

        def route_request(route):
            nonlocal remaining_bytes, requests_left
            if (route.request.method != "GET" or requests_left <= 0 or remaining_bytes <= 0
                    or deadline <= monotonic()):
                route.abort()
                return
            requests_left -= 1
            try:
                url = canonical_url(route.request.url)
                if urlsplit(url)[:2] != (scheme, netloc) or (route.request.is_navigation_request() and url != initial.url):
                    route.abort()
                    return
                response = initial if url == initial.url else self.fetcher.fetch(
                    url, max_bytes=min(2 * 1024**2, remaining_bytes),
                    seconds=min(4, deadline - monotonic()), same_origin=(scheme, netloc),
                )
                remaining_bytes -= len(response.body)
                headers = {key: value for key, value in response.headers.items() if key in _ATTRS}
                route.fulfill(status=response.status, headers=headers, body=response.body)
            except SourceError:
                route.abort()

        try:
            with sync_playwright() as driver:
                # The browser has no direct route to origins. Only the pinned fetcher fulfills HTTP requests.
                browser = driver.chromium.launch(
                    executable_path=self.chromium_executable,
                    chromium_sandbox=True,
                    proxy={"server": "http://127.0.0.1:1", "bypass": "<-loopback>"},
                    args=[
                        "--disable-quic", "--dns-prefetch-disable",
                        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    ],
                )
                try:
                    context = browser.new_context(service_workers="block", accept_downloads=False)
                    context.route("**/*", route_request)
                    context.route_web_socket("**/*", lambda connection: connection.close())
                    page = context.new_page()
                    page.goto(initial.url, wait_until="domcontentloaded", timeout=12_000)
                    page.wait_for_timeout(900)
                    html = page.content()
                    if len(html.encode()) > 5 * 1024**2:
                        raise SourceError("response_too_large", "The rendered HTML exceeds the download limit.")
                    return html
                finally:
                    browser.close()
        except BrowserError as exc:
            code = "missing_dependency" if "Executable doesn't exist" in str(exc) else "browser_failed"
            hint = "Install Playwright Chromium with python -m playwright install chromium."
            if code != "missing_dependency":
                hint = "Check that Chromium can start and its OS sandbox is available."
            raise SourceError(code, f"Chromium could not render the public page. {hint}") from exc
