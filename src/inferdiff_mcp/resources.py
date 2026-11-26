"""Read-only MCP resources for local inferdiff traces."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
from typing import Any, BinaryIO, TYPE_CHECKING
from urllib.parse import quote, unquote

from .offline import TRACE_SUFFIX, _is_link, iter_trace_files
from .tools import _Redactor, _audit_data, _collect_secrets, _collect_trace_secrets

if TYPE_CHECKING:
    from inferdiff.schema import TraceDocument


_PREFIX = "inferdiff://traces/"
_MIME_TYPE = "application/json"


class InvalidTraceURI(ValueError):
    """A resource URI that is unsafe or outside the trace namespace."""


def _relative_parts(relative: str) -> list[str]:
    parts = relative.split("/")
    if not parts[-1].lower().endswith(TRACE_SUFFIX) or any(
        part in ("", ".", "..") or part.endswith((".", " ")) or ":" in part or "\\" in part
        or any(ord(char) < 32 or ord(char) == 127 for char in part)
        for part in parts
    ):
        raise InvalidTraceURI
    return parts


def _load_open_trace(source: BinaryIO) -> TraceDocument:
    from inferdiff import schema

    # The upstream loader only takes filenames. Decode the confined open
    # handle directly so an unredacted trace never needs a disk snapshot.
    records = [schema.strict_json_loads(line) for raw in source if (line := raw.decode("utf-8").strip())]
    if len(records) < 2 or any(not isinstance(record, dict) for record in records):
        raise schema.TraceSchemaError("Expected trace header, frames, and summary.")
    header, *frames, summary = records
    if (header.get("type") != "header" or header.get("schema_version") != schema.SCHEMA_VERSION
            or summary.get("type") != "summary"):
        raise schema.TraceSchemaError("Invalid trace header or summary.")

    def fields(record: dict[str, Any], required: dict[str, type]) -> dict[str, Any]:
        return {name: schema._require_type(record, name, kind, "trace resource") for name, kind in required.items()}

    def optional(record: dict[str, Any], allowed: dict[str, type]) -> None:
        fields(record, {name: kind for name, kind in allowed.items() if record.get(name) is not None})

    header_fields = fields(header, {
        "trace_id": str, "recorded_at_utc": str, "dialect": str, "request": dict, "response_meta": dict,
    })
    label = header.get("label", "")
    dialect = header_fields["dialect"]
    if not isinstance(label, str) or dialect not in schema.VALID_DIALECTS:
        raise schema.TraceSchemaError("Invalid trace label or dialect.")
    request = header_fields["request"]
    optional(request, {"body": dict, "effective_params": dict})
    if "url" in request:
        fields(request, {"url": str})
    if not request.get("effective_params") and isinstance(request.get("body"), dict):
        request["effective_params"] = schema.extract_effective_params(request["body"], dialect)
    optional(request.get("effective_params") or {}, {"stop_conditions": list})
    fields(header_fields["response_meta"], {"status_code": int})

    summary_fields = fields(summary, {"eof_clean": bool, "total_frames": int, "timing": dict, "assembled": dict})
    if summary_fields["total_frames"] != len(frames) or any(
        value is not None and not schema.is_finite_number(value) for value in summary_fields["timing"].values()
    ):
        raise schema.TraceSchemaError("Invalid trace frame count or timing.")
    assembled = summary_fields["assembled"]
    optional(assembled, {
        "content_text": str, "reasoning_text": str, "finish_reason": str, "terminal_status": str,
        "tool_calls": list, "reported_usage": dict, "protocol_violations": list,
        "content_utf8_bytes": int, "observed_delta_frames": int,
    })
    if any(not schema.is_finite_number(assembled[key]) or assembled[key] < 0
           for key in ("content_utf8_bytes", "observed_delta_frames") if assembled.get(key) is not None):
        raise schema.TraceSchemaError("Invalid trace payload counts.")
    for tool_call in assembled.get("tool_calls") or []:
        if not isinstance(tool_call, dict):
            raise schema.TraceSchemaError("Invalid trace tool call.")
        optional(tool_call, {"raw_arguments": str, "name": str, "json_valid": bool})

    validate_backend = getattr(schema, "validate_backend_probe", None)
    for record in (header, summary):
        optional(record, {"backend_probe": dict})
        if validate_backend is not None:
            validate_backend(record.get("backend_probe"), "trace resource")

    trace_frames = []
    for seq, record in enumerate(frames):
        frame = fields(record, {
            "seq": int, "t_rel_ms": float, "dt_ms": float, "raw_wire": str, "is_done_sentinel": bool, "norm": dict,
        })
        if record.get("type") != "frame" or frame["seq"] != seq:
            raise schema.TraceSchemaError("Invalid trace frame sequence.")
        optional(record, {"sse_event": str, "parse_error": str})
        norm = frame["norm"]
        optional(norm, {"tool_deltas": list, "usage": dict})
        if any(not isinstance(delta, dict) for delta in norm.get("tool_deltas") or []):
            raise schema.TraceSchemaError("Invalid trace tool delta.")
        trace_frames.append(schema.TraceFrame(
            **frame, sse_event=record.get("sse_event"), parse_error=record.get("parse_error"),
        ))

    return schema.TraceDocument(
        header=schema.TraceHeader(**header_fields, label=label, backend_probe=header.get("backend_probe")),
        frames=trace_frames,
        summary=schema.TraceSummary(**summary_fields, backend_probe=summary.get("backend_probe")),
    )


def _windows_open_path(source: BinaryIO) -> Path:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    size = final_path(msvcrt.get_osfhandle(source.fileno()), buffer, len(buffer), 0)
    if not 0 < size < len(buffer):
        raise FileNotFoundError
    name = buffer.value
    if name.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + name[8:])
    return Path(name.removeprefix("\\\\?\\"))


def _load_confined_trace(root: Path, parts: list[str]) -> TraceDocument:
    if os.name == "nt":
        # Reject junctions, symlinks and devices. Check the opened handle too,
        # in case a directory entry changed after we checked its attributes.
        path = root
        for index, part in enumerate(parts):
            path /= part
            info = path.lstat()
            expected_mode = stat.S_ISREG if index == len(parts) - 1 else stat.S_ISDIR
            if _is_link(info) or not expected_mode(info.st_mode):
                raise FileNotFoundError
        resolved = path.resolve(strict=True)
        if resolved.parts[:len(root.parts)] != root.parts:
            raise FileNotFoundError
        with path.open("rb") as source:
            if _windows_open_path(source).parts != resolved.parts:
                raise FileNotFoundError
            return _load_open_trace(source)

    # Open each POSIX component relative to its parent descriptor so that a
    # symlink substituted during lookup cannot redirect the actual read.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(root.anchor, flags | os.O_DIRECTORY)
        stack.callback(os.close, directory)
        for part in (*root.parts[1:], *parts[:-1]):
            directory = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FileNotFoundError
        with os.fdopen(fd, "rb", closefd=False) as source:
            return _load_open_trace(source)


class TraceResources:
    def __init__(self, directory: Path | None) -> None:
        self.root = directory.resolve() if directory is not None else None

    def list(self) -> list[dict[str, str]]:
        if self.root is None:
            return []
        try:
            info = self.root.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return []
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            return []
        redactor = _Redactor(_collect_secrets(None))
        resources = []
        for path in iter_trace_files(self.root):
            relative = path.relative_to(self.root).as_posix()
            if redactor.text(relative) != relative:
                continue
            try:
                _relative_parts(relative)
                if path.resolve(strict=True).parts != path.parts:
                    continue
                uri = _PREFIX + quote(relative)
            except (FileNotFoundError, NotADirectoryError, InvalidTraceURI, UnicodeError):
                continue
            resources.append({"uri": uri, "name": relative, "mimeType": _MIME_TYPE})
        return sorted(resources, key=lambda item: item["name"])

    def read(self, uri: str) -> dict[str, str]:
        from inferdiff.detectors import audit_trace

        if not uri.startswith(_PREFIX):
            raise InvalidTraceURI
        try:
            relative = unquote(uri[len(_PREFIX):], errors="strict")
            if uri != _PREFIX + quote(relative):
                raise InvalidTraceURI
        except UnicodeError:
            raise InvalidTraceURI from None
        parts = _relative_parts(relative)
        if _Redactor(_collect_secrets(None)).text(relative) != relative:
            raise InvalidTraceURI
        if self.root is None:
            raise FileNotFoundError
        doc = _load_confined_trace(self.root, parts)
        redactor = _Redactor(_collect_trace_secrets(doc))
        if redactor.text(relative) != relative:
            raise InvalidTraceURI

        keys = ("detector_id", "code", "severity")
        findings = sorted({tuple(getattr(finding, key) for key in keys) for finding in audit_trace(doc)})
        audit = _audit_data(doc, [])
        summary = redactor.value({
            "dialect": audit["dialect"],
            "http_status": audit["http_status"],
            "frame_statistics": audit["frame_statistics"],
            "findings": [dict(zip(keys, finding, strict=True)) for finding in findings],
        })
        return {"uri": uri, "mimeType": _MIME_TYPE, "text": json.dumps(summary, allow_nan=False, separators=(",", ":"))}
