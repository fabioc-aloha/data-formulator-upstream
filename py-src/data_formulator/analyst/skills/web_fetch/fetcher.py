# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""The ``fetch_url`` fetch itself: one guarded GET and its rendering.

All network access goes through
:func:`data_formulator.data_loader.safe_http.request_following_safe_redirects`
— the redirect-following helper the data loaders use — with the
:mod:`...web_fetch.policy` check wired in as the helper's per-hop
validator, so the requested URL and every redirect target pass the
same policy before they are requested. Nothing here opens a socket of
its own, and no failure raises out of :func:`fetch`: every refusal,
network error, and unusable response comes back as a
:class:`FetchError` with an agent-facing message.
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass
from typing import Any

import requests

from data_formulator.analyst.skills.web_fetch.policy import validate_fetch_url
from data_formulator.data_loader.safe_http import request_following_safe_redirects

# Per-request timeout (connect + read, per hop), matching the design's
# 15 seconds; a redirect chain gets that budget per hop.
TIMEOUT_SECONDS = 15
# The download stops at 2 MiB; a longer body is reported as truncated,
# never read to the end.
MAX_BODY_BYTES = 2 * 1024 * 1024
# What the agent is handed: extracted or raw text, cut here with a note.
MAX_TEXT_CHARS = 50_000
# How much of an error response's body is read for its excerpt.
_ERROR_BODY_BYTES = 64 * 1024
_ERROR_EXCERPT_CHARS = 600

_USER_AGENT = "DataFormulator (+https://github.com/microsoft/data-formulator)"

_HTML_MEDIA_TYPES = frozenset(("text/html", "application/xhtml+xml"))
_TEXT_MEDIA_TYPES = frozenset((
    "application/json",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
    "application/javascript",
))
# Tags whose content is page machinery, not readable text.
_NON_CONTENT_TAGS = (
    "script", "style", "noscript", "template", "iframe", "svg",
    "form", "button", "select", "textarea", "input",
)


class FetchError(ValueError):
    """A fetch that could not be completed, with an agent-facing reason."""


@dataclass(frozen=True)
class FetchResult:
    url: str            # the URL that was asked for
    final_url: str      # where the (possibly redirected) response came from
    status: int
    content_type: str   # the raw Content-Type header, "" when absent
    body_bytes: int     # bytes read (the cap, when the download was cut)
    download_truncated: bool
    kind: str           # "html" (extracted text) or "text" (content as-is)
    text: str           # what the agent is handed, already cut to the cap
    text_total_chars: int  # the text's length before the return cap


def _media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def _classify(media_type: str, body: bytes) -> str:
    """``"html"``, ``"text"``, or ``"binary"`` for a response body."""
    if media_type in _HTML_MEDIA_TYPES:
        return "html"
    if media_type.startswith("text/") or media_type in _TEXT_MEDIA_TYPES \
            or media_type.endswith("+json"):
        return "text"
    if not media_type:
        # No type declared: text unless the body plainly is not.
        return "binary" if b"\x00" in body[:8192] else "text"
    return "binary"


def _decode(body: bytes, content_type: str) -> str:
    charset = ""
    for part in content_type.split(";")[1:]:
        key, _, value = part.partition("=")
        if key.strip().lower() == "charset":
            charset = value.strip().strip("\"'")
    if charset:
        try:
            codecs.lookup(charset)
        except LookupError:
            charset = ""
    return body.decode(charset or "utf-8", errors="replace")


