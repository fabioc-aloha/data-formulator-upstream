# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import socket
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from data_formulator.analyst.skills import build_registry
from data_formulator.analyst.skills.web_fetch.fetcher import (
    MAX_BODY_BYTES,
    MAX_TEXT_CHARS,
    FetchError,
    fetch,
    format_result,
)
from data_formulator.analyst.skills.web_fetch.policy import validate_fetch_url

pytestmark = [pytest.mark.backend]


# ---------------------------------------------------------------------------
# Registry: the skill is discovered with the right surface.
# ---------------------------------------------------------------------------


def test_registry_discovers_web_fetch() -> None:
    registry = build_registry()

    meta = registry.metas["web_fetch"]
    assert meta.tool_names == ("fetch_url",)
    assert meta.action_names == ()
    assert not meta.always_on
    assert registry.get_skill("web_fetch") is not None
    assert {
        spec["function"]["name"] for spec in registry.tools_for(["web_fetch"])
    } == {"fetch_url"}
    assert "fetch_url" in registry.load_body("web_fetch")


# ---------------------------------------------------------------------------
# URL policy. DNS is faked per host so the tests never touch the network:
# the fake answers for the name-resolution helpers (url_allowlist's
# metadata check and accounts' resolves_publicly share socket.getaddrinfo).
# ---------------------------------------------------------------------------

_PUBLIC = "93.184.216.34"        # example.com's address: global
_PRIVATE = "192.168.10.20"
_LOOPBACK = "127.0.0.1"
_LINK_LOCAL = "169.254.169.254"  # cloud IMDS
_METADATA = "168.63.129.16"      # Azure WireServer


def _addrinfo(address: str):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (address, 443))]


@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch):
    table: dict[str, list[str]] = {}

    def getaddrinfo(host, port, *args, **kwargs):
        if host in table:
            return [entry for address in table[host] for entry in _addrinfo(address)]
        try:
            socket.inet_pton(socket.AF_INET, host)
            return _addrinfo(host)
        except OSError:
            pass
        try:
            socket.inet_pton(socket.AF_INET6, host)
            return _addrinfo(host)
        except OSError:
            raise socket.gaierror(f"unknown host {host}")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.delenv("DF_ALLOWED_API_BASES", raising=False)
    return table


