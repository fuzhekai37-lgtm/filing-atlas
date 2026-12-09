"""Small, rate-limited client for public SEC data and original 10-K documents."""

import gzip
import hashlib
import html
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import time
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zlib


class SecError(RuntimeError):
    """A request failed or its response cannot serve as the requested SEC data."""


def _check_url(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in {"sec.gov", "www.sec.gov", "data.sec.gov"}
            or parts.port not in {None, 443} or parts.username is not None):
        raise SecError(f"Expected a public SEC HTTPS URL, got {url!r}")


class _SecRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _retry_delay(headers, attempt):
    delay = 2 ** attempt
    advice = headers.get("Retry-After") if headers else None
    if advice:
        try:
            wait = int(advice) if advice.isdigit() else parsedate_to_datetime(advice).timestamp() - time.time()
            delay = max(delay, wait)
        except (ValueError, TypeError, OverflowError):
            pass
    return delay


class SecClient:
    """Serial client. Supply an identifying User-Agent for the person or tool running it."""

    def __init__(self, user_agent):
        if not user_agent or not user_agent.strip() or "\n" in user_agent or "\r" in user_agent:
            raise ValueError("Supply a single-line identifying SEC User-Agent.")
        self.user_agent = user_agent.strip()
        self._opener = build_opener(_SecRedirects())
        self._next_request = 0.0

    def get_bytes(self, url):
        _check_url(url)
        req = Request(url, headers={"User-Agent": self.user_agent, "Accept-Encoding": "identity"})
        for attempt in range(3):
            time.sleep(max(0, self._next_request - time.monotonic()))
            self._next_request = time.monotonic() + 0.4
            try:
                with self._opener.open(req, timeout=40) as response:
                    if response.status != 200:
                        raise SecError(f"Expected a complete HTTP 200 response for {url}, got {response.status}.")
                    body = response.read()
                    encoding = response.headers.get("Content-Encoding", "identity").lower().strip()
                    if encoding == "gzip":
                        return gzip.decompress(body)
                    if encoding == "deflate":
                        return zlib.decompress(body)
                    if encoding not in {"", "identity"}:
                        raise SecError(f"Unsupported HTTP Content-Encoding {encoding!r} for {url}")
                    return body
            except HTTPError as exc:
                code = exc.code
                delay = _retry_delay(exc.headers, attempt)
                try:
                    denial = exc.read(8192).lower() if code == 403 else b""
                finally:
                    exc.close()
                if code == 429 or b"request rate threshold" in denial:
                    raise SecError(f"SEC limited requests for {url} (HTTP {code}). Stop requests for at "
                                   f"least {max(600, int(delay) + 1)} seconds before trying again.") from exc
                if b"undeclared automated tool" in denial:
                    raise SecError(f"SEC returned HTTP 403 for {url} and flagged the request as an "
                                   "undeclared automated tool. Check the identifying User-Agent.") from exc
                if code not in {408, 500, 502, 503, 504} or attempt == 2 or delay > 30:
                    raise SecError(f"SEC returned HTTP {code} for {url}: {exc.reason}.") from exc
            except (URLError, OSError, http.client.HTTPException, EOFError, zlib.error) as exc:
                if attempt == 2:
                    raise SecError(f"Could not retrieve a complete response for {url}: {exc}") from exc
                delay = _retry_delay(None, attempt)
            time.sleep(delay)

    def get_json(self, url):
        try:
            return json.loads(self.get_bytes(url))
        except (UnicodeError, ValueError) as exc:
            raise SecError(f"Expected valid SEC JSON at {url}: {exc}") from exc


_HTML_EXTENSIONS = {".html", ".htm", ".xhtml"}
_FORM_10_K = re.compile(r"\b10\s*[-‐‑–—]?\s*K\b", re.I)


def _has_form_marker(fragment):
    # Strip formatting tags so a cover with a separately formatted form number still matches.
    try:
        text = fragment.decode("utf-8")
    except UnicodeDecodeError:
        text = fragment.decode("cp1252", errors="replace")
    return _FORM_10_K.search(html.unescape(re.sub(r"<[^>]*>", " ", text))) is not None


def _document_type(suffix):
    if suffix.lower() in _HTML_EXTENSIONS:
        return "html"
    if suffix.lower() == ".txt":
        return "text"
    raise SecError(f"Unsupported primary filing extension {suffix!r} (expected HTML or TXT).")


def store_document(client, url, target: Path) -> tuple[int, str]:
    """Fetch and validate one primary 10-K, replacing the target only after a complete write."""
    target = Path(target)
    kind = _document_type(Path(urlsplit(url).path).suffix)
    if _document_type(target.suffix) != kind:
        raise SecError(f"Target {target.name!r} has the wrong file type for {url}")

    body = client.get_bytes(url)
    head = body[:131072]
    title = re.search(rb"<title\b[^>]*>(.*?)</title\s*>", head, re.I | re.S)
    if title and re.search(rb"access denied|undeclared automated tool|request rate threshold|"
                           rb"page not found|error|filing detail|inline xbrl viewer", title[1], re.I):
        if b"request rate threshold" in title[1].lower():
            raise SecError(f"SEC reports a rate limit at {url}. Stop requests for at least 10 minutes.")
        raise SecError(f"SEC returned an error, index or viewer page for {url}")
    looks_html = re.search(rb"<(?:html|head|body)\b", head, re.I) is not None
    if (kind == "html" and not looks_html) or b"\0" in head:
        raise SecError(f"Expected a {kind} primary filing at {url}")
    if not _has_form_marker(head) and (len(body) == len(head) or not _has_form_marker(body)):
        raise SecError(f"Could not find a Form 10-K designation in {url}")

    digest = hashlib.sha256(body).hexdigest()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".sec-", delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(body)
        os.replace(temp_path, target)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return len(body), digest
