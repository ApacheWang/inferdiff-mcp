"""Offline trace regressions and the inferdiff probe catalog."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
import os
from pathlib import Path
from shutil import copyfile
import stat
from tempfile import TemporaryDirectory
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from inferdiff.detectors import Finding
    from inferdiff.schema import TraceDocument


TRACE_SUFFIX = ".trace.jsonl"
_BREACH_SEVERITIES = frozenset({"P0", "P1"})
_DIFF_SECTIONS = ("NEW_BREACHES", "FIXED_BREACHES", "UNCHANGED")

# Keep the complete catalog available with older inferdiff releases, too.
PROBE_CATALOG = [
    {"id": probe_id, "code": code, "severity": severity,
     "recommended_profile": profile, "description": description}
    for probe_id, code, severity, profile, description in (
        ("C1", "TOOL_CALL_BUDGET_CLIP", "P0", "quick",
         "A tight token budget cuts off a tool call while the stream reports successful completion."),
        ("C2", "REASONING_STARVATION_GUARD", "P0", "relay",
         "The model spends its output budget on reasoning and silently returns no visible answer."),
        ("C3", "FIXED_BUDGET_HONOR", "P1", "full",
         "A stream with ignore_eos enabled and no stop sequence misses its fixed token budget."),
        ("C4", "STREAM_INCLUDE_USAGE_CONTRACT", "P1", "quick",
         "An include_usage stream drops or misorders its usage frame or undercounts prompt and tool-schema tokens."),
        ("C5", "INITIAL_ROLE_AND_TOOL_INDEX", "P1", "quick",
         "The wire stream omits the initial assistant role or sends missing or invalid tool-call indices."),
        ("C6", "UTF8_MULTIBYTE_INTEGRITY", "P0", "quick",
         "Chunking corrupts or drops multibyte text such as CJK characters or a trailing emoji."),
        ("C7", "FAKE_STREAMING_BUFFER", "P1", "quick",
         "The endpoint buffers an ostensibly incremental stream and delivers its payload in a late burst."),
        ("C8", "SEED_AND_RELAY_DRIFT", "P2", "relay",
         "Repeated seeded requests drift in backend model, fingerprint, tokenization, or output."),
        ("C9", "anthropic_stream_contract", "P0", "quick",
         "Anthropic Messages streams violate event ordering, report a false successful token cutoff, "
         "or misreport output usage. Requires inferdiff with the Anthropic protocol enabled."),
        ("C10", "gemini_stream_contract", "P0", "quick",
         "Gemini streams violate MAX_TOKENS or usage accounting or corrupt multibyte text. "
         "Requires inferdiff with the Gemini protocol enabled."),
        ("D1", "UNCLOSED_TOOL_CALL_SUCCESS", "P0", "quick",
         "A successful finish conceals malformed, inconsistent, or unfinished tool-call arguments."),
        ("D2", "GHOST_BUDGET_EMPTY_OUTPUT", "P0", "relay",
         "HTTP 200 reports consumed tokens or completion with no visible content or tools."),
        ("D3", "SILENT_SHORT_GENERATION", "P1", "full",
         "A recording with ignore_eos enabled and no effective stop generated fewer tokens than requested."),
        ("D4", "STREAM_PREMATURE_EOF", "P0", "quick",
         "A successful HTTP stream ends prematurely, violates terminal-event ordering, or uses an invalid 2xx status."),
        ("D5", "BENCHMARK_ILLUSION_ALERT", "P1", "replay",
         "A large speedup coincides with increased cache use, collapsed output, or bursty delivery in paired traces."),
        ("D6", "PAGE_CACHE_WARM_ILLUSION", "P1", "replay",
         "Prefill shows large logical reads with zero physical reads, suggesting a warm page cache or buffered I/O. "
         "P1 requires correlated cache activity. P2 indicates an unverified source."),
        ("D7", "LOOKUP_HIT_PREFETCH_DROP", "P1", "replay",
         "Backend counters show failed cache delivery or cache hits coinciding with quota rejects or dropped events."),
        ("D8", "OFFLOAD_SLOWER_THAN_RECOMPUTE", "P1", "replay",
         "Backend counters show fragmented offload reads or a TTFT regression with storage contention or amplification."),
    )
]


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def iter_trace_files(root: Path) -> Iterator[Path]:
    """Find regular trace files without descending into symlinks or reparse points."""
    if root.drive.startswith("\\\\"):
        raise ValueError("Trace bundles must be on a local path.")
    directories = [root]
    while directories:
        directory = directories.pop()
        info = directory.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if _is_link(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    directories.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode) and entry.name.lower().endswith(TRACE_SUFFIX):
                    yield Path(entry.path)


def _trace_paths(path: Path, *, directory_only: bool = False) -> dict[str, Path]:
    if path.drive.startswith("\\\\"):
        raise ValueError("Trace bundles must be on a local path.")
    info = path.lstat()
    if not _is_link(info):
        if stat.S_ISDIR(info.st_mode):
            return {file.relative_to(path).as_posix(): file for file in iter_trace_files(path)}
        if not directory_only and stat.S_ISREG(info.st_mode) and path.name.lower().endswith(TRACE_SUFFIX):
            return {path.name: path}
    if directory_only:
        raise ValueError("The baseline must be a directory of trace files.")
    raise ValueError("The input must be a trace file or a directory of trace files.")


def _breach(name: str, finding: Finding) -> dict[str, str]:
    return {"trace": name, "detector_id": finding.detector_id, "code": finding.code, "severity": finding.severity}


def _native_diff(run_replay: Callable[..., Any], current: dict[str, Path], baseline: dict[str, Path],
                 observe: Callable[[TraceDocument], None]) -> dict[str, list[dict[str, str]]]:
    sections: dict[str, list[dict[str, str]]] = {section: [] for section in _DIFF_SECTIONS}
    names = {name: f"{index:08d}{TRACE_SUFFIX}" for index, name in enumerate(sorted(current.keys() | baseline.keys()))}
    if not names:
        return sections
    originals = {alias: name for name, alias in names.items()}

    # The native API traverses its own inputs. Stage the vetted paths in a private
    # directory so its traversal is limited to these regular files and names.
    with TemporaryDirectory(prefix="inferdiff-mcp-replay-") as directory:
        root = Path(directory)
        for bundle, files in (("current", current), ("baseline", baseline)):
            target = root / bundle
            target.mkdir()
            for name, source in files.items():
                copyfile(source, target / names[name])

        if current and baseline:
            report = run_replay(root / "current", baseline=root / "baseline")
            for section, breaches in report.regression.sections():
                sections[section] = [_breach(originals[entry.trace], entry.finding) for entry in breaches
                                     if entry.finding.severity in _BREACH_SEVERITIES]
        else:
            bundle, section = ("current", "NEW_BREACHES") if current else ("baseline", "FIXED_BREACHES")
            report = run_replay(root / bundle)
            sections[section] = [_breach(originals[trace.name], finding) for trace in report.traces
                                 for finding in trace.findings if finding.severity in _BREACH_SEVERITIES]
        for trace in (*report.traces, *report.baseline_traces):
            observe(trace.doc)
    return sections


def _audit_diff(current: dict[str, Path], baseline: dict[str, Path],
                observe: Callable[[TraceDocument], None]) -> dict[str, list[dict[str, str]]]:
    from inferdiff.detectors import audit_trace, detect_d5
    from inferdiff.schema import load_trace

    def load(path: Path | None) -> TraceDocument | None:
        if path is None:
            return None
        doc = load_trace(path)
        observe(doc)
        return doc

    def counts(doc: TraceDocument | None) -> Counter[tuple[str, str, str, int]]:
        breaches = Counter()
        if doc is not None:
            for finding in audit_trace(doc):
                if finding.severity in _BREACH_SEVERITIES:
                    # D1 may report one breach per tool call. Match its stable
                    # tool index across traces, independent of streamed chunks.
                    index = finding.evidence.get("tool_index") if finding.detector_id == "D1" else None
                    breaches[finding.detector_id, finding.code, finding.severity, index if type(index) is int else -1] += 1
        return breaches

    sections: dict[str, list[dict[str, str]]] = {section: [] for section in _DIFF_SECTIONS}
    for name in sorted(current.keys() | baseline.keys()):
        before, after = load(baseline.get(name)), load(current.get(name))
        old, new = counts(before), counts(after)
        for section, breaches in zip(_DIFF_SECTIONS, (new - old, old - new, old & new)):
            sections[section].extend({"trace": name, "detector_id": detector_id, "code": code, "severity": severity}
                                     for detector_id, code, severity, _ in breaches.elements())
        if before is not None and after is not None:
            sections["NEW_BREACHES"].extend(_breach(name, finding) for finding in detect_d5(before, after)
                                            if finding.severity in _BREACH_SEVERITIES)
    return sections


def replay_trace_bundle(path: Path, baseline_dir: Path | None, *, collect_secrets: Callable[[Any], set[str]],
                        secrets: set[str]) -> dict[str, list[dict[str, str]]]:
    """Run current detectors on local recordings and report only breach identities."""
    current = _trace_paths(path)
    baseline = _trace_paths(baseline_dir, directory_only=True) if baseline_dir is not None else {}

    def observe(doc: TraceDocument) -> None:
        secrets.update(collect_secrets((doc.header.request, doc.header.response_meta, doc.summary.assembled,
                                       [(frame.norm, frame.raw_wire) for frame in doc.frames])))

    try:
        from inferdiff.replay import run_replay
    except ImportError:
        sections = _audit_diff(current, baseline, observe)
    else:
        sections = _native_diff(run_replay, current, baseline, observe)
    for entries in sections.values():
        entries.sort(key=lambda entry: (entry["trace"], entry["detector_id"], entry["code"], entry["severity"]))
    return sections
