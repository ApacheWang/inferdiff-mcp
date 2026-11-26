"""Read-only MCP resources for local inferdiff traces."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
from shutil import copyfileobj
import stat
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO
from urllib.parse import quote, unquote

from .offline import TRACE_SUFFIX, _is_link, iter_trace_files
from .tools import _Redactor, _audit_data, _collect_secrets, _collect_trace_secrets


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


def _load_open_trace(source: BinaryIO) -> Any:
    from inferdiff.schema import load_trace

    # Both supported versions expose a path-based parser. Give it a private
    # copy of the opened file so it cannot reopen a newly redirected path.
    with TemporaryDirectory(prefix="inferdiff-mcp-resource-") as directory:
        snapshot = Path(directory) / ("resource" + TRACE_SUFFIX)
        with snapshot.open("wb") as destination:
            copyfileobj(source, destination)
        return load_trace(snapshot)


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


def _load_confined_trace(root: Path, parts: list[str]) -> Any:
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
