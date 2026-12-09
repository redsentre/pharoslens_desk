"""Ingest tests: SSRF rejection and magnitude-mismatch rejection (mocked)."""

from __future__ import annotations

import socket
from unittest.mock import patch

import signal_wire

PUBLIC_IP = "93.184.216.34"


def _addr(ip: str) -> list[tuple]:
    """Build one getaddrinfo-style record for tests."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]


def test_lookalike_domain_is_rejected() -> None:
    """rbi.org.in.evil.com must not pass the allowlist."""
    assert signal_wire.url_allowed("https://rbi.org.in.evil.com/x") is False
    assert signal_wire.host_allowed("rbi.org.in.evil.com") is False
    assert signal_wire.url_allowed("https://notrbi.org.in/x") is False
    assert signal_wire.url_allowed("https://sub.rbi.org.in/x") is True
    assert signal_wire.url_allowed("https://rbi.org.in/x") is True
    assert signal_wire.url_allowed("http://rbi.org.in/x") is False


def test_private_and_loopback_ips_rejected() -> None:
    """A host resolving to a private or loopback IP must be rejected."""
    for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.1.1", "::1"):
        assert signal_wire.ip_is_public(ip) is False
    assert signal_wire.ip_is_public(PUBLIC_IP) is True
    with patch.object(signal_wire, "_resolved_addresses", return_value=["127.0.0.1"]):
        assert signal_wire.url_is_safe("https://rbi.org.in/x") is False
    with patch.object(signal_wire, "_resolved_addresses", return_value=[PUBLIC_IP]):
        assert signal_wire.url_is_safe("https://rbi.org.in/x") is True


class _FakeResponse:
    """Minimal httpx-like response for mocked fetches."""

    def __init__(self, status_code: int, headers: dict | None = None, content: bytes = b"") -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content
        self.encoding = "utf-8"

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308)


class _FakeClient:
    """Minimal httpx.Client stand-in returning scripted responses."""

    responses: list[_FakeResponse] = []

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get(self, url: str, headers: dict | None = None) -> _FakeResponse:
        """Return the next scripted response."""
        return _FakeClient.responses.pop(0)


def _patch_fetch(responses: list[_FakeResponse]):
    """Patch httpx.Client and DNS so fetch precedence is testable offline."""
    _FakeClient.responses = list(responses)
    return (
        patch.object(signal_wire.httpx, "Client", _FakeClient),
        patch.object(signal_wire, "_resolved_addresses", return_value=[PUBLIC_IP]),
    )


def test_redirect_to_non_allowlisted_host_rejected() -> None:
    """A redirect to a non-allowlisted host must be blocked."""
    client_patch, dns_patch = _patch_fetch(
        [_FakeResponse(302, headers={"location": "https://evil.com/x"})]
    )
    with client_patch, dns_patch:
        text, note = signal_wire.fetch_official_text("https://rbi.org.in/x")
    assert text is None
    assert "redirect" in note


def test_http_redirect_rejected_and_double_redirect_blocked() -> None:
    """HTTP (non-https) redirect targets and second redirects are blocked."""
    client_patch, dns_patch = _patch_fetch(
        [
            _FakeResponse(302, headers={"location": "http://rbi.org.in/y"}),
            _FakeResponse(200, content=b"ok"),
        ]
    )
    with client_patch, dns_patch:
        text, note = signal_wire.fetch_official_text("https://rbi.org.in/x")
    assert text is None
    assert "redirect" in note


def test_second_redirect_is_blocked() -> None:
    """Only one redirect may be followed."""
    client_patch, dns_patch = _patch_fetch(
        [
            _FakeResponse(302, headers={"location": "https://www.rbi.org.in/y"}),
            _FakeResponse(302, headers={"location": "https://www.rbi.org.in/z"}),
        ]
    )
    with client_patch, dns_patch:
        text, note = signal_wire.fetch_official_text("https://rbi.org.in/x")
    assert text is None
    assert "more than one redirect" in note or "redirect" in note


def test_magnitude_mismatch_200bps_vs_25bps_rejected() -> None:
    """A 200 bps claim against a 25 bps official source must not promote."""
    claim = "Reserve Bank of India raised the repo rate by 200 bps to 6.75%."
    official = "Reserve Bank of India raised the repo rate by 25 bps to 6.75%."
    result = signal_wire.corroborate(claim, official_text=official)
    assert result["promoted"] is False
    assert result["tier"] == "TIER_3_SOCIAL"
    assert result["mismatch"] and "Magnitude mismatch" in result["mismatch"]
    assert "200" in result["mismatch"] and "25" in result["mismatch"]


def test_magnitude_matching_claim_promotes() -> None:
    """A matching 25 bps claim promotes against the official source."""
    claim = "Reserve Bank of India raised the repo rate by 25 bps to 6.75%."
    official = "Reserve Bank of India raised the repo rate by 25 bps to 6.75%."
    result = signal_wire.corroborate(claim, official_text=official)
    assert result["promoted"] is True
    assert result["mismatch"] is None


def test_rss_xml_probe_mocked() -> None:
    """RSS probe accepts only HTTP 200 with a valid rss/feed body."""
    rss = b"<?xml version=\"1.0\"?><rss version=\"2.0\"><channel><item><title>RBI raises repo rate by 25 bps</title></item></channel></rss>"

    class _ProbeClient:
        """Client that always returns the scripted body with HTTP 200."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> _ProbeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str, headers: dict | None = None) -> _FakeResponse:
            return _FakeResponse(200, content=rss)

    with patch.object(signal_wire.httpx, "Client", _ProbeClient), patch.object(
        signal_wire, "offline", return_value=False
    ):
        report = signal_wire.probe_feeds()
    signal_wire.STATE["wire_signals"] = []
    assert report["feed_status"].startswith("LIVE")
    assert len(report["verified"]) == len(signal_wire.FEEDS)
