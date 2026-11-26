"""JSON-RPC messages and MCP version negotiation over binary stdio."""

from __future__ import annotations

import json
import math
from typing import Any, BinaryIO

from . import __version__
from .resources import InvalidTraceURI, TraceResources
from .tools import ToolRegistry, safe_request_id


SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26")
METHODS = frozenset({
    "initialize", "ping", "tools/list", "tools/call", "prompts/list", "prompts/get",
    "resources/list", "resources/read",
})
PROMPT_NAME = "verify_streaming_contract"
PROMPT_DESCRIPTION = "Guide an inferdiff streaming endpoint check, comparison, or trace review."
PROMPT_TEXT = (
    "Consult probe_catalog to choose a profile. Use doctor_endpoint to check a streaming endpoint. "
    "Ask for its URL and model if needed. For authentication, ask for the name of "
    "an environment variable configured in the MCP server process. Use compare_endpoints "
    "when the user provides a baseline and a candidate, or rank_endpoints for a leaderboard. "
    "Use audit_sse_text for pasted streams. For local recordings, use audit_trace_file for details "
    "or replay_trace_bundle to check for regressions. "
    "Use export_issue_report if the user requests a shareable repro. "
    "Summarize the P0 findings and cite the relevant checks and timing measurements."
)


def _error(request_id: str | int | None, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _result(request_id: str | int | None, data: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": data}


def _reject_constant(_: str) -> Any:
    raise ValueError("Non-JSON numeric constant")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Number out of range")
    return number


def _encode(message: Any) -> bytes:
    # ASCII escapes preserve Unicode data (including escaped surrogates) without
    # turning a character in a JSON string into a transport delimiter.
    return json.dumps(message, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"


class Session:
    """Dispatch client messages for a single MCP stdio connection."""

    def __init__(self, tools: ToolRegistry, resources: TraceResources | None = None) -> None:
        self.tools = tools
        self.resources = resources if resources is not None else TraceResources(None)
        self.version: str | None = None
        self.initialized = False

    def handle_frame(self, frame: bytes) -> bytes | None:
        try:
            message = json.loads(
                frame.decode("utf-8"),
                parse_constant=_reject_constant,
                parse_float=_finite_float,
            )
        except (ValueError, RecursionError):
            return _encode(_error(None, -32700, "Parse error"))

        if isinstance(message, list):
            if not message or self.version != SUPPORTED_VERSIONS[-1]:
                return _encode(_error(None, -32600, "Invalid Request"))
            responses = []
            for item in message:
                response = self._handle_message(item, batched=True)
                if response is not None:
                    responses.append(response)
            return _encode(responses) if responses else None

        response = self._handle_message(message)
        return _encode(response) if response is not None else None

    def _handle_message(self, message: Any, *, batched: bool = False) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Invalid Request")

        has_id = "id" in message
        request_id = message.get("id")
        if has_id and type(request_id) not in (int, str):
            return _error(None, -32600, "Invalid Request")

        method = message.get("method")
        if not isinstance(method, str):
            # Responses are one-way messages. This server does not issue client requests.
            if has_id and "method" not in message and (("result" in message) != ("error" in message)):
                return None
            return _error(None, -32600, "Invalid Request")

        params = message.get("params", {})
        if not has_id:
            if method == "notifications/initialized" and self.version and isinstance(params, dict):
                self.initialized = True
            return None

        request_id = safe_request_id(request_id, params)
        if request_id is None:
            return _error(None, -32600, "Invalid Request")
        if method not in METHODS:
            return _error(request_id, -32601, "Method not found")
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params")
        if method == "ping":
            return _result(request_id, {})
        if method == "initialize":
            if self.version is not None or batched:
                return _error(request_id, -32600, "Invalid Request")
            return self._initialize(request_id, params)
        if not self.initialized:
            return _error(request_id, -32002, "Server not initialized")

        try:
            data = self._dispatch(method, params)
            if data is None:
                return _error(request_id, -32602, "Invalid params")
            return _result(request_id, data)
        except InvalidTraceURI:
            return _error(request_id, -32602, "Invalid resource URI")
        except (FileNotFoundError, NotADirectoryError):
            return _error(request_id, -32002, "Resource not found")
        except Exception:
            # Dependency errors may contain endpoint URLs, credentials, or response bodies.
            return _error(request_id, -32603, "Internal error")

    def _initialize(self, request_id: str | int | None, params: dict[str, Any]) -> dict[str, Any]:
        version = params.get("protocolVersion")
        client = params.get("clientInfo")
        if (
            not isinstance(version, str)
            or not isinstance(params.get("capabilities"), dict)
            or not isinstance(client, dict)
            or not all(isinstance(client.get(field), str) for field in ("name", "version"))
        ):
            return _error(request_id, -32602, "Invalid params")

        self.version = version if version in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[-1]
        return _result(request_id, {
            "protocolVersion": self.version,
            "capabilities": {"tools": {}, "prompts": {}, "resources": {}},
            "serverInfo": {"name": "inferdiff-mcp", "version": __version__},
        })

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if method == "resources/list":
            return None if "cursor" in params else {"resources": self.resources.list()}
        if method == "resources/read":
            uri = params.get("uri")
            if isinstance(uri, str):
                return {"contents": [self.resources.read(uri)]}
            return None
        if method == "tools/list":
            return None if "cursor" in params else {"tools": self.tools.list_tools()}
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if isinstance(name, str) and isinstance(arguments, dict):
                return self.tools.call(name, arguments)
            return None
        if method == "prompts/list":
            if "cursor" in params:
                return None
            return {"prompts": [{"name": PROMPT_NAME, "description": PROMPT_DESCRIPTION}]}
        if params.get("name") == PROMPT_NAME and params.get("arguments", {}) == {}:
            return {
                "description": PROMPT_DESCRIPTION,
                "messages": [{"role": "user", "content": {"type": "text", "text": PROMPT_TEXT}}],
            }
        return None


def serve_stdio(
    reader: BinaryIO, writer: BinaryIO, tools: ToolRegistry, resources: TraceResources | None = None,
) -> None:
    """Read a UTF-8 JSON message per line and flush each response promptly."""
    session = Session(tools, resources)
    for frame in reader:
        try:
            response = session.handle_frame(frame)
        except Exception:
            response = _encode(_error(None, -32603, "Internal error"))
        if response is not None:
            writer.write(response)
            writer.flush()
