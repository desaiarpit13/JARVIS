"""Internet access controller: live web search, webpage reading, and browser URLs.

Uses only Python stdlib (``urllib.request``, ``html.parser``, ``webbrowser``)
with zero extra dependencies or API keys.
"""

from html.parser import HTMLParser
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import config
from core.windows.models import ActionResult, ActionStatus

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_DOMAIN_RE = re.compile(
    r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:[/?#].*)?$",
    re.IGNORECASE,
)


def _clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _unwrap_ddg_url(href: str) -> str:
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        qs = urllib.parse.parse_qs(parsed.query)
        target = qs.get("uddg", [""])[0]
        if target:
            return target
    return href


class _DDGHtmlParser(HTMLParser):
    """Minimal parser for DuckDuckGo HTML search results."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._in_title = False
        self._in_snippet = False
        self._cur_href = ""
        self._title_parts: list[str] = []
        self._snippet_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if tag == "a" and "result__a" in cls:
            self._in_title = True
            self._cur_href = _unwrap_ddg_url(attr_map.get("href") or "")
            self._title_parts = []
        elif tag in ("a", "div", "span") and "result__snippet" in cls:
            self._in_snippet = True
            self._snippet_parts = []

    def handle_endtag(self, tag: str) -> None:
        if self._in_title and tag == "a":
            self._in_title = False
            title = _clean_whitespace("".join(self._title_parts))
            if title and self._cur_href:
                self.results.append({
                    "title": title,
                    "url": self._cur_href,
                    "snippet": "",
                })
        elif self._in_snippet and tag in ("a", "div", "span"):
            self._in_snippet = False
            snippet = _clean_whitespace("".join(self._snippet_parts))
            if snippet and self.results and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = snippet

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_snippet:
            self._snippet_parts.append(data)


class _TextExtractor(HTMLParser):
    """Extracts visible text from HTML, skipping script/style/noscript tags."""

    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, _attrs) -> None:
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._skip == 0 and data.strip():
            self._parts.append(data.strip())

    def get_text(self) -> str:
        return _clean_whitespace(" ".join(self._parts))


def resolve_site_url(target: str, sites: dict[str, str] | None = None) -> str | None:
    """Resolve a spoken site alias, domain, or http(s) URL into a safe URL."""
    if not isinstance(target, str):
        return None
    raw = target.strip().strip("\"'")
    if not raw:
        return None
    site_map = sites if sites is not None else config.WEB_SITES
    low = re.sub(r"\s+", " ", raw.lower()).rstrip(".!?")
    if low in site_map:
        return site_map[low]
    if raw.lower().startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return raw
        return None
    if re.search(r"^[a-z][a-z0-9+.-]*:", raw, re.IGNORECASE):
        # Refuse non-http schemes like javascript:, file:, data:, cmd:.
        return None
    compact = low.replace(" dot ", ".").replace(" ", "")
    if _DOMAIN_RE.fullmatch(compact):
        return f"https://{compact}"
    return None


class WebController:
    """Live web search, page fetch, and safe browser navigation."""

    def __init__(self,
                 timeout_s: float = config.WEB_SEARCH_TIMEOUT_S,
                 max_results: int = config.WEB_MAX_RESULTS,
                 sites: dict[str, str] | None = None,
                 opener=None,
                 browser_opener=None) -> None:
        self.timeout_s = max(2.0, float(timeout_s))
        self.max_results = max(1, int(max_results))
        self._sites = dict(sites if sites is not None else config.WEB_SITES)
        self._opener = opener or urllib.request.urlopen
        self._browser_opener = browser_opener or webbrowser.open

    def open_url(self, target: str) -> ActionResult:
        url = resolve_site_url(target, self._sites)
        if not url:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not determine a valid web address for '{target}'.",
                execution_method="url_validation",
                failure_reason="invalid_url",
            )
        try:
            opened = bool(self._browser_opener(url))
        except Exception as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not open {url}: {error}",
                data={"url": url},
                execution_method="webbrowser_open",
                failure_reason=str(error),
            )
        label = target.strip()
        if not opened:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Windows did not open a browser for {label}.",
                data={"url": url},
                execution_method="webbrowser_open",
                failure_reason="browser_rejected",
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Opened {label}.",
            data={"url": url},
            execution_method="webbrowser_open",
        )

    def search_in_browser(self, query: str, engine: str = "google") -> ActionResult:
        cleaned = query.strip() if isinstance(query, str) else ""
        if not cleaned:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="What would you like me to search for?",
                execution_method="validation",
                failure_reason="empty_query",
            )
        enc = urllib.parse.quote_plus(cleaned)
        eng = engine.strip().lower()
        if eng == "youtube":
            url = f"https://www.youtube.com/results?search_query={enc}"
            label = f"YouTube search for {cleaned}"
        elif eng == "bing":
            url = f"https://www.bing.com/search?q={enc}"
            label = f"Bing search for {cleaned}"
        else:
            url = f"https://www.google.com/search?q={enc}"
            label = f"Google search for {cleaned}"
        try:
            self._browser_opener(url)
        except Exception as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not open browser search: {error}",
                data={"url": url, "query": cleaned},
                execution_method="webbrowser_open",
                failure_reason=str(error),
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Opened {label}.",
            data={"url": url, "query": cleaned, "engine": eng},
            execution_method="webbrowser_open",
        )

    def search(self, query: str, max_results: int | None = None) -> ActionResult:
        """Fetch live search results from DuckDuckGo HTML endpoint."""
        cleaned = query.strip() if isinstance(query, str) else ""
        if not cleaned:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="What would you like me to search for?",
                execution_method="validation",
                failure_reason="empty_query",
            )
        if not config.INTERNET_ENABLED:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Internet access is disabled in config.py.",
                execution_method="config_check",
                failure_reason="internet_disabled",
            )
        limit = max(1, int(max_results or self.max_results))
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(cleaned)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            method="GET",
        )
        try:
            with self._opener(req, timeout=self.timeout_s) as resp:
                html_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Web search failed (HTTP {error.code}).",
                data={"query": cleaned},
                execution_method="ddg_html_search",
                failure_reason=f"http_{error.code}",
            )
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not reach the internet for search: {error}",
                data={"query": cleaned},
                execution_method="ddg_html_search",
                failure_reason=str(error),
            )

        parser = _DDGHtmlParser()
        parser.feed(html_text)
        results = parser.results[:limit]
        if not results:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"No web results found for '{cleaned}'.",
                data={"query": cleaned, "results": []},
                execution_method="ddg_html_search",
                failure_reason="no_results",
            )

        top = results[0]
        summary = top["snippet"] or top["title"]
        if len(summary) > 280:
            summary = summary[:277] + "..."
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=summary,
            data={"query": cleaned, "results": results},
            execution_method="ddg_html_search",
        )

    def fetch_text(self, target: str, max_chars: int = 2500) -> ActionResult:
        """Fetch and extract readable plain text from an http(s) webpage."""
        url = resolve_site_url(target, self._sites)
        if not url:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Invalid web address: '{target}'.",
                execution_method="url_validation",
                failure_reason="invalid_url",
            )
        req = urllib.request.Request(
            url,
            headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            method="GET",
        )
        try:
            with self._opener(req, timeout=self.timeout_s) as resp:
                html_text = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not fetch {url}: {error}",
                data={"url": url},
                execution_method="http_fetch",
                failure_reason=str(error),
            )
        extractor = _TextExtractor()
        extractor.feed(html_text)
        text = extractor.get_text()
        if not text:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"No readable text found at {url}.",
                data={"url": url},
                execution_method="http_fetch",
                failure_reason="empty_page",
            )
        clipped = text[:max_chars]
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=clipped,
            data={"url": url, "text": clipped},
            execution_method="http_fetch",
        )
