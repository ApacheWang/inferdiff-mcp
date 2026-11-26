"""MCP adapters for inferdiff's live canaries and offline trace commands."""

from __future__ import annotations

import contextvars
from dataclasses import replace
import html
import importlib
import inspect
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
from statistics import median
import sys
import tempfile
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, unquote, unquote_plus, urlsplit, urlunsplit

from .badge import DEFAULT_BADGE_LABEL, BadgeError, render_badge_svg
from .ci import CI_TARGETS, DEFAULT_CI_ENDPOINT, DEFAULT_CI_MODEL, CIConfigError, generate_ci_config
from .offline import PROBE_CATALOG, replay_trace_bundle
from .proxy import DEFAULT_PROXY_URL, ProxyError, inspect_proxy_status
from .sse import SSE_DIALECTS, audit_sse_text


_PROFILES = ("quick", "full", "relay")
_PROTOCOL_AUTH = {
    "openai": ("Authorization", ("OPENAI_API_KEY",)),
    "anthropic": ("x-api-key", ("ANTHROPIC_API_KEY",)),
    "gemini": ("x-goog-api-key", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
}
_GRADE_ORDER = {grade: index for index, grade in enumerate(("A+", "A", "B", "C", "F"))}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_URL_TEXT = re.compile(r"https?://[^\s<>\"'`\\|]+", re.IGNORECASE)
_URL_PATH_SECRET = re.compile(
    r"/(?:key|(?:x[-_])?api[-_]?key|(?:access|auth|refresh|session)?[-_]?token|"
    r"bearer|secret|password|sig(?:nature)?)[/=:]([^/?#\s]+)",
    re.IGNORECASE,
)
_CREDENTIAL_FIELD = re.compile(
    r"(?:^|[-_.])(?:api[-_]?key|(?:access|auth|refresh|session|id)?[-_]?token|secret|password|passwd|"
    r"authorization|auth|credential[s]?|cookie|bearer|signature|sig|private[-_]?key)(?:$|[-_.])",
    re.IGNORECASE,
)
_AUTH_TEXT = re.compile(r"(?i)\b(?:bearer|basic)[ \t]+([A-Za-z0-9._~+/=%-]+)")
_SECRET_SHAPES = re.compile(
    r"\bsk-[A-Za-z0-9_-]+|\b(?:rk|pk)-[A-Za-z0-9_-]{12,}\b|\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}\b|"
    r"\bAIza[A-Za-z0-9_-]{20,}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b|\bAKIA[A-Z0-9]{16}\b|"
    r"\b(?:glpat-|hf_|npm_|shpat_|shpca_|shppa_|sk_live_|sk_test_|pypi-)[A-Za-z0-9_-]{8,}\b|"
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)((?<![\w-])(?:(?:x-(?:openai-|goog-)?)?api[-_]?key|(?:proxy-)?authorization|"
    r"(?:access|auth|refresh|session|id)?[-_]?token|secret|password|passwd|cookie)|[?&]key)"
    r"([\"']?\s*[:=]\s*)(\"(?:\\[^\r\n]|[^\"\\\r\n])*\"|'[^'\r\n]*'|[^\s\"'`<>&;,}{\[\]]+)"
)
_REDACTED = "[redacted]"
_AMBIENT_KEY_NAMES = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_API_KEY")


def _string(description: str, **constraints: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, "minLength": 1, **constraints}


_URL = _string("HTTP(S) endpoint base URL or full streaming route, for example /v1/chat/completions.", format="uri")
_MODEL = _string("Requested model ID. Omit to let inferdiff discover a model from the endpoint.")
_PROFILE = _string("Canary profile. quick runs the core checks, full runs all standard checks, relay targets relay behavior.",
                   enum=list(_PROFILES), default="quick")
_PROTOCOL = _string(
    "Streaming protocol. Anthropic runs C9 and Gemini runs C10 with an inferdiff build that supports them.",
    enum=list(_PROTOCOL_AUTH), default="openai",
)
_ENV_KEY = _string("Name of the server environment variable containing the API key. Prefer this over api_key.",
                   pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
_RAW_KEY = _string("Explicit API key as a compatibility fallback. Prefer api_key_env to keep it out of client context.",
                   writeOnly=True)
_TRACE = _string("Path to a local inferdiff .trace.jsonl recording.", pattern=r"\.[Tt][Rr][Aa][Cc][Ee]\.[Jj][Ss][Oo][Nn][Ll]$")


def _schema(properties: dict[str, Any], required: list[str], *auth_suffixes: str) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
    if auth_suffixes:
        schema["allOf"] = [
            {"not": {"required": [f"api_key{suffix}", f"api_key_env{suffix}"]}} for suffix in auth_suffixes
        ]
    return schema


_RANK_TARGET = _schema({
    "label": _string("Name to display in the leaderboard."),
    "base_url": _URL,
    "model": _string("Model ID to check on this endpoint."),
    "api_key_env": _ENV_KEY,
    "api_key": _RAW_KEY,
}, ["label", "base_url", "model"], "")


_TOOLS = [
    {
        "name": "doctor_endpoint",
        "description": "Run inferdiff's live streaming contract canaries. Return the Wire Health Grade, P0 breaches, checks, and timing.",
        "inputSchema": _schema({
            "url": _URL, "model": _MODEL, "profile": _PROFILE, "protocol": _PROTOCOL,
            "api_key_env": _ENV_KEY, "api_key": _RAW_KEY,
            "report_path": _string("Optional destination for a redacted HTML report, ending in .html."),
        }, ["url"], ""),
    },
    {
        "name": "compare_endpoints",
        "description": "Compare two live targets for observed model and fingerprint changes, finish-reason drift, TTFT, and protocol breaches.",
        "inputSchema": _schema({
            "url_a": _URL, "url_b": _URL, "model": _MODEL, "model_a": _MODEL, "model_b": _MODEL,
            "profile": _PROFILE, "protocol": _PROTOCOL, "api_key_env": _ENV_KEY, "api_key": _RAW_KEY,
            "api_key_env_a": _ENV_KEY, "api_key_env_b": _ENV_KEY, "api_key_a": _RAW_KEY, "api_key_b": _RAW_KEY,
        }, ["url_a", "url_b"], "", "_a", "_b"),
    },
    {
        "name": "audit_trace_file",
        "description": "Audit a local inferdiff trace offline and return P0/P1 findings and frame statistics.",
        "inputSchema": _schema({"trace_path": _TRACE}, ["trace_path"]),
    },
    {
        "name": "audit_sse_text",
        "description": "Audit pasted SSE or trace JSONL offline. Return protocol findings and a redacted issue report.",
        "inputSchema": _schema({
            "text": _string("Raw SSE text or the contents of an inferdiff .trace.jsonl recording."),
            "dialect": _string("Stream dialect or auto to detect it from the recording.", enum=list(SSE_DIALECTS), default="auto"),
        }, ["text"]),
    },
    {
        "name": "export_issue_report",
        "description": "Export a redacted GitHub Issue or support ticket reproducer of at most 25 lines from an inferdiff trace.",
        "inputSchema": _schema({"trace_path": _TRACE}, ["trace_path"]),
    },
    {
        "name": "rank_endpoints",
        "description": "Run live checks on two to five endpoints. Rank by Contract Honesty Grade, P0 breaches, median TTFT, and total latency.",
        "inputSchema": _schema({
            "endpoints": {
                "type": "array", "minItems": 2, "maxItems": 5, "items": _RANK_TARGET,
                "description": "Endpoints to check with the same canary profile.",
            },
            "profile": _PROFILE,
        }, ["endpoints"]),
    },
    {
        "name": "replay_trace_bundle",
        "description": "Replay recorded traces offline and diff P0/P1 breaches against an optional baseline directory.",
        "inputSchema": _schema({
            "path": _string("Path to a local .trace.jsonl recording or a directory of recordings."),
            "baseline_dir": _string("Optional directory with baseline recordings at matching relative paths."),
        }, ["path"]),
    },
    {
        "name": "probe_catalog",
        "description": "List all inferdiff canary probes and offline detectors, their severities, and recommended profiles. Runs without network access.",
        "inputSchema": _schema({}, []),
    },
    {
        "name": "inspect_proxy_status",
        "description": "Read a local inferdiff proxy's dashboard status and optional event details with redacted D1–D4 findings.",
        "inputSchema": _schema({
            "proxy_url": _string("HTTP(S) origin on 127.0.0.1, localhost, or [::1].", format="uri", default=DEFAULT_PROXY_URL),
            "event_id": _string("Event ID from the proxy's recent events."),
            "breaches_only": {"type": "boolean", "description": "Show only recent events with P0 or P1 findings.", "default": False},
        }, []),
    },
    {
        "name": "generate_ci_config",
        "description": "Generate YAML for GitHub Actions, GitLab CI, or pre-commit using an API key environment variable.",
        "inputSchema": _schema({
            "target": _string("CI system or pre-commit hook to configure.", enum=list(CI_TARGETS)),
            "endpoint": _string("HTTP(S) endpoint without credentials, query, or fragment.", format="uri", default=DEFAULT_CI_ENDPOINT),
            "model": _MODEL,
            "profile": _PROFILE,
        }, ["target"]),
    },
    {
        "name": "render_badge_svg",
        "description": "Render a compact, self-contained SVG shield from the grade in a doctor summary.",
        "inputSchema": _schema({
            "summary": {"type": "object", "description": "Doctor summary JSON containing a grade."},
            "label": _string("Label shown next to the grade.", default=DEFAULT_BADGE_LABEL),
        }, ["summary"]),
    },
]
_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in _TOOLS}


class _InputError(ValueError):
    """An input error with a deliberately safe, fixed message."""


def _url_secrets(url: str) -> set[str]:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return set()
    secret_values: set[str] = set()
    for query in (parsed.query, parsed.query.replace(";", "&")):
        # Gemini adds this public wire-format option to every native stream URL.
        secret_values.update(value for key, value in parse_qsl(query) if value and (key, value) != ("alt", "sse"))
        for segment in query.split("&"):
            if segment == "alt=sse":
                continue
            key, _, value = segment.partition("=")
            secret_values.add(value or key)
            secret_values.add(unquote_plus(value or key))
    secret_values.update(unquote(part) for part in (parsed.username, parsed.password, parsed.fragment) if part)
    secret_values.update(_URL_PATH_SECRET.findall(unquote(parsed.path)))
    return secret_values


def _without_url_secrets(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "[invalid URL]"
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        return "[invalid URL]"


def _collect_secrets(value: Any) -> set[str]:
    secrets = {os.environ.get(name, "").strip() for name in _AMBIENT_KEY_NAMES}
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if isinstance(child, str):
                    if key in ("api_key_env", "api_key_env_a", "api_key_env_b"):
                        if _ENV_NAME.fullmatch(child):
                            secrets.add(os.environ.get(child, "").strip())
                    elif _CREDENTIAL_FIELD.search(key):
                        secrets.add(child.strip())
                    if key in ("url", "url_a", "url_b", "path") or child.lower().startswith(("http://", "https://")):
                        secrets.update(_url_secrets(child))
                pending.append(child)
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, str):
            for match in _URL_TEXT.finditer(item):
                secrets.update(_url_secrets(match[0]))
            secrets.update(match[1] for match in _AUTH_TEXT.finditer(item))
            for match in _SECRET_ASSIGNMENT.finditer(item):
                literal = match[3]
                secret = literal.strip("\"'")
                secrets.add(secret)
                if match[1].startswith(("?", "&")):
                    secrets.add(unquote_plus(secret))
                if literal.startswith('"'):
                    try:
                        secrets.add(json.loads(literal))
                    except ValueError:
                        pass
    secrets.discard("")
    return secrets


class _Redactor:
    def __init__(self, secrets: set[str]) -> None:
        self.secrets = sorted(secrets, key=len, reverse=True)
        variants = {variant for secret in secrets for variant in (
            secret, quote(secret, safe="", errors="replace"), quote_plus(secret, errors="replace"),
            json.dumps(secret, ensure_ascii=True)[1:-1],
        )}
        variants.update(re.sub(r"%[0-9A-F]{2}", lambda match: match[0].lower(), variant) for variant in tuple(variants))
        self.pattern = re.compile("|".join(re.escape(value) for value in sorted(variants, key=len, reverse=True))) if variants else None

    def text(self, text: str) -> str:
        text = _URL_TEXT.sub(lambda match: _without_url_secrets(match[0]), text)
        if self.pattern is not None:
            text = self.pattern.sub(_REDACTED, text)
        text = _AUTH_TEXT.sub(lambda match: match[0][:-len(match[1])] + _REDACTED, text)
        text = _SECRET_ASSIGNMENT.sub(lambda match: match[1] + match[2] + _REDACTED, text)
        return _SECRET_SHAPES.sub(_REDACTED, text)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {key: self.value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.value(item) for item in value]
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value


def safe_request_id(request_id: Any, params: Any) -> Any:
    """Keep normal request IDs unchanged and suppress credential-bearing string IDs."""
    if not isinstance(request_id, str):
        return request_id
    redactor = _Redactor(_collect_secrets(params))
    return request_id if redactor.text(request_id) == request_id else None


def _validated_object(schema: dict[str, Any], arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise _InputError("Tool arguments must be a JSON object.")
    if set(arguments) - schema["properties"].keys():
        raise _InputError("Tool arguments contain an unknown property.")
    for key in schema["required"]:
        if key not in arguments:
            raise _InputError(f"Missing required argument: {key}.")
    for key, value in arguments.items():
        value_type = schema["properties"][key]["type"]
        if value_type == "array":
            if not isinstance(value, list) or not 2 <= len(value) <= 5:
                raise _InputError("endpoints must contain two to five objects.")
            for endpoint in value:
                _validated_object(_RANK_TARGET, endpoint)
        elif value_type == "boolean":
            if not isinstance(value, bool):
                raise _InputError(f"{key} must be a boolean.")
        elif value_type == "object":
            if not isinstance(value, dict):
                raise _InputError(f"{key} must be a JSON object.")
        elif not isinstance(value, str) or not value.strip() or "\0" in value:
            raise _InputError(f"{key} must be a non-empty string.")
    if arguments.get("profile", "quick") not in _PROFILES:
        raise _InputError("profile must be quick, full, or relay.")
    for suffix in ("", "_a", "_b"):
        raw, env = f"api_key{suffix}", f"api_key_env{suffix}"
        if raw in arguments and env in arguments:
            raise _InputError(f"Use either {raw} or {env} for the same target.")
        if env in arguments and not _ENV_NAME.fullmatch(arguments[env]):
            raise _InputError(f"{env} must be an environment variable name.")
    return arguments


def _resolve_key(arguments: dict[str, str], suffix: str = "") -> str | None:
    raw, env = f"api_key{suffix}", f"api_key_env{suffix}"
    if suffix and raw not in arguments and env not in arguments:
        return _resolve_key(arguments)
    if env in arguments:
        key = os.environ.get(arguments[env], "").strip()
        if not key:
            raise _InputError(f"The environment variable selected by {env} is unset or empty.")
    else:
        key = arguments.get(raw, "").strip()
    if any(ord(char) < 32 or ord(char) > 126 for char in key):
        raise _InputError("API keys must contain printable ASCII characters.")
    return key or None


_PUBLIC_CONNECTIONS_ONLY = contextvars.ContextVar("inferdiff_public_connections_only", default=False)
_AUDIT_HOOK_INSTALLED = False


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _audit_connection(event: str, args: tuple[Any, ...]) -> None:
    if event == "socket.connect" and _PUBLIC_CONNECTIONS_ONLY.get():
        _, address = args
        try:
            if isinstance(address, tuple) and _is_public(address[0]):
                return
        except ValueError:
            pass
        raise PermissionError("Private endpoint addresses are disabled.")


def _validate_endpoint(url: str, allow_private: bool) -> None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
        if (parsed.scheme not in ("https", "http") or not parsed.hostname or "@" in parsed.netloc
                or port == 0 or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)):
            raise ValueError
    except ValueError:
        raise _InputError("Endpoint must be a valid HTTP(S) URL without user information.") from None
    if not allow_private:
        try:
            addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            raise _InputError("Could not resolve the endpoint hostname.") from None
        if not addresses or any(not _is_public(address[-1][0]) for address in addresses):
            raise _InputError("Private endpoint addresses are disabled.")


def _text_result(data: dict[str, Any], *extras: str) -> dict[str, Any]:
    texts = (json.dumps(data, ensure_ascii=True, allow_nan=False, indent=2), *extras)
    return {"content": [{"type": "text", "text": text} for text in texts], "isError": False}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _proxy_error(code: str, message: str) -> dict[str, Any]:
    return _tool_error(json.dumps({"code": code, "message": message}))


def _live_protocol_error(protocol: str, secrets: set[str]) -> dict[str, Any] | None:
    if protocol not in _PROTOCOL_AUTH:
        raise _InputError("protocol must be openai, anthropic, or gemini.")
    if protocol == "openai":
        return None

    # The v0.2 checkout may still have the same version metadata as v0.1.1.
    from inferdiff.canary import run_doctor

    if "protocol" in inspect.signature(run_doctor).parameters:
        return None
    data = _Redactor(secrets).value({
        "code": "unsupported_protocol",
        "protocol": protocol,
        "message": f"Live {protocol} checks require protocol support in inferdiff v0.2 or later.",
    })
    return _tool_error(json.dumps(data))


def _doctor_headers(protocol: str, url: str, key: str | None) -> dict[str, str]:
    header, environment = _PROTOCOL_AUTH[protocol]
    if key:
        return {header: f"Bearer {key}" if protocol == "openai" else key}
    if any(os.environ.get(name) for name in environment):
        # Let inferdiff move an explicitly supplied Gemini query key to a header.
        if protocol == "gemini" and any(
            name.lower() in ("key", "x-goog-api-key") for name, _ in parse_qsl(urlsplit(url).query)
        ):
            return {}
        # An explicit empty header disables inferdiff's ambient key fallback.
        return {header: ""}
    return {}


def _finding(finding: Any) -> dict[str, Any]:
    return {key: getattr(finding, key) for key in ("detector_id", "code", "severity", "message", "frame_seq")}


def _wire_identity(doc: Any) -> tuple[list[str], list[str]]:
    models: set[str] = set()
    fingerprints: set[str] = set()
    for frame in doc.frames:
        lines = frame.raw_wire.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        fragments = [line[5:].removeprefix(" ") for line in lines if line.startswith("data:")]
        payload = "\n".join(fragments) if fragments else frame.raw_wire
        if not payload.lstrip().startswith("{"):
            continue
        try:
            obj = json.loads(payload)
        except (ValueError, RecursionError):
            continue
        for part in (obj, obj.get("message"), obj.get("response")):
            if isinstance(part, dict):
                model, fingerprint = part.get("model"), part.get("system_fingerprint")
                if part is obj and doc.header.dialect == "gemini-sse":
                    version = part.get("modelVersion")
                    if isinstance(version, str) and version:
                        model = version
                if isinstance(model, str) and model:
                    models.add(model)
                if isinstance(fingerprint, str) and fingerprint:
                    fingerprints.add(fingerprint)
    return sorted(models), sorted(fingerprints)


def _stream_samples(probe: Any) -> list[dict[str, Any]]:
    samples = []
    for doc in probe.traces:
        models, fingerprints = _wire_identity(doc)
        finish = doc.summary.assembled.get("finish_reason")
        terminal = doc.summary.assembled.get("terminal_status")
        samples.append({
            "sample": doc.header.label,
            "models": models,
            "system_fingerprints": fingerprints,
            "finish_reason": None if finish == "unknown" else finish,
            "terminal_status": None if terminal == "unknown" else terminal,
            "ttft_ms": doc.summary.timing.get("ttft_effective_ms"),
            "eof_clean": doc.summary.eof_clean,
        })
    return samples


def _median(values: Any) -> float | None:
    measured = [value for value in values if isinstance(value, (int, float)) and math.isfinite(value)]
    return median(measured) if measured else None


def _rounded(value: float | None) -> float | None:
    return round(value, 3) if value is not None else None


def _doctor_data(report: Any) -> dict[str, Any]:
    checks = []
    for probe in report.results:
        samples = _stream_samples(probe)
        checks.append({
            "probe_id": probe.probe_id, "code": probe.code, "severity": probe.severity,
            "status": probe.status, "summary": probe.summary, "duration_ms": round(probe.duration_ms, 3),
            "total_frames": probe.total_frames, "ttft_ms": _rounded(_median(s["ttft_ms"] for s in samples)),
            "findings": [_finding(finding) for finding in probe.findings], "samples": samples,
        })
    samples = [sample for check in checks for sample in check["samples"]]
    return {
        "target_url": _without_url_secrets(report.target_url), "model": report.model,
        "dialect": report.dialect, "profile": report.profile, "grade": report.grade,
        "exit_code": report.exit_code, "p0_count": report.p0_count,
        "warning_count": report.warning_count, "error_count": report.error_count, "checks": checks,
        "p0_breaches": [check for check in checks if check["status"] == "FAIL"],
        "latency_ms": round(sum(probe.duration_ms for probe in report.results), 3),
        "ttft_ms": _rounded(_median(sample["ttft_ms"] for sample in samples)),
        "observed_models": sorted({model for sample in samples for model in sample["models"]}),
        "system_fingerprints": sorted({item for sample in samples for item in sample["system_fingerprints"]}),
        "finish_reasons": sorted({sample["finish_reason"] for sample in samples if sample["finish_reason"]}),
    }


def _sample_index(check: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    index = {}
    counts: dict[str, int] = {}
    for sample in check["samples"]:
        name = sample["sample"]
        ordinal = counts.get(name, 0)
        index[name, ordinal] = sample
        counts[name] = ordinal + 1
    return index


def _compare_checks(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    divergences = []
    b_checks = {check["probe_id"]: check for check in b["checks"]}
    for left in a["checks"]:
        probe_id = left["probe_id"]
        right = b_checks.get(probe_id)
        if right is None:
            continue
        if left["status"] != right["status"]:
            divergences.append({"probe_id": probe_id, "field": "status", "a": left["status"], "b": right["status"]})
        left_samples, right_samples = _sample_index(left), _sample_index(right)
        for key, ls in left_samples.items():
            rs = right_samples.get(key)
            if rs is None:
                continue
            for field in ("models", "system_fingerprints", "finish_reason", "terminal_status", "eof_clean"):
                if ls[field] != rs[field]:
                    divergences.append({"probe_id": probe_id, "sample": key[0], "field": field, "a": ls[field], "b": rs[field]})
    return divergences


def _native_comparison(a_report: Any, b_report: Any, redactor: _Redactor) -> dict[str, Any] | None:
    # The development checkout reports the same version as PyPI, so detect the API.
    try:
        compare = importlib.import_module("inferdiff.comparison").compare_reports
        data = compare(a_report, b_report, known_secrets=redactor.secrets).to_dict()
    except (ImportError, AttributeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _comparison_data(a_report: Any, b_report: Any, redactor: _Redactor) -> dict[str, Any]:
    a, b = _doctor_data(a_report), _doctor_data(b_report)
    divergences = _compare_checks(a, b)
    a_models, b_models = a["observed_models"], b["observed_models"]
    a_prints, b_prints = a["system_fingerprints"], b["system_fingerprints"]
    same_requested_model = a["model"] == b["model"]
    crossed_model = not same_requested_model and (a["model"] in b_models or b["model"] in a_models)
    model_divergence = bool(a_models and b_models and a_models != b_models) or any(
        item["field"] == "models" and item["a"] and item["b"] for item in divergences
    )
    fingerprint_swap = bool(a_prints and b_prints and a_prints != b_prints) or any(
        item["field"] == "system_fingerprints" and item["a"] and item["b"] for item in divergences
    )
    ttft_ratio = round(b["ttft_ms"] / a["ttft_ms"], 3) if a["ttft_ms"] and b["ttft_ms"] is not None else None
    data = {
        "a": a, "b": b, "ttft_ratio": ttft_ratio,
        "model_divergence": model_divergence, "model_swap": crossed_model or (same_requested_model and model_divergence),
        "fingerprint_swap": fingerprint_swap,
        "finish_reason_divergence": a["finish_reasons"] != b["finish_reasons"]
        or any(item["field"] == "finish_reason" for item in divergences),
        "contract_breach": bool(a["p0_count"] or b["p0_count"]),
        "contract_drift": any(item["field"] not in ("models", "system_fingerprints") for item in divergences),
        "divergences": divergences,
    }
    native = _native_comparison(a_report, b_report, redactor)
    if native is not None:
        data["divergences"] = native.get("divergences", divergences)
        for name in ("verdict", "contract_drift", "latency_regression"):
            if name in native:
                data[name] = native[name]
        if a["dialect"] == "gemini-sse":
            # InferDiff's native comparison reads model but can miss Gemini's modelVersion.
            if not any(item["field"] == "model" for item in data["divergences"]):
                data["divergences"].extend(
                    dict(item, field="model") for item in divergences if item["field"] == "models"
                )
            if data["model_swap"]:
                data["verdict"] = "SUSPECTED_MODEL_MISMATCH"
    return data


def _markdown_cell(value: Any) -> str:
    if isinstance(value, list):
        value = ", ".join(value)
    if value is None or value == "":
        return "—"
    text = html.escape(" ".join(str(value).split()), quote=False)
    return text.translate(str.maketrans({char: f"&#{ord(char)};" for char in "|\\[]*`"}))


def _comparison_markdown(data: dict[str, Any]) -> str:
    a, b = data["a"], data["b"]
    rows = [(label, a[key], b[key]) for label, key in (
        ("Wire Health Grade", "grade"), ("Requested model", "model"), ("Observed models", "observed_models"),
        ("System fingerprints", "system_fingerprints"), ("Finish reasons", "finish_reasons"),
        ("Median TTFT (ms)", "ttft_ms"), ("Total latency (ms)", "latency_ms"), ("P0 breaches", "p0_count"),
    )]
    b_checks = {check["probe_id"]: check["status"] for check in b["checks"]}
    rows.extend((f"{check['probe_id']} {check['code']}", check["status"], b_checks.get(check["probe_id"])) for check in a["checks"])
    table = ["| Metric | Endpoint A | Endpoint B |", "| --- | --- | --- |"]
    table.extend("| " + " | ".join(_markdown_cell(cell) for cell in row) + " |" for row in rows)
    ratio = data["ttft_ratio"]
    if ratio is not None:
        table.extend(("", f"**TTFT ratio (B/A)** {ratio:.3f}×"))
    return "\n".join(table)


def _rank_key(row: dict[str, Any]) -> tuple[int, int, float, float]:
    return (
        _GRADE_ORDER.get(row["grade"], len(_GRADE_ORDER)),
        row["p0_count"],
        row["ttft_ms"] if row["ttft_ms"] is not None else math.inf,
        row["latency_ms"],
    )


def _leaderboard(rankings: list[dict[str, Any]]) -> str:
    lines = [
        "| Rank | Endpoint | Model | Contract Honesty Grade | P0 breaches | Median TTFT (ms) | Total latency (ms) |",
        "| ---: | --- | --- | --- | ---: | ---: | ---: |",
    ]
    for row in rankings:
        cells = (row[key] for key in ("rank", "label", "model", "grade", "p0_count", "ttft_ms", "latency_ms"))
        lines.append("| " + " | ".join(_markdown_cell(cell) for cell in cells) + " |")
    return "\n".join(lines)


def _write_report(path: Path, data: dict[str, Any]) -> None:
    rows = []
    for check in data["checks"]:
        cells = [check[key] for key in ("probe_id", "status", "code", "duration_ms", "ttft_ms", "summary")]
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(cell)) if cell is not None else '—'}</td>" for cell in cells) + "</tr>")
    page = (
        '<!doctype html>\n<html lang="en"><meta charset="utf-8"><title>inferdiff doctor</title>\n'
        '<style>body{font:16px system-ui;margin:2rem}table{border-collapse:collapse}'
        'td,th{border:1px solid #ccc;padding:.5rem;text-align:left}</style>\n'
        '<h1>inferdiff doctor</h1>'
        f'<p>Wire Health Grade <strong>{html.escape(data["grade"])}</strong> · P0 breaches {data["p0_count"]}</p>'
        f'<p>{html.escape(data["target_url"])} · {html.escape(data["model"])}</p>'
        '<table><thead><tr><th>Check</th><th>Status</th><th>Contract</th><th>Latency (ms)</th>'
        '<th>TTFT (ms)</th><th>Summary</th></tr></thead><tbody>' + "\n".join(rows) + '</tbody></table></html>\n'
    )
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(page)
        temporary.replace(path)
    except OSError:
        raise _InputError("Could not save the HTML report. Check the destination directory and permissions.") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _validate_report_destination(path: Path, redactor: _Redactor) -> None:
    destination = str(path)
    if redactor.text(destination) != destination:
        raise _InputError("report_path must not contain credentials.")


def _audit_data(doc: Any, findings: list[Any]) -> dict[str, Any]:
    entries = [_finding(finding) for finding in findings]
    return {
        "dialect": doc.header.dialect, "http_status": doc.header.response_meta.get("status_code"),
        "findings": entries, "p0_findings": [item for item in entries if item["severity"] == "P0"],
        "p1_findings": [item for item in entries if item["severity"] == "P1"],
        "frame_statistics": {
            "total_frames": doc.summary.total_frames, "eof_clean": doc.summary.eof_clean,
            "parse_errors": sum(bool(frame.parse_error) for frame in doc.frames),
            "done_frames": sum(frame.is_done_sentinel for frame in doc.frames),
            "ttft_ms": doc.summary.timing.get("ttft_effective_ms"), "latency_ms": doc.summary.timing.get("total_ms"),
        },
    }


def _collect_trace_secrets(doc: Any) -> set[str]:
    return _collect_secrets((
        doc.header.request, doc.header.response_meta, doc.summary.assembled,
        [(frame.raw_wire, frame.norm, frame.parse_error) for frame in doc.frames],
    ))


def _report_redactor(secrets: set[str], *reports: Any) -> _Redactor:
    for report in reports:
        for probe in report.results:
            for doc in probe.traces:
                secrets.update(_collect_trace_secrets(doc))
    return _Redactor(secrets)


class ToolRegistry:
    """Expose the MCP tool catalogue and convert results into text content blocks."""

    def __init__(self, timeout: float, allow_private_urls: bool) -> None:
        self.timeout = timeout
        self.allow_private_urls = allow_private_urls

    def list_tools(self) -> list[dict[str, Any]]:
        return _TOOLS

    def _run_doctor(
        self, url: str, model: str | None, profile: str, key: str | None, *, protocol: str = "openai",
    ) -> Any:
        from inferdiff.canary import run_doctor

        options: dict[str, Any] = {
            "base_url": url, "model": model, "profile": profile,
            "headers": _doctor_headers(protocol, url, key), "timeout": self.timeout,
        }
        if protocol != "openai":
            options["protocol"] = protocol
        if self.allow_private_urls:
            return run_doctor(**options)

        # http.client resolves each new connection separately. Enforce the policy
        # on the actual destination as well as on the initial hostname lookup.
        global _AUDIT_HOOK_INSTALLED
        if not _AUDIT_HOOK_INSTALLED:
            sys.addaudithook(_audit_connection)
            _AUDIT_HOOK_INSTALLED = True
        guard = _PUBLIC_CONNECTIONS_ONLY.set(True)
        try:
            return run_doctor(**options)
        finally:
            _PUBLIC_CONNECTIONS_ONLY.reset(guard)

    def _doctor(self, arguments: dict[str, str], secrets: set[str], protocol: str) -> dict[str, Any]:
        url = arguments["url"]
        report_path = Path(arguments["report_path"]) if "report_path" in arguments else None
        if report_path is not None:
            if report_path.suffix.lower() != ".html":
                raise _InputError("report_path must end in .html.")
            _validate_report_destination(report_path, _Redactor(secrets))
        _validate_endpoint(url, self.allow_private_urls)
        key = _resolve_key(arguments)
        report = self._run_doctor(
            url, arguments.get("model"), arguments.get("profile", "quick"), key, protocol=protocol,
        )
        redactor = _report_redactor(secrets, report)
        data = redactor.value(_doctor_data(report))
        if report_path is not None:
            _validate_report_destination(report_path, redactor)
            _write_report(report_path, data)
            data["report_path"] = str(report_path)
        return _text_result(data)

    def _compare(self, arguments: dict[str, str], secrets: set[str], protocol: str) -> dict[str, Any]:
        url_a, url_b = arguments["url_a"], arguments["url_b"]
        _validate_endpoint(url_a, self.allow_private_urls)
        _validate_endpoint(url_b, self.allow_private_urls)
        a_key, b_key = _resolve_key(arguments, "_a"), _resolve_key(arguments, "_b")
        profile = arguments.get("profile", "quick")
        a_report = self._run_doctor(
            url_a, arguments.get("model_a", arguments.get("model")), profile, a_key, protocol=protocol,
        )
        b_report = self._run_doctor(
            url_b, arguments.get("model_b", arguments.get("model")), profile, b_key, protocol=protocol,
        )
        redactor = _report_redactor(secrets, a_report, b_report)
        data = redactor.value(_comparison_data(a_report, b_report, redactor))
        return _text_result(data, _comparison_markdown(data))

    def _rank(self, arguments: dict[str, Any], secrets: set[str]) -> dict[str, Any]:
        targets = arguments["endpoints"]
        profile = arguments.get("profile", "quick")
        for target in targets:
            _validate_endpoint(target["base_url"], self.allow_private_urls)
        keys = [_resolve_key(target) for target in targets]

        reports = []
        rankings = []
        for target, key in zip(targets, keys, strict=True):
            report = self._run_doctor(target["base_url"], target["model"], profile, key)
            reports.append(report)
            rankings.append({
                "label": target["label"],
                "target_url": _without_url_secrets(report.target_url),
                "model": report.model,
                "grade": report.grade,
                "p0_count": report.p0_count,
                "p0_breaches": [
                    {"probe_id": probe.probe_id, "code": probe.code} for probe in report.results
                    if probe.status == "FAIL" and probe.severity == "P0"
                ],
                "ttft_ms": _median(
                    doc.summary.timing.get("ttft_effective_ms") for probe in report.results for doc in probe.traces
                ),
                "latency_ms": sum(probe.duration_ms for probe in report.results),
            })

        rankings.sort(key=_rank_key)
        for rank, row in enumerate(rankings, start=1):
            row["rank"] = rank
            row["ttft_ms"] = _rounded(row["ttft_ms"])
            row["latency_ms"] = _rounded(row["latency_ms"])
        redactor = _report_redactor(secrets, *reports)
        data = redactor.value({"profile": profile, "rankings": rankings})
        data["markdown"] = _leaderboard(data["rankings"])
        return _text_result(data, data["markdown"])

    def _offline(self, name: str, arguments: dict[str, str], secrets: set[str]) -> dict[str, Any]:
        from inferdiff.detectors import audit_trace
        from inferdiff.schema import load_trace

        path = Path(arguments["trace_path"])
        if not path.name.lower().endswith(".trace.jsonl"):
            raise _InputError("trace_path must end in .trace.jsonl.")
        if not path.is_file():
            raise _InputError("trace_path must identify an existing local file.")
        doc = load_trace(path)
        findings = audit_trace(doc)
        secrets.update(_collect_trace_secrets(doc))
        redactor = _Redactor(secrets)
        if name == "audit_trace_file":
            return _text_result(redactor.value(_audit_data(doc, findings)))

        from inferdiff.exporter import render_github_issue

        # Scrub before rendering too, so clipping and shell quoting can't hide
        # an otherwise recognizable credential from the final redaction pass.
        safe_header = replace(
            doc.header, label=redactor.text(doc.header.label), dialect=redactor.text(doc.header.dialect),
            request=redactor.value(doc.header.request),
            response_meta=redactor.value(doc.header.response_meta),
        )
        safe_summary = replace(
            doc.summary, assembled=redactor.value(doc.summary.assembled), timing=redactor.value(doc.summary.timing),
        )
        safe_frames = doc.frames.copy()
        for seq in {item.frame_seq for item in findings if item.frame_seq is not None and 0 <= item.frame_seq < len(safe_frames)}:
            frame = safe_frames[seq]
            safe_frames[seq] = replace(
                frame, sse_event=redactor.value(frame.sse_event),
                parse_error=redactor.value(frame.parse_error), norm=redactor.value(frame.norm),
            )
        safe_doc = replace(doc, header=safe_header, summary=safe_summary, frames=safe_frames)
        safe_findings = [replace(finding, message=redactor.text(finding.message)) for finding in findings]
        markdown = redactor.text(render_github_issue(
            safe_doc, audit_findings=safe_findings, before_path=redactor.text(path.name),
            include_body=False, include_wire=False,
        ))
        return _text_result({"markdown": markdown, "line_count": len(markdown.splitlines())}, markdown)

    def call(self, name: str, arguments: Any) -> dict[str, Any]:
        if not isinstance(name, str) or name not in _TOOL_SCHEMAS:
            return _tool_error("Unknown tool.")
        try:
            arguments = _validated_object(_TOOL_SCHEMAS[name], arguments)
            if name == "audit_sse_text":
                dialect = arguments.get("dialect", "auto")
                if dialect not in SSE_DIALECTS:
                    raise _InputError("dialect must be auto, openai-chat, openai-responses, anthropic, or gemini.")
                # The auditor constructs evidence from fixed field names and frame numbers.
                return _text_result(audit_sse_text(arguments["text"], dialect))
            secrets = _collect_secrets(arguments)
            if name in ("doctor_endpoint", "compare_endpoints"):
                protocol = arguments.get("protocol", "openai")
                if (error := _live_protocol_error(protocol, secrets)) is not None:
                    return error
                live_tool = self._doctor if name == "doctor_endpoint" else self._compare
                return live_tool(arguments, secrets, protocol)
            if name == "rank_endpoints":
                return self._rank(arguments, secrets)
            if name == "probe_catalog":
                return _text_result({"probes": PROBE_CATALOG})
            if name == "replay_trace_bundle":
                baseline = Path(arguments["baseline_dir"]) if "baseline_dir" in arguments else None
                data = replay_trace_bundle(
                    Path(arguments["path"]), baseline, collect_secrets=_collect_secrets, secrets=secrets,
                )
                return _text_result(_Redactor(secrets).value(data))
            if name == "inspect_proxy_status":
                return _text_result(inspect_proxy_status(
                    arguments.get("proxy_url", DEFAULT_PROXY_URL), arguments.get("event_id"),
                    arguments.get("breaches_only", False), timeout=self.timeout,
                    redact=lambda data, source: _Redactor(secrets | _collect_secrets((data, source))).value(data),
                ))
            if name == "generate_ci_config":
                return _text_result(generate_ci_config(
                    arguments["target"], arguments.get("endpoint", DEFAULT_CI_ENDPOINT),
                    arguments.get("model", DEFAULT_CI_MODEL), arguments.get("profile", "quick"),
                    redact=_Redactor(secrets).text,
                ))
            if name == "render_badge_svg":
                return _text_result(render_badge_svg(
                    arguments["summary"], arguments.get("label", DEFAULT_BADGE_LABEL), redact=_Redactor(secrets).text,
                ))
            return self._offline(name, arguments, secrets)
        except ProxyError as exc:
            return _proxy_error(exc.code, str(exc))
        except (_InputError, CIConfigError, BadgeError) as exc:
            if name == "inspect_proxy_status":
                return _proxy_error("invalid_arguments", str(exc))
            return _tool_error(str(exc))
        except ImportError:
            return _tool_error("The installed inferdiff package is unavailable or incompatible. Install inferdiff >= 0.1.1.")
        except Exception:
            if name in ("doctor_endpoint", "compare_endpoints", "rank_endpoints"):
                return _tool_error("inferdiff could not run the endpoint checks. Verify the endpoint, model, and authentication.")
            if name == "audit_sse_text":
                return _tool_error("Could not audit the pasted stream. Check the SSE or trace JSONL format.")
            if name == "inspect_proxy_status":
                return _proxy_error("proxy_inspection_failed", "Could not inspect the local proxy.")
            if name == "generate_ci_config":
                return _tool_error("Could not generate the CI configuration.")
            if name == "render_badge_svg":
                return _tool_error("Could not render the badge.")
            return _tool_error("inferdiff could not read or process the trace. Verify its format and permissions.")
