"""resonate_score_ai: orchestrator CLI (Task E).

Chains the three contract modules into one command:

    decompile_and_filter (Task A)
      -> investigate (Task C, with a pluggable AttackerProvider)
      -> sandbox_score (Task B)
      -> generate_report (Task C)

This file is intentionally hand-written glue, not agent-generated: it's
small, has no real design decisions left to make (those live in
contracts.md), and ties together three independently-built, independently
-tested modules. See docs/02_contracts.md for the original interface
agreement and docs/04_roadmap.md for the 2-day MVP scope this implements.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Make src/ importable whether this is run as `python src/cli.py` or
# installed; the three contract packages live as siblings of this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from decompile_filter import DecompileError, decompile_and_filter  # noqa: E402
from investigate import (  # noqa: E402
    InvestigationError,
    PROMPT_TEMPLATE,
    generate_report,
    investigate,
    make_provider,
)
from sandbox_score.sandbox_score import ScoreResult, sandbox_score  # noqa: E402


class CliError(Exception):
    """Raised for any failure the CLI should report cleanly (no traceback
    dump) rather than let bubble up as an unhandled exception."""


def run(
    apk_path: str,
    oracle_module: str,
    out_path: str,
    provider_id: str = "claude-code",
    input_range=range(0, 20001),
) -> str:
    """Runs the full pipeline once and writes the Markdown report to
    out_path. Returns the report text too, for callers/tests that don't
    want to re-read the file.

    Each stage's failure is caught and turned into a report that still
    gets written -- a tool that can't produce *a* report when stage 2 or
    3 fails is less useful than one that reports exactly where it stopped
    and why. Only a bug in this glue code itself should raise.
    """
    started = time.monotonic()
    meta = {
        "apk": apk_path,
        "provider": provider_id,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }

    work_dir = str(Path(out_path).resolve().parent / f".{Path(apk_path).stem}_work")

    try:
        source_dir = decompile_and_filter(apk_path, work_dir)
    except DecompileError as exc:
        return _write_and_return(
            out_path,
            _failure_report("decompile_and_filter (Task A)", exc, meta, started),
        )

    provider = make_provider(provider_id)
    try:
        investigation = investigate(source_dir, PROMPT_TEMPLATE, provider)
    except InvestigationError as exc:
        return _write_and_return(
            out_path,
            _failure_report("investigate (Task C)", exc, meta, started),
        )

    score: ScoreResult = sandbox_score(
        investigation.reconstructed_function, oracle_module, input_range
    )
    # sandbox_score never raises on bad/hostile Kotlin -- a broken
    # reconstruction is a valid, reportable result, not an error to catch.

    meta["duration_s"] = round(time.monotonic() - started, 1)
    report = generate_report(investigation, score, meta)
    return _write_and_return(out_path, report)


def _failure_report(stage: str, exc: Exception, meta: dict, started: float) -> str:
    meta = {**meta, "duration_s": round(time.monotonic() - started, 1)}
    return (
        f"# Exposure Report\n\n"
        f"## Meta\n\n"
        f"- **APK:** `{meta['apk']}`\n"
        f"- **Provider:** {meta['provider']}\n"
        f"- **Date:** {meta['date']}\n"
        f"- **Duration:** {meta['duration_s']}s\n\n"
        f"## Pipeline stopped\n\n"
        f"Failed at **{stage}**: `{exc}`\n"
    )


def _write_and_return(out_path: str, report: str) -> str:
    Path(out_path).write_text(report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="resonate_score_ai",
        description=(
            "Given a developer's own signed Android APK, decompile it, have "
            "an AI agent investigate it, verify what it found by compiling "
            "and running the reconstruction, and produce an exposure report."
        ),
    )
    parser.add_argument("--apk", required=True, help="Path to the signed release APK")
    parser.add_argument(
        "--oracle",
        required=True,
        help=(
            "Dotted module name or .py file path exposing the real "
            "function (named `oracle`, or the sole top-level function) "
            "to verify the AI's reconstruction against."
        ),
    )
    parser.add_argument("--out", default="report.md", help="Where to write the Markdown report")
    parser.add_argument(
        "--provider",
        default="claude-code",
        help="AttackerProvider id: claude-code | codex | claude-api | local:<model>",
    )
    parser.add_argument(
        "--input-range",
        default="0:20001",
        help="start:stop for the verification input range (default 0:20001)",
    )
    args = parser.parse_args(argv)

    try:
        start, stop = (int(p) for p in args.input_range.split(":"))
    except ValueError:
        print(f"error: --input-range must be START:STOP, got {args.input_range!r}", file=sys.stderr)
        return 2

    try:
        run(args.apk, args.oracle, args.out, args.provider, range(start, stop))
    except Exception as exc:  # noqa: BLE001 - last-resort CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Report written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
