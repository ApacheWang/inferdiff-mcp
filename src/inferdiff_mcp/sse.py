"""Audit pasted streaming events without opening files or using a transport."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from itertools import chain
import json
from typing import Any

from .offline import PROBE_CATALOG


SSE_DIALECTS = ("auto", "openai-chat", "openai-responses", "anthropic", "gemini")
_TRACE_DIALECTS = {"anthropic-messages": "anthropic", "gemini-sse": "gemini"}
_ANTHROPIC_EVENTS = {
    "message_start", "content_block_start", "content_block_delta", "content_block_stop",
    "message_delta", "message_stop",
}
_CHECKS = {entry["id"]: entry["code"] for entry in PROBE_CATALOG}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _objects(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _reject_constant(_: str) -> Any:
    raise ValueError("Invalid JSON constant.")


def _load_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _has_replacement(value: Any) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and "\ufffd" in item:
            return True
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
    return False


@dataclass(frozen=True)
class _Frame:
    event: str
    payload: dict[str, Any]
    malformed: bool = False
    corrupt: bool = False
    done: bool = False

    @property
    def kind(self) -> str:
        kind = self.payload.get("type")
        return kind if isinstance(kind, str) else self.event


def _wire_frame(event: str, data: str) -> _Frame:
    corrupt = "\ufffd" in event or "\ufffd" in data
    if data.strip() == "[DONE]":
        return _Frame(event, {}, corrupt=corrupt, done=True)
    payload = _load_object(data)
    return _Frame(event, payload or {}, payload is None, corrupt or _has_replacement(payload))


def _lines(text: str) -> list[str]:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _sse_frames(text: str) -> Iterator[_Frame]:
    event = ""
    data: list[str] = []
    # A paste can omit the last blank line. The JSON payload is still inspectable.
    for line in chain(_lines(text), ("",)):
        if not line:
            if data:
                yield _wire_frame(event, "\n".join(data))
            data.clear()
            event = ""
            continue
        field_name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field_name == "data":
            data.append(value)
        elif field_name == "event":
            event = value


def _request_body(value: dict[str, Any]) -> dict[str, Any]:
    request = _object(value.get("request")) or value
    body = request.get("body")
    return body if isinstance(body, dict) else request


def _recorded_frame(record: dict[str, Any]) -> _Frame:
    event, wire = record.get("sse_event"), record.get("raw_wire")
    event = event if isinstance(event, str) else ""
    wire = wire if isinstance(wire, str) else ""
    events = list(_sse_frames(wire))
    if len(events) == 1:
        frame = events[0]
        if not frame.event:
            frame = replace(frame, event=event)
    elif not events and record.get("is_done_sentinel") is True and not wire:
        frame = _Frame(event, {}, done=True)
    else:
        frame = _wire_frame(event, wire)
    parse_error = record.get("parse_error")
    corrupt = frame.corrupt or "\ufffd" in wire or "\ufffd" in frame.event or parse_error in (
        "invalid_utf8", "invalid_unicode_surrogate",
    )
    return replace(frame, malformed=frame.malformed or bool(parse_error), corrupt=corrupt)


def _read_input(text: str) -> tuple[list[_Frame], str | None, dict[str, Any]]:
    frames: list[_Frame] = []
    request: dict[str, Any] = {}
    dialect = None
    if text.removeprefix("\ufeff").lstrip().startswith("{"):
        for line in _lines(text):
            if not line.strip():
                continue
            record = _load_object(line)
            kind = record.get("type", record.get("record")) if record else None
            if kind == "header":
                declared = record.get("dialect")
                if isinstance(declared, str):
                    dialect = _TRACE_DIALECTS.get(declared, declared)
                request = _request_body(record)
            elif kind == "frame":
                frames.append(_recorded_frame(record))
            elif kind != "summary":
                frames.append(_wire_frame("", line))
    else:
        for frame in _sse_frames(text):
            if frame.kind == "request" or frame.event == "request":
                request = _request_body(frame.payload)
            else:
                frames.append(frame)
    return frames, dialect, request


def _infer_dialect(frames: list[_Frame]) -> str:
    for frame in frames:
        if frame.kind.startswith("response."):
            return "openai-responses"
        if frame.kind in _ANTHROPIC_EVENTS:
            return "anthropic"
        if "candidates" in frame.payload or "usageMetadata" in frame.payload:
            return "gemini"
        if "choices" in frame.payload:
            return "openai-chat"
    return "openai-chat" if any(frame.done for frame in frames) else "unknown"


class _Findings:
    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], dict[str, Any]] = {}

    def add(self, check: str, message: str, *, frame: int | None = None,
            snippet: str = "", severity: str = "P0") -> None:
        # Text and snippets are fixed protocol descriptions. No pasted string
        # can reach either output, even if a credential is split across events.
        finding = {"id": check, "code": _CHECKS[check], "severity": severity, "message": message}
        if frame is not None:
            finding["frame"] = frame
        if snippet:
            finding["snippet"] = snippet
        self.entries.setdefault((check, message), finding)


@dataclass
class _Arguments:
    fragments: list[str] = field(default_factory=list)
    snapshots: list[str] = field(default_factory=list)
    identity: str | None = None
    initial: str | None = None

    def invalid(self) -> bool:
        values = self.snapshots.copy()
        if self.fragments:
            values.append("".join(self.fragments))
        if not values and self.initial is not None:
            values.append(self.initial)
        return not values or any(_load_object(value) is None for value in values)


def _chat(frames: list[_Frame], request: dict[str, Any], findings: _Findings) -> None:
    slots: dict[tuple[int, int], _Arguments] = {}
    tools: list[tuple[int, _Arguments]] = []
    successful: dict[int, int] = {}
    usage = False
    include_usage = _object(request.get("stream_options")).get("include_usage") is True
    for number, frame in enumerate(frames, 1):
        if frame.done:
            break
        payload = frame.payload
        include_usage |= _object(payload.get("stream_options")).get("include_usage") is True
        counts = _object(payload.get("usage"))
        usage |= all(_count(counts.get(key)) is not None for key in ("prompt_tokens", "completion_tokens"))
        for position, choice in enumerate(_objects(payload.get("choices"))):
            index = _count(choice.get("index"))
            index = position if index is None else index
            reason = choice.get("finish_reason")
            if reason in ("stop", "tool_calls", "function_call", "completed"):
                successful[index] = number
            elif isinstance(reason, str):
                successful.pop(index, None)
            delta = _object(choice.get("delta"))
            incoming = list(_objects(delta.get("tool_calls")))
            if isinstance(delta.get("function_call"), dict):
                incoming.append({"index": 0, "function": delta["function_call"]})
            seen: set[int] = set()
            for tool_position, tool in enumerate(incoming):
                slot = _count(tool.get("index"))
                slot = tool_position if slot is None else slot
                slot_key = (index, slot)
                args = slots.get(slot_key)
                identity = tool.get("id")
                identity = identity if isinstance(identity, str) and identity else None
                collision = slot in seen or (args is not None and args.identity and identity
                                             and args.identity != identity)
                if collision:
                    findings.add("C5", "Distinct tool calls share an index.", frame=number,
                                 snippet="choices[].delta.tool_calls[].index repeats")
                if args is None or collision:
                    args = slots[slot_key] = _Arguments()
                    tools.append((index, args))
                if identity is not None:
                    args.identity = identity
                fragment = _object(tool.get("function")).get("arguments")
                if isinstance(fragment, str):
                    args.fragments.append(fragment)
                seen.add(slot)
    for index, args in tools:
        if index in successful and args.invalid():
            findings.add("C1", "A successful finish concealed incomplete or invalid tool JSON.",
                         frame=successful[index], snippet="choices[].finish_reason + tool_calls[].function.arguments")
    if include_usage and not usage:
        findings.add("C4", "The request enabled include_usage but no usage frame reported token counts.",
                     snippet="stream_options.include_usage = true", severity="P1")


def _responses(frames: list[_Frame], findings: _Findings) -> None:
    slots: dict[int, _Arguments] = {}
    identities: dict[str, _Arguments] = {}
    tools: list[_Arguments] = []
    completed = None

    def arguments(output_index: Any, item_id: Any, number: int) -> _Arguments:
        index = _count(output_index)
        identity = item_id if isinstance(item_id, str) and item_id else None
        by_slot = slots.get(index) if index is not None else None
        by_id = identities.get(identity) if identity is not None else None
        if by_slot and by_slot.identity and identity and by_slot.identity != identity:
            findings.add("C5", "Distinct tool calls share an index.", frame=number,
                         snippet="output_index repeats across different function call items")
            by_slot = None
        args = by_id or by_slot
        if index is None and identity is None and len(tools) == 1:
            args = tools[0]
        if args is None:
            args = _Arguments()
            tools.append(args)
        if index is not None:
            slots[index] = args
        if identity is not None:
            identities[identity] = args
            args.identity = identity
        return args

    def item_snapshot(item: dict[str, Any], index: Any, number: int, *, initial: bool = False) -> None:
        if item.get("type") != "function_call":
            return
        args = arguments(index, item.get("id"), number)
        snapshot = item.get("arguments")
        if isinstance(snapshot, str):
            if initial:
                args.initial = snapshot
            else:
                args.snapshots.append(snapshot)

    for number, frame in enumerate(frames, 1):
        kind, payload = frame.kind, frame.payload
        index = payload.get("output_index")
        if kind in ("response.output_item.added", "response.output_item.done"):
            item_snapshot(_object(payload.get("item")), index, number, initial=kind.endswith(".added"))
        elif kind in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
            args = arguments(index, payload.get("item_id"), number)
            if kind.endswith(".delta"):
                fragment = payload.get("delta")
                args.fragments.append(fragment if isinstance(fragment, str) else "")
            else:
                snapshot = payload.get("arguments")
                args.snapshots.append(snapshot if isinstance(snapshot, str) else "")
        elif kind in ("response.completed", "response.incomplete", "response.failed"):
            response = _object(payload.get("response"))
            for position, item in enumerate(_objects(response.get("output"))):
                item_snapshot(item, position, number)
            if kind == "response.completed" or response.get("status") == "completed":
                completed = number
            break

    if completed is not None and any(args.invalid() for args in tools):
        findings.add("C1", "A completed response concealed incomplete or invalid tool JSON.",
                     frame=completed, snippet="response.completed + function_call.arguments")


def _anthropic(frames: list[_Frame], request: dict[str, Any], findings: _Findings) -> None:
    phase = "start"
    blocks: set[int] = set()
    open_blocks: set[int] = set()
    tools: dict[int, list[str]] = {}
    initial_inputs: set[int] = set()
    stop_reason = None
    finish_frame = None
    output_tokens = None
    streamed_delta = False

    for number, frame in enumerate(frames, 1):
        kind, payload = frame.kind, frame.payload
        if frame.event and frame.event != kind:
            findings.add("C9", "The SSE event name disagrees with the JSON event type.", frame=number)
        if kind == "error":
            findings.add("C9", "The stream sent an in-band error.", frame=number)
        if kind not in _ANTHROPIC_EVENTS:
            continue
        if phase == "stopped":
            findings.add("C9", "A message event arrived after message_stop.", frame=number)
        elif kind == "message_start":
            if phase != "start":
                findings.add("C9", "message_start arrived out of order.", frame=number)
            else:
                phase = "blocks"
                if not isinstance(payload.get("message"), dict):
                    findings.add("C9", "message_start did not contain a message object.", frame=number)
        elif kind.startswith("content_block_"):
            index = _count(payload.get("index"))
            if phase != "blocks" or index is None:
                findings.add("C9", "A content block event arrived out of order or had an invalid index.",
                             frame=number)
            elif kind == "content_block_start":
                block = _object(payload.get("content_block"))
                if index in blocks:
                    findings.add("C9", "Content blocks share an index.", frame=number,
                                 snippet="content_block_start.index repeats")
                    continue
                blocks.add(index)
                open_blocks.add(index)
                if block.get("type") in ("tool_use", "server_tool_use"):
                    tools[index] = []
                    if isinstance(block.get("input"), dict):
                        initial_inputs.add(index)
            elif index not in open_blocks:
                findings.add("C9", "A content block delta or stop arrived without an open block.", frame=number)
            elif kind == "content_block_stop":
                open_blocks.remove(index)
            else:
                delta = _object(payload.get("delta"))
                streamed_delta |= bool(delta)
                if delta.get("type") == "input_json_delta":
                    fragment = delta.get("partial_json")
                    if index not in tools or not isinstance(fragment, str):
                        findings.add("C9", "Invalid tool input_json_delta.", frame=number)
                    elif fragment:
                        tools[index].append(fragment)
        elif kind == "message_delta":
            if phase == "start" or open_blocks:
                findings.add("C9", "message_delta arrived outside the completed content block sequence.",
                             frame=number)
            phase = "delta"
            reason = _object(payload.get("delta")).get("stop_reason")
            if isinstance(reason, str) and reason:
                if stop_reason is not None and stop_reason != reason:
                    findings.add("C9", "The stream changed its declared stop_reason.", frame=number)
                stop_reason, finish_frame = reason, number
            usage = _object(payload.get("usage"))
            if "output_tokens" in usage:
                count = _count(usage["output_tokens"])
                if count is None or (output_tokens is not None and count < output_tokens):
                    findings.add("C9", "message_delta output token counts are invalid or decreasing.",
                                 frame=number)
                else:
                    output_tokens = count
        elif kind == "message_stop":
            if phase != "delta":
                findings.add("C9", "message_stop arrived before message_delta.", frame=number)
            phase = "stopped"

    if phase != "stopped" or open_blocks or stop_reason is None:
        findings.add("C9", "The stream ended without a complete message lifecycle.")
    if streamed_delta and not output_tokens:
        findings.add("C9", "Streamed content did not have a positive output token count.",
                     snippet="message_delta.usage.output_tokens")
    if stop_reason in ("end_turn", "tool_use", "stop_sequence"):
        if any(_load_object("".join(args)) is None if args else index not in initial_inputs
               for index, args in tools.items()):
            findings.add("C9", "A successful stop_reason concealed incomplete or invalid tool input JSON.",
                         frame=finish_frame, snippet="message_delta.delta.stop_reason + input_json_delta.partial_json")
        budget = _count(request.get("max_tokens"))
        if budget and output_tokens is not None and output_tokens >= budget:
            findings.add("C9", "Output reached max_tokens with a successful stop_reason.",
                         frame=finish_frame, snippet="message_delta.usage.output_tokens >= max_tokens")


def _gemini(frames: list[_Frame], request: dict[str, Any], findings: _Findings) -> None:
    final_usage: dict[str, Any] = {}
    finished: dict[int, str] = {}
    invalid_tool_inputs: set[int] = set()
    visible_output = False
    for number, frame in enumerate(frames, 1):
        if frame.done:
            continue
        if frame.payload.get("error") is not None:
            findings.add("C10", "The stream sent an in-band error.", frame=number)
        final_usage = _object(frame.payload.get("usageMetadata"))
        for position, candidate in enumerate(_objects(frame.payload.get("candidates"))):
            index = _count(candidate.get("index"))
            index = position if index is None else index
            reason = candidate.get("finishReason")
            if isinstance(reason, str) and reason:
                if index in finished and finished[index] != reason:
                    findings.add("C10", "A candidate's finishReason changed after it stopped.", frame=number)
                finished[index] = reason
            for part in _objects(_object(candidate.get("content")).get("parts")):
                visible_output |= part.get("thought") is not True and any(
                    key not in ("thought", "thoughtSignature") and value not in (None, "")
                    for key, value in part.items()
                )
                call = _object(part.get("functionCall"))
                if "args" in call and not isinstance(call["args"], dict):
                    raw = call["args"]
                    if not isinstance(raw, str) or _load_object(raw) is None:
                        invalid_tool_inputs.add(index)
    if not finished:
        findings.add("C10", "No Gemini candidate reported a finishReason.")
    elif any(finished.get(index) == "STOP" for index in invalid_tool_inputs):
        findings.add("C10", "finishReason=STOP concealed incomplete or invalid tool input JSON.",
                     snippet="candidates[].finishReason + functionCall.args")

    usage_fields = ("promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount", "totalTokenCount")
    prompt, output, thoughts, total = (_count(final_usage.get(key)) for key in usage_fields)
    if prompt is None or total is None:
        findings.add("C10", "The final Gemini frame did not report valid prompt and total token counts.",
                     snippet="usageMetadata.promptTokenCount + usageMetadata.totalTokenCount")
    elif any(key in final_usage and _count(final_usage[key]) is None for key in usage_fields):
        findings.add("C10", "Gemini usageMetadata contains an invalid token count.")
    elif total < prompt + (output or 0) or (visible_output and not output):
        findings.add("C10", "Gemini usageMetadata is inconsistent with candidate output.",
                     snippet="usageMetadata.candidatesTokenCount + usageMetadata.totalTokenCount")
    budget = _count(_object(request.get("generationConfig")).get("maxOutputTokens"))
    if budget and "STOP" in finished.values() and (output or 0) + (thoughts or 0) >= budget:
        findings.add("C10", "Output reached maxOutputTokens with finishReason=STOP.",
                     snippet="usageMetadata + generationConfig.maxOutputTokens")


def _issue_markdown(protocol: str, grade: str, frame_count: int, findings: list[dict[str, Any]]) -> str:
    lines = ["### Streaming contract audit", "", f"Protocol: {protocol} | Grade: {grade} | Frames: {frame_count}", ""]
    for finding in findings[:20]:
        location = f" (frame {finding['frame']})" if "frame" in finding else ""
        evidence = f" `{finding['snippet']}`" if "snippet" in finding else ""
        lines.append(f"- **{finding['severity']} {finding['id']}**{location} {finding['message']}{evidence}")
    if not findings:
        lines.append("No streaming contract breaches detected.")
    elif len(findings) > 20:
        lines.append(f"- {len(findings) - 20} additional findings are available in the audit result.")
    return "\n".join(lines)


def audit_sse_text(text: str, dialect: str = "auto") -> dict[str, Any]:
    """Check pasted SSE or inferdiff JSONL and return a payload-free issue summary."""
    frames, declared, request = _read_input(text)
    protocol = dialect
    if dialect == "auto":
        protocol = declared if declared in SSE_DIALECTS[1:] else _infer_dialect(frames)
    elif dialect not in SSE_DIALECTS:
        raise ValueError("Unsupported SSE dialect.")

    findings = _Findings()
    if not frames:
        findings.add("D4", "No SSE data frames found.")
    elif protocol == "unknown":
        findings.add("D4", "The pasted frames do not identify a supported SSE dialect.")
    parse_check = {"anthropic": "C9", "gemini": "C10"}.get(protocol, "D4")
    unicode_check = "C10" if protocol == "gemini" else "C6"
    for number, frame in enumerate(frames, 1):
        if frame.corrupt:
            findings.add(unicode_check, "U+FFFD replacement character or invalid Unicode in the wire frame.",
                         frame=number, snippet="SSE data contains a Unicode replacement")
        elif frame.malformed:
            findings.add(parse_check, "The SSE data frame is not a complete JSON object.", frame=number)

    if frames:
        if protocol == "openai-chat":
            _chat(frames, request, findings)
        elif protocol == "openai-responses":
            _responses(frames, findings)
        elif protocol == "anthropic":
            _anthropic(frames, request, findings)
        elif protocol == "gemini":
            _gemini(frames, request, findings)
    entries = list(findings.entries.values())
    if any(finding["severity"] == "P0" for finding in entries):
        grade = "F"
    else:
        warnings = len({finding["id"] for finding in entries if finding["severity"] == "P1"})
        grade = ("A", "B", "C")[min(2, warnings)]
    return {
        "grade": grade, "protocol": protocol, "frame_count": len(frames), "findings": entries,
        "issue_markdown": _issue_markdown(protocol, grade, len(frames), entries),
    }
