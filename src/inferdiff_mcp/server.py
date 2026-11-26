"""Command-line entry point for the MCP stdio server."""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from . import __version__


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse can interpolate raw command-line arguments into its errors.
        self.print_usage(sys.stderr)
        self.exit(2, "inferdiff-mcp: invalid command-line arguments\n")


def _timeout(value: str) -> float:
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("expected a positive number of seconds")
    return timeout


def main(argv: Sequence[str] | None = None) -> int:
    parser = _ArgumentParser(prog="inferdiff-mcp", description="Verify streaming LLM API contracts over MCP stdio.")
    parser.add_argument(
        "--allow-private-urls",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="allow localhost and private network endpoints (default: enabled)",
    )
    parser.add_argument("--timeout", type=_timeout, default=30.0, metavar="SECONDS", help="upstream request timeout")
    parser.add_argument("--trace-dir", type=Path, metavar="DIR", help="expose trace summaries from this directory as MCP resources")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    previous_log_level = logging.root.manager.disable
    try:
        # The transport owns stdout. Dependency output can include wire data,
        # so route ordinary prints, warnings and logging away from both pipes.
        logging.disable(sys.maxsize)
        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
            from .protocol import serve_stdio
            from .resources import TraceResources
            from .tools import ToolRegistry

            tools = ToolRegistry(timeout=args.timeout, allow_private_urls=args.allow_private_urls)
            serve_stdio(reader, writer, tools, TraceResources(args.trace_dir))
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except Exception:
        print("inferdiff-mcp: stdio server stopped unexpectedly", file=sys.stderr)
        return 1
    finally:
        logging.disable(previous_log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