def extract_readable_text(html: str) -> str:
    """A page's readable text: title first, machinery removed, lines kept."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    for tag in soup(_NON_CONTENT_TAGS):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text(separator="\n").splitlines()]
    body = "\n".join(line for line in lines if line)
    body = re.sub(r"\n{3,}", "\n\n", body)
    if title and not body.startswith(title):
        body = f"{title}\n\n{body}" if body else title
    return body


def _read_capped(response: Any, cap: int) -> tuple[bytes, bool]:
    """Read a streamed response up to *cap* bytes; also whether it went past."""
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=65536):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            return b"".join(chunks)[:cap], True
    return b"".join(chunks), False


def fetch(url: str, *, local_mode: bool, session: Any = None) -> FetchResult:
    """Fetch *url* under the fetch policy; raise :class:`FetchError` on failure.

    ``session`` is injectable for tests; a plain ``requests`` session is
    created otherwise. ``local_mode`` is the caller's ``is_local_mode()``
    result (see :mod:`...web_fetch.policy` for the two postures).
    """
    try:
        target = validate_fetch_url(url, local_mode=local_mode)
    except ValueError as exc:
        raise FetchError(str(exc)) from exc
    session = session if session is not None else requests.Session()
    try:
        response = request_following_safe_redirects(
            session,
            "GET",
            target,
            headers={"User-Agent": _USER_AGENT},
            timeout=TIMEOUT_SECONDS,
            stream=True,
            hop_validator=lambda hop: validate_fetch_url(hop, local_mode=local_mode),
        )
    except ValueError as exc:
        raise FetchError(str(exc)) from exc
    except requests.Timeout as exc:
        raise FetchError(
            f"{target} did not answer within {TIMEOUT_SECONDS} seconds."
        ) from exc
    except requests.ConnectionError as exc:
        raise FetchError(f"Could not reach {target} (connection failed).") from exc
    except requests.RequestException as exc:
        raise FetchError(
            f"The request to {target} failed ({type(exc).__name__})."
        ) from exc
    try:
        status = int(response.status_code)
        content_type = str((response.headers or {}).get("Content-Type") or "")
        final_url = str(getattr(response, "url", "") or target)
        if not 200 <= status < 300:
            body, _ = _read_capped(response, _ERROR_BODY_BYTES)
            excerpt = ""
            if _classify(_media_type(content_type), body) != "binary":
                excerpt = _decode(body, content_type).strip()[:_ERROR_EXCERPT_CHARS]
            message = f"The server answered HTTP {status} for {target}."
            if excerpt:
                message += f" Its response begins: {excerpt}"
            raise FetchError(message)
        body, download_truncated = _read_capped(response, MAX_BODY_BYTES)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    kind = _classify(_media_type(content_type), body)
    if kind == "binary":
        raise FetchError(
            f"{target} answered with {content_type or 'an undeclared content type'}, "
            "which fetch_url cannot return as text. It fetches HTML pages and "
            "CSV, TSV, JSON or plain-text data; use a connected source or, in "
            "local mode, the browser or terminal for other content."
        )
    text = _decode(body, content_type)
    if kind == "html":
        text = extract_readable_text(text)
    total_chars = len(text)
    if total_chars > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
    return FetchResult(
        url=target,
        final_url=final_url,
        status=status,
        content_type=content_type,
        body_bytes=len(body),
        download_truncated=download_truncated,
        kind=kind,
        text=text,
        text_total_chars=total_chars,
    )


def format_result(result: FetchResult) -> str:
    """The tool result the agent reads: provenance header, then the content."""
    lines = [
        f"Fetched: {result.final_url}",
        f"Status: {result.status}",
        f"Content-Type: {result.content_type or '(none declared)'}",
        f"Bytes read: {result.body_bytes:,}",
    ]
    if result.final_url != result.url:
        lines[0] = f"Fetched: {result.final_url} (redirected from {result.url})"
    if result.download_truncated:
        lines.append(
            f"The download stopped at the {MAX_BODY_BYTES:,}-byte cap; "
            "the page or file continues beyond what was read."
        )
    if result.kind == "html":
        lines.append("The page's readable text follows (scripts and page machinery removed).")
    lines.append("")
    lines.append(result.text)
    if result.text_total_chars > MAX_TEXT_CHARS:
        lines.append(
            f"[Truncated: showing the first {MAX_TEXT_CHARS:,} of "
            f"{result.text_total_chars:,} characters.]"
        )
    return "\n".join(lines)
