"""Render a portable SVG from the public fields of an inferdiff doctor summary."""

from __future__ import annotations

import re
from collections.abc import Callable
from html import escape, unescape
from typing import Any
from unicodedata import east_asian_width
from urllib.parse import unquote, urlsplit


DEFAULT_BADGE_LABEL = "inferdiff"
_MAX_LABEL_LENGTH = 48
_GRADES = {
    "A+": ("PASS", "#047857"),
    "A": ("PASS", "#047857"),
    "B": ("WARN", "#b45309"),
    "C": ("WARN", "#b45309"),
    "F": ("FAIL", "#be123c"),
}
_SENSITIVE_LABEL = re.compile(
    r"//|\\|\b[a-z]:/|\b(?:https?|ftp|file|mailto):|"
    r"\b[a-z0-9-]+\.[a-z]{2,}\b|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b|"
    r"\[[a-f0-9:]*:[a-f0-9:]+\]|\blocalhost\b|"
    r"\b(?:bearer|basic)\s+\S|"
    r"\b(?:api[ _-]?key|authorization|credentials?|password|secret|(?:access[ _-]?)?token)\s*[:=]|"
    r"\b(?:glpat-|hf_|npm_|shpat_|sk_live_|sk_test_|pypi-)[a-z0-9_-]+",
    re.IGNORECASE,
)


class BadgeError(ValueError):
    """Invalid doctor summary with a message safe to return to the caller."""


def _upstream_hosts(summary: dict[str, Any]) -> set[str]:
    hosts = set()
    for field in ("target_url", "chat_url"):
        url = summary.get(field)
        if isinstance(url, str):
            try:
                host = urlsplit(url).hostname
            except ValueError:
                continue
            if host:
                hosts.add(host.casefold())
    return hosts


def _safe_label(label: str, summary: dict[str, Any], redact: Callable[[str], str]) -> str:
    label = label.strip()
    if not label or not label.isprintable():
        return DEFAULT_BADGE_LABEL
    hosts = _upstream_hosts(summary)
    candidate = label
    # Check before clipping so a credential cannot be rendered as a truncated prefix.
    for _ in range(4):
        folded = candidate.casefold()
        if _SENSITIVE_LABEL.search(candidate) or any(host in folded for host in hosts) or redact(candidate) != candidate:
            return DEFAULT_BADGE_LABEL
        decoded = unescape(unquote(candidate))
        if decoded == candidate:
            return label if len(label) <= _MAX_LABEL_LENGTH else label[:_MAX_LABEL_LENGTH - 1] + "…"
        candidate = decoded
    return DEFAULT_BADGE_LABEL


def render_badge_svg(summary: dict[str, Any], label: str, *, redact: Callable[[str], str]) -> dict[str, Any]:
    """Render the grade and a safe display label without copying probe data."""
    grade = summary.get("grade")
    if not isinstance(grade, str) or grade not in _GRADES:
        raise BadgeError("summary.grade must be A+, A, B, C, or F.")
    status, color = _GRADES[grade]
    label = _safe_label(label, summary, redact)
    caption = f"{grade} · {status}"
    label_width = 14 + sum(14 if east_asian_width(char) in {"W", "F"} else 7 for char in label)
    status_width = 14 + 7 * len(caption)
    width = label_width + status_width
    title = escape(f"{label} | {caption}")
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="20" '
        f'viewBox="0 0 {width} 20" role="img" aria-label="{title}">\n'
        f'  <title>{title}</title>\n'
        f'  <clipPath id="shield"><rect width="{width}" height="20" rx="3"/></clipPath>\n'
        '  <g clip-path="url(#shield)">\n'
        f'    <rect width="{label_width}" height="20" fill="#374151"/>\n'
        f'    <rect x="{label_width}" width="{status_width}" height="20" fill="{color}"/>\n'
        '  </g>\n'
        '  <g fill="#fff" font-family="ui-monospace,Consolas,monospace" font-size="11" text-anchor="middle">\n'
        f'    <text x="{label_width / 2:g}" y="14">{escape(label)}</text>\n'
        f'    <text x="{label_width + status_width / 2:g}" y="14">{escape(caption)}</text>\n'
        '  </g>\n'
        '</svg>\n'
    )
    return {"svg": svg, "byte_length": len(svg.encode("utf-8")), "grade": grade, "status": status}
