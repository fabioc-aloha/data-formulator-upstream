# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""URL policy for the ``web_fetch`` skill's ``fetch_url`` tool.

One policy function, applied to the requested URL and — through the
safe-redirect helper's per-hop validator — to every redirect target
before it is requested, so a public URL cannot redirect the fetch into
a refused address mid-chain:

* Cloud metadata and link-local targets are always rejected, in every
  mode, with no override. That is the first step of
  :func:`data_formulator.security.url_allowlist.validate_api_base`
  (``reject_cloud_metadata_host``), the same check finding 7 relies on.
* When the operator configured ``DF_ALLOWED_API_BASES``, the URL must
  match the allowlist — again ``validate_api_base``, unchanged.
* In hosted mode (anything but single-user local mode) the target must
  also resolve to public addresses only, so loopback, RFC 1918, and
  every other non-global address are rejected. In single-user local
  mode the ``api_base`` posture applies as-is: a local or on-premises
  server stays reachable, exactly as it does for a local model
  endpoint, because the operator has vouched that only they can reach
  this server.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from data_formulator.security.url_allowlist import host_of, validate_api_base


def reject_non_public_host(url: str) -> None:
    """Raise ``ValueError`` unless *url*'s host resolves to public addresses only.

    Reuses :func:`data_formulator.accounts.specs.resolves_publicly`, the
    check the accounts fetch applies to hosts off a sign-in spec's own
    list: every resolved address must be global and not multicast, and
    an unresolvable host fails closed.
    """
    from data_formulator.accounts.specs import resolves_publicly

    host = host_of(url)
    if not host:
        raise ValueError(f"Cannot fetch {url!r}: the URL has no host.")
    if not resolves_publicly(host):
        raise ValueError(
            f"Refusing to fetch {url!r}: {host} does not resolve to a public "
            "address. In a hosted deployment fetch_url reaches public web "
            "addresses only; loopback and private-network targets are not "
            "fetched."
        )


def validate_fetch_url(url: str, *, local_mode: bool) -> str:
    """Validate *url* for ``fetch_url``; return it stripped.

    Raises ``ValueError`` with a user-facing message on any refusal.
    ``local_mode`` is the caller's ``is_local_mode()`` result, passed in
    so the policy is testable without request state.
    """
    candidate = str(url or "").strip()
    if not candidate:
        raise ValueError("fetch_url needs a URL.")
    parsed = urlsplit(candidate)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(
            f"Cannot fetch {candidate!r}: only http and https URLs can be fetched."
        )
    if not parsed.hostname:
        raise ValueError(f"Cannot fetch {candidate!r}: the URL has no host.")
    # Finding 7's machinery, unchanged: metadata / link-local always
    # rejected; the operator allowlist enforced when configured.
    validate_api_base(candidate)
    if not local_mode:
        reject_non_public_host(candidate)
    return candidate
