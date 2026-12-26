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
from dataclasses import dataclass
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
from sandbox_score.sandbox_score import (  # noqa: E402
    MAX_INPUT_RANGE_SIZE,
    ScoreResult,
    sandbox_score,
)

# Exit codes for main(). Distinguishing these three matters for anyone
# scripting/CI-ing this tool: a live run audit found that a mid-pipeline
# failure (bad decompile, bad provider, etc.) and a genuine full success
# both returned exit 0 -- the only difference was text inside the report
# -- so a caller checking $? alone couldn't tell a failed investigation
# from a successful one.
EXIT_OK = 0
EXIT_USAGE_ERROR = 2  # bad CLI arguments (argparse itself, or our own checks)
EXIT_PIPELINE_STOPPED = 3  # a report WAS written, but the pipeline didn't
# complete (decompile/investigate failed, or scoring was refused) -- see
# the report for which stage and why.


class CliError(Exception):
    """Raised for any failure the CLI should report cleanly (no traceback
    dump) rather than let bubble up as an unhandled exception."""


@dataclass
class RunOutcome:
    """What a pipeline run produced, plus whether it actually completed.

    report is always populated (and always already written to disk) --
    completed distinguishes a genuine full success from a cleanly-reported
    mid-pipeline stop, which the report text alone previously left only to
    convention ("Pipeline stopped" substring), with nothing structured for
    main() to key an exit code off of.
    """

    report: str
    completed: bool


def run(
    apk_path: str,
    oracle_module: str,
    out_path: str,
    provider_id: str = "claude-code",
    input_range=range(0, 20001),
) -> RunOutcome:
    """Runs the full pipeline once and writes the Markdown report to
    out_path. Returns a RunOutcome (report text + whether it completed),
    for callers/tests that don't want to re-read the file.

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
            completed=False,
        )

    try:
        provider = make_provider(provider_id)
        investigation = investigate(source_dir, PROMPT_TEMPLATE, provider)
    except Exception as exc:
        return _write_and_return(
            out_path,
            _failure_report("investigating the decompiled source", exc, meta, started),
            completed=False,
        )

    score: ScoreResult = sandbox_score(
        investigation.reconstructed_function, oracle_module, input_range
    )
    # sandbox_score never raises, even on bad/hostile Kotlin or an
    # oversized input_range -- a low/zero score, a compile failure, or a
    # refused oversized range are all valid, *reportable* results (the
    # tool did its job and said so honestly), not pipeline failures.
    # completed=True reflects that we reached a full report with a score
    # section, regardless of what that score says -- "the investigation
    # scored badly" and "the tool crashed before investigating" are
    # different things, and only the latter should change the exit code.

    meta["duration_s"] = round(time.monotonic() - started, 1)
    report = generate_report(investigation, score, meta)
    return _write_and_return(out_path, report, completed=True)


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


def _write_and_return(out_path: str, report: str, completed: bool) -> RunOutcome:
    # The "always write a report" guarantee used to only hold by accident:
    # on a successful (or jadx-reached) run, jadx's own `-d work_dir` call
    # happens to create work_dir's parent as a side effect, and work_dir's
    # parent is usually the same directory as out_path's parent -- so the
    # directory existed by the time this ran. An independent review found
    # the gap this left: when the pipeline fails *before* jadx ever runs
    # (e.g. a typo'd --apk path, the most ordinary mistake there is) and
    # --out points into a not-yet-created directory (e.g. scripted/CI use
    # like --out results/run-42/report.md before results/run-42/ exists),
    # that side effect never happens and this write raised FileNotFoundError
    # -- uncaught, past main()'s own last-resort handler, with NO report
    # written at all. Same bug class as the stage-level "always writes a
    # report" fixes elsewhere in this file, just one level further out.
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(report)
    return RunOutcome(report=report, completed=completed)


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
        help=(
            "start:stop for the verification input range (default 0:20001; "
            f"max {MAX_INPUT_RANGE_SIZE} values)"
        ),
    )
    args = parser.parse_args(argv)

    try:
        start, stop = (int(p) for p in args.input_range.split(":"))
    except ValueError:
        print(f"error: --input-range must be START:STOP, got {args.input_range!r}", file=sys.stderr)
        return EXIT_USAGE_ERROR

    # Reject an oversized range here too, before touching the APK at all:
    # a live code trace found --input-range parsed straight from CLI text
    # with no upper bound, then immediately materialized as a Python list
    # and joined into one stdin string, in THIS process's memory, before
    # any sandboxing applies. sandbox_score() also refuses this (returning
    # a reportable ScoreResult rather than raising, for anyone calling it
    # directly), but failing fast here avoids wasting a real decompile +
    # AI-investigation call on a request we're going to refuse anyway.
    if stop - start > MAX_INPUT_RANGE_SIZE:
        print(
            f"error: --input-range covers {stop - start} values, which exceeds "
            f"the {MAX_INPUT_RANGE_SIZE} limit (materializing this many values "
            "in memory before any sandboxing applies is a host-memory-exhaustion "
            "risk). Use a smaller range.",
            file=sys.stderr,
        )
        return EXIT_USAGE_ERROR

    try:
        outcome = run(args.apk, args.oracle, args.out, args.provider, range(start, stop))
    except Exception as exc:  # noqa: BLE001 - last-resort CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Report written to {args.out}")
    if not outcome.completed:
        print(
            "note: the pipeline stopped before producing a full result -- see "
            "the report's \"Pipeline stopped\" section for which stage and why.",
            file=sys.stderr,
        )
        return EXIT_PIPELINE_STOPPED
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
