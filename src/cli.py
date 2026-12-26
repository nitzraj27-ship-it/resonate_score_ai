"""resonate_score_ai: orchestrator CLI.

Chains the three modules into one command:

    decompile_and_filter
      -> investigate (with a pluggable AttackerProvider)
      -> sandbox_score
      -> generate_report

This file is intentionally hand-written glue: it's small, has no real
design decisions left to make (those live in contracts.md), and ties
together three independently-built, independently-tested modules. See
docs/02_contracts.md for the original interface agreement and
docs/04_roadmap.md for the 2-day MVP scope this implements.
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

from decompile_filter import decompile_and_filter  # noqa: E402
from investigate import (  # noqa: E402
    PROMPT_TEMPLATE,
    escape_markdown_text,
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

    Every stage's failure -- expected (DecompileError/InvestigationError)
    or not (anything else: a bad --provider value, a pathologically long
    filename, any other bug) -- is caught and turned into a report that
    still gets written. An independent security review found two real
    ways the previous version broke this guarantee (an unrecognized
    provider id, and an unusually long APK filename both raised past
    every try/except here, so NO report was written at all for a very
    plausible user mistake) -- each stage below is now wrapped broadly,
    not just for the one exception type each stage happens to document.
    """
    started = time.monotonic()
    meta = {
        # Only the filename, not the full path: an independent security
        # review found the full --apk argument (often an absolute,
        # scripted path in practice) flowed unmodified into the report,
        # disclosing the HOST machine's directory layout (usernames,
        # client/project folder names) -- information about where this
        # tool happened to run, not about the APK being analyzed.
        "apk": Path(apk_path).name,
        "provider": provider_id,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }

    work_dir = str(Path(out_path).resolve().parent / f".{Path(apk_path).stem}_work")

    try:
        source_dir = decompile_and_filter(apk_path, work_dir)
    except Exception as exc:
        return _write_and_return(
            out_path,
            _failure_report("decompiling the APK", exc, meta, started),
        )

    try:
        provider = make_provider(provider_id)
        investigation = investigate(source_dir, PROMPT_TEMPLATE, provider)
    except Exception as exc:
        return _write_and_return(
            out_path,
            _failure_report("investigating the decompiled source", exc, meta, started),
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
        f"- **APK:** `{escape_markdown_text(str(meta['apk']))}`\n"
        f"- **Provider:** {escape_markdown_text(str(meta['provider']))}\n"
        f"- **Date:** {meta['date']}\n"
        f"- **Duration:** {meta['duration_s']}s\n\n"
        f"## Pipeline stopped\n\n"
        f"Failed while **{stage}**: `{escape_markdown_text(str(exc))}`\n"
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
