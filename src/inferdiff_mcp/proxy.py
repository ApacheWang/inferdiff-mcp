"""Read the inferdiff proxy's diagnostic endpoints over loopback only."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
import html
import http.client
import json
import math
import re
import socket
import ssl
from typing import Any
from urllib.parse import SplitResult, unquote, urlsplit


DEFAULT_PROXY_URL = "http://127.0.0.1:8787"
_ORIGIN = re.compile(r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?/?", re.IGNORECASE | re.ASCII)
_EVENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_MAX_RESPONSE_BYTES = 1024 * 1024
_BREACH_COUNTS = ("p0_breaches", "p1_warnings", "p0_count", "p1_count")
_STATUS_FIELDS = ("requests_total", "failovers_total", "streaming_requests", "median_ttft_ms", *_BREACH_COUNTS)
_EVENT_FIELDS = (
    "id", "method", "path", "status", "streaming", "dialect", "frame_count", "finish_reason",
    "terminal_status", "ttft_ms", "total_ms", "findings_count", "failover_used", "primary_failure_reason",
    "severity", *_BREACH_COUNTS,
)
_FINDING_FIELDS = ("detector_id", "id", "code", "severity", "message", "frame_seq")
_FRAME_FIELDS = (
    "seq", "t_rel_ms", "dt_ms", "event", "finish_reason", "terminal", "parse_error", "content_bytes",
    "tool_call_count",
)
_HOSTNAME = r"\b(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*"
_PRIVATE_TEXT = re.compile(
    r"//\S|\b[a-z]:[\\/]|\\\\[^\s\\]|\blocalhost\b|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b|"
    r"(?<![a-f0-9:])(?:[a-f0-9]{0,4}:){2,}[a-f0-9]{0,4}(?![a-f0-9:])|"
    r"\b(?:[a-z0-9-]+\.)+(?:internal|local|corp|lan|home|private)\b|"
    rf"{_HOSTNAME}(?=[:/])", re.IGNORECASE | re.ASCII,
)
_BARE_HOST = re.compile(_HOSTNAME + r"\b", re.IGNORECASE | re.ASCII)


class ProxyError(ValueError):
    """A proxy inspection failure with a caller-safe code and message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _origin(url: str) -> SplitResult:
    if _ORIGIN.fullmatch(url):
        origin = urlsplit(url)
        try:
            if origin.port != 0:
                return origin
        except ValueError:
            pass
    raise ProxyError("invalid_proxy_url", "proxy_url must be an HTTP(S) origin on 127.0.0.1, localhost, or [::1].")


def _connect(hostname: str, port: int, timeout: float) -> socket.socket:
    # Pin localhost to numeric loopback addresses without trusting name resolution.
    hosts = ("127.0.0.1", "::1") if hostname == "localhost" else (hostname,)
    for host in hosts:
        family = socket.AF_INET6 if host == "::1" else socket.AF_INET
        connection = socket.socket(family, socket.SOCK_STREAM)
        try:
            connection.settimeout(timeout)
            connection.connect((host, port))
            return connection
        except OSError:
            connection.close()
        except BaseException:
            connection.close()
            raise
    raise ProxyError("proxy_unavailable", "Could not connect to the local inferdiff proxy.")


def _read_json(origin: SplitResult, path: str, timeout: float) -> dict[str, Any]:
    hostname = origin.hostname
    assert hostname is not None  # The origin validator requires a loopback hostname.
    port = origin.port or (443 if origin.scheme == "https" else 80)
    try:
        with closing(http.client.HTTPConnection(hostname, port, timeout=timeout)) as connection:
            connection.sock = _connect(hostname, port, timeout)
            if origin.scheme == "https":
                context = ssl.create_default_context()
                connection.sock = context.wrap_socket(connection.sock, server_hostname=hostname)
            # Use the validated origin for Host and TLS while the socket stays pinned.
            # A direct client never follows redirects or uses ambient HTTP proxies.
            connection.request("GET", path, headers={"Host": origin.netloc, "Accept": "application/json"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ProxyError("proxy_http_error", f"The local proxy returned HTTP {response.status}.")
                data = response.read(_MAX_RESPONSE_BYTES + 1)
    except (OSError, http.client.HTTPException, OverflowError):
        raise ProxyError("proxy_unavailable", "Could not read from the local inferdiff proxy.") from None

    try:
        payload = json.loads(data.decode("utf-8")) if len(data) <= _MAX_RESPONSE_BYTES else None
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        raise ProxyError("invalid_proxy_response", "Expected a JSON object up to 1 MiB from the local proxy.")
    return payload


def _safe_text(key: str, value: str) -> str:
    if len(value) > 1024:
        return "[redacted]"
    decoded = value
    # Decode before collecting credential patterns so encoded bearer tokens and
    # URL delimiters receive the same protection as plain diagnostic text.
    for _ in range(3):
        expanded = html.unescape(unquote(decoded)).replace("\\/", "/")
        if expanded == decoded:
            break
        decoded = expanded
    if (not decoded.isprintable() or _PRIVATE_TEXT.search(decoded)
            or (key in ("message", "primary_failure_reason") and _BARE_HOST.search(decoded))):
        return "[redacted]"
    if key == "path":
        return re.split(r"[?#]", decoded, maxsplit=1)[0] if decoded.startswith("/") else "[redacted]"
    return decoded


def _metadata(data: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    out = {}
    for key in fields:
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, str):
            out[key] = _safe_text(key, value)
        elif value is None or type(value) in (bool, int):
            out[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            out[key] = value
    return out


def _objects(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _is_breach(value: dict[str, Any]) -> bool:
    return value.get("severity") in ("P0", "P1")


def _event_metadata(event: dict[str, Any], breaches_only: bool = False) -> dict[str, Any] | None:
    findings = _objects(event.get("findings"))
    if breaches_only:
        findings = [finding for finding in findings if _is_breach(finding)]
        if not findings and not _is_breach(event) and not any(
            type(event.get(key)) is int and event[key] > 0 for key in _BREACH_COUNTS
        ):
            return None
    out = _metadata(event, _EVENT_FIELDS)
    if "findings" in event:
        out["findings"] = [_metadata(finding, _FINDING_FIELDS) for finding in findings]
    if "frames" in event:
        out["frames"] = [_metadata(frame, _FRAME_FIELDS) for frame in _objects(event["frames"])]
    return out


def inspect_proxy_status(
    proxy_url: str, event_id: str | None, breaches_only: bool, *, timeout: float, redact: Callable[[Any, Any], Any],
) -> dict[str, Any]:
    """Fetch the two fixed routes and retain diagnostic metadata from their responses."""
    origin = _origin(proxy_url)
    if event_id is not None and (not _EVENT_ID.fullmatch(event_id) or redact(event_id, None) != event_id):
        raise ProxyError("invalid_event_id", "event_id must be a safe path segment of up to 128 characters.")

    raw = {"status": _read_json(origin, "/_inferdiff/status", timeout)}
    if event_id is not None:
        raw["event"] = _read_json(origin, f"/_inferdiff/event/{event_id}", timeout)

    status = _metadata(raw["status"], _STATUS_FIELDS)
    status["recent_events"] = [
        item for event in _objects(raw["status"].get("recent_events"))
        if (item := _event_metadata(event, breaches_only)) is not None
    ]
    result = {"status": status}
    if "event" in raw:
        result["event"] = _event_metadata(raw["event"])
    # Collect credentials across the original payloads and decoded diagnostics.
    # Only the allowlisted metadata is exposed to the client.
    return redact(result, raw)