def test_public_url_allowed_in_both_modes(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    assert validate_fetch_url("https://data.example.com/x.csv", local_mode=False)
    assert validate_fetch_url("https://data.example.com/x.csv", local_mode=True)
    assert validate_fetch_url(f"https://{_PUBLIC}/x.csv", local_mode=False)


@pytest.mark.parametrize("address", [_LINK_LOCAL, _METADATA])
@pytest.mark.parametrize("local_mode", [True, False])
def test_metadata_and_link_local_rejected_in_every_mode(fake_dns, address, local_mode) -> None:
    with pytest.raises(ValueError, match="metadata"):
        validate_fetch_url(f"http://{address}/latest/meta-data/", local_mode=local_mode)


def test_hostname_resolving_to_metadata_rejected_in_local_mode(fake_dns) -> None:
    fake_dns["sneaky.example.com"] = [_LINK_LOCAL]
    with pytest.raises(ValueError, match="metadata"):
        validate_fetch_url("http://sneaky.example.com/", local_mode=True)


@pytest.mark.parametrize("address", [_PRIVATE, _LOOPBACK, "10.0.0.8", "172.16.5.4", "[::1]"])
def test_private_and_loopback_rejected_when_hosted(fake_dns, address) -> None:
    with pytest.raises(ValueError, match="public"):
        validate_fetch_url(f"http://{address}/data.csv", local_mode=False)


@pytest.mark.parametrize("address", [_PRIVATE, _LOOPBACK])
def test_private_and_loopback_allowed_in_local_mode(fake_dns, address) -> None:
    # The api_base posture: open mode keeps on-premises and local servers
    # reachable; only metadata / link-local are refused (covered above).
    assert validate_fetch_url(f"http://{address}/data.csv", local_mode=True)


def test_hostname_resolving_to_private_rejected_when_hosted(fake_dns) -> None:
    fake_dns["intranet.example.com"] = [_PRIVATE]
    with pytest.raises(ValueError, match="public"):
        validate_fetch_url("https://intranet.example.com/", local_mode=False)
    assert validate_fetch_url("https://intranet.example.com/", local_mode=True)


def test_unresolvable_host_rejected_when_hosted_but_not_local(fake_dns) -> None:
    # Hosted fails closed (resolves_publicly); local keeps the api_base
    # posture, where the connection attempt itself is what fails.
    with pytest.raises(ValueError, match="public"):
        validate_fetch_url("https://no-such-host.invalid/", local_mode=False)
    assert validate_fetch_url("https://no-such-host.invalid/", local_mode=True)


def test_allowlist_binds_both_modes(fake_dns, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    fake_dns["other.example.com"] = [_PUBLIC]
    monkeypatch.setenv("DF_ALLOWED_API_BASES", "https://data.example.com/*")
    assert validate_fetch_url("https://data.example.com/x.csv", local_mode=True)
    with pytest.raises(ValueError, match="allowlist"):
        validate_fetch_url("https://other.example.com/x.csv", local_mode=True)
    with pytest.raises(ValueError, match="allowlist"):
        validate_fetch_url("https://other.example.com/x.csv", local_mode=False)


@pytest.mark.parametrize("url", ["ftp://example.com/x", "file:///etc/passwd", "example.com/x", "https://", ""])
def test_non_http_or_hostless_urls_rejected(fake_dns, url) -> None:
    with pytest.raises(ValueError):
        validate_fetch_url(url, local_mode=True)


# ---------------------------------------------------------------------------
# The fetch itself, through a fake transport. The fake session speaks the
# session.request interface safe_http uses, so redirects, the per-hop
# policy, and streaming all run for real.
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"", content_type: str = "",
                 location: str | None = None, url: str = ""):
        self.status_code = status
        self.headers = {"Content-Type": content_type} if content_type else {}
        if location:
            self.headers["Location"] = location
        self._body = body
        self.url = url
        self.closed = False
        self.chunks_served = 0

    def iter_content(self, chunk_size: int = 1):
        for offset in range(0, len(self._body), chunk_size):
            self.chunks_served += 1
            yield self._body[offset:offset + chunk_size]

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    """Routes exact URLs to canned responses; records every request."""

    def __init__(self, routes: dict[str, Any]):
        self._routes = routes
        self.calls: list[str] = []

    def request(self, method, url, **kwargs):
        self.calls.append(url)
        outcome = self._routes[url]
        if isinstance(outcome, Exception):
            raise outcome
        outcome.url = url
        return outcome


def _fetch(url: str, routes: dict[str, Any], *, local_mode: bool = False):
    session = _FakeSession(routes)
    return fetch(url, local_mode=local_mode, session=session), session


def test_redirect_to_metadata_blocked_mid_chain(fake_dns) -> None:
    start = "https://data.example.com/start"
    session = _FakeSession({start: _FakeResponse(302, location="http://169.254.169.254/latest/meta-data/")})
    with pytest.raises(FetchError, match="metadata"):
        fetch(start, local_mode=True, session=session)
    # The metadata hop was refused before it was ever requested.
    assert session.calls == [start]


def test_redirect_to_private_blocked_mid_chain_when_hosted(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    start = "https://data.example.com/start"
    session = _FakeSession({start: _FakeResponse(302, location="http://192.168.10.20/admin")})
    with pytest.raises(FetchError, match="public"):
        fetch(start, local_mode=False, session=session)
    assert session.calls == [start]


def test_redirect_to_private_followed_in_local_mode(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    start = "https://data.example.com/start"
    target = "http://192.168.10.20/data.csv"
    _, session = _fetch(start, {
        start: _FakeResponse(302, location=target),
        target: _FakeResponse(200, b"a,b\n1,2\n", "text/csv"),
    }, local_mode=True)
    assert session.calls == [start, target]


def test_csv_content_returned_as_is(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/wine.csv"
    result, _ = _fetch(url, {url: _FakeResponse(200, b"state,tons\nCA,10\n", "text/csv; charset=utf-8")})
    assert result.kind == "text"
    assert "state,tons" in result.text and "CA,10" in result.text
    rendered = format_result(result)
    assert "Fetched:" in rendered and "Status: 200" in rendered


def test_json_content_returned_as_is(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/api"
    result, _ = _fetch(url, {url: _FakeResponse(200, b'{"a": 1}', "application/json")})
    assert result.text == '{"a": 1}'


def test_html_is_reduced_to_readable_text(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/page"
    html = (b"<html><head><title>Wine by state</title>"
            b"<script>var secret = 'tracker';</script><style>.x{}</style></head>"
            b"<body><nav>Menu</nav><h1>Production</h1>"
            b"<p>California leads with 85 percent.</p></body></html>")
    result, _ = _fetch(url, {url: _FakeResponse(200, html, "text/html; charset=utf-8")})
    assert result.kind == "html"
    assert result.text.startswith("Wine by state")
    assert "California leads with 85 percent." in result.text
    assert "tracker" not in result.text


def test_download_stops_at_the_body_cap(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/big.csv"
    body = b"x" * (MAX_BODY_BYTES + 500_000)
    response = _FakeResponse(200, body, "text/csv")
    result, _ = _fetch(url, {url: response})
    assert result.download_truncated
    assert result.body_bytes == MAX_BODY_BYTES
    # The stream was abandoned at the cap, not read to the end.
    assert response.chunks_served < len(body) // 65536
    assert "download stopped" in format_result(result)


def test_returned_text_is_capped_with_a_note(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/long.txt"
    body = ("a" * (MAX_TEXT_CHARS + 5_000)).encode()
    result, _ = _fetch(url, {url: _FakeResponse(200, body, "text/plain")})
    assert len(result.text) == MAX_TEXT_CHARS
    assert result.text_total_chars == MAX_TEXT_CHARS + 5_000
    assert "Truncated" in format_result(result)


def test_binary_content_type_is_refused(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/chart.png"
    with pytest.raises(FetchError, match="cannot return as text"):
        _fetch(url, {url: _FakeResponse(200, b"\x89PNG\r\n", "image/png")})


def test_http_error_status_is_a_structured_error_not_an_exception(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/missing"
    with pytest.raises(FetchError, match="HTTP 404"):
        _fetch(url, {url: _FakeResponse(404, b"no such dataset", "text/plain")})


def test_timeout_is_a_structured_error(fake_dns) -> None:
    fake_dns["data.example.com"] = [_PUBLIC]
    url = "https://data.example.com/slow"
    with pytest.raises(FetchError, match="did not answer within"):
        _fetch(url, {url: requests.Timeout()})


def test_handler_reports_errors_as_observations(fake_dns) -> None:
    from data_formulator.analyst.skills.base import SkillContext
    from data_formulator.analyst.skills.web_fetch.skill import get_skill

    skill = get_skill()
    result = skill.handle_tool(
        "fetch_url", {"url": "http://169.254.169.254/latest/meta-data/"},
        SkillContext(client=None, workspace=None))
    assert "fetch_url failed" in result.text and "metadata" in result.text
    assert "no tool" in skill.handle_tool(
        "other", {}, SkillContext(client=None, workspace=None)).text
