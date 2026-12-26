"""Regression tests for cli.py (the orchestrator), covering real bugs an
independent security review found and that were fixed on this branch:

  1. An unrecognized --provider value, or a pathologically long APK
     filename, used to crash past every except clause in run() and
     write NO report at all -- contradicting the tool's own stated
     "always produce a report" design.
  2. A hardcoded internal build-process label ("Task A"/"Task C") used
     to be embedded directly in the user-facing Markdown report whenever
     the pipeline failed early.
  3. The full --apk path (often an absolute, scripted path in practice)
     used to flow unmodified into the report, disclosing the HOST
     machine's directory layout rather than just the APK's filename.

Uses a real jadx + javac/jar toolchain (same technique as
tests/decompile_filter/test_jadx_integration.py) for a genuine decompile
step, and MockProvider for the AI step so these tests don't need network
access or a real `claude`/`codex` CLI.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import cli  # noqa: E402
from investigate.providers import MockProvider  # noqa: E402

JADX_AVAILABLE = shutil.which("jadx") is not None
JAVAC_AVAILABLE = shutil.which("javac") is not None and shutil.which("jar") is not None

pytestmark = pytest.mark.skipif(
    not (JADX_AVAILABLE and JAVAC_AVAILABLE),
    reason="requires a real `jadx` plus a JDK (`javac`/`jar`) on PATH",
)

_ORACLE_SOURCE = """
def oracle(x: int) -> int:
    return x + 1
"""

_CANNED_RESPONSE = """
## SECRETS
None found

## RECONSTRUCTED_FUNCTION
```kotlin
fun solve(x: Int): Int = x + 1
```

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
Simple function, high confidence.
"""


def _build_fake_apk(tmp_path: Path) -> Path:
    src_dir = tmp_path / "src_build"
    src_dir.mkdir()
    (src_dir / "Hello.java").write_text(
        "public class Hello { public static int solve(int x) { return x + 1; } }"
    )
    subprocess.run(["javac", "Hello.java"], cwd=src_dir, check=True, capture_output=True)
    apk_path = tmp_path / "app-release.apk"
    subprocess.run(
        ["jar", "cf", str(apk_path), "Hello.class"], cwd=src_dir, check=True, capture_output=True
    )
    return apk_path


def _oracle_path(tmp_path: Path) -> Path:
    oracle_path = tmp_path / "oracle.py"
    oracle_path.write_text(_ORACLE_SOURCE)
    return oracle_path


def test_bad_provider_id_still_produces_a_written_report(tmp_path, monkeypatch):
    apk_path = _build_fake_apk(tmp_path)
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    outcome = cli.run(
        str(apk_path), str(oracle_path), str(out_path), provider_id="totally-unknown-provider"
    )

    assert out_path.exists(), "a report must be written even for a bad --provider value"
    assert outcome.completed is False, "a mid-pipeline stop must not be reported as completed"
    assert "Pipeline stopped" in outcome.report
    assert "Unknown provider id" in outcome.report
    assert out_path.read_text() == outcome.report


def test_pathologically_long_apk_name_still_produces_a_written_report(tmp_path):
    long_name = "a" * 240 + ".apk"
    long_apk_path = tmp_path / long_name
    long_apk_path.write_bytes(b"not a real apk, just needs to exist")
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    outcome = cli.run(str(long_apk_path), str(oracle_path), str(out_path))

    assert out_path.exists(), "a report must be written even for a pathological filename"
    assert outcome.completed is False
    assert "Pipeline stopped" in outcome.report


def test_failure_report_never_contains_internal_task_labels(tmp_path):
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    outcome = cli.run(str(tmp_path / "does_not_exist.apk"), str(oracle_path), str(out_path))

    assert outcome.completed is False
    assert "Task A" not in outcome.report
    assert "Task B" not in outcome.report
    assert "Task C" not in outcome.report
    assert "contract" not in outcome.report.lower()


def test_report_shows_only_apk_basename_not_full_host_path(tmp_path, monkeypatch):
    apk_path = _build_fake_apk(tmp_path)
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    monkeypatch.setattr(cli, "make_provider", lambda provider_id: MockProvider(_CANNED_RESPONSE))

    outcome = cli.run(str(apk_path), str(oracle_path), str(out_path))

    assert outcome.completed is True
    assert "app-release.apk" in outcome.report
    # the full absolute path (specifically its parent directory names)
    # must not appear in the report, only the filename
    assert str(apk_path.parent) not in outcome.report


def test_successful_run_end_to_end_with_mock_provider(tmp_path, monkeypatch):
    apk_path = _build_fake_apk(tmp_path)
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    monkeypatch.setattr(cli, "make_provider", lambda provider_id: MockProvider(_CANNED_RESPONSE))

    outcome = cli.run(str(apk_path), str(oracle_path), str(out_path), input_range=range(0, 20))

    assert outcome.completed is True
    assert "# Exposure Report" in outcome.report
    assert "Pipeline stopped" not in outcome.report
    assert "20/20 inputs matched (100.0%)" in outcome.report


# ---------------------------------------------------------------------------
# main()/argparse entry-point tests.
#
# Every test above calls cli.run() directly -- a live audit of this branch
# found that NOTHING exercised cli.main() itself (argparse parsing, exit
# codes, stdout/stderr) before this. These go through main() exactly as a
# real invocation of `python cli.py ...` would, with argv as a flat list of
# strings, the same real jadx/javac/jar toolchain, and MockProvider patched
# in only because no authenticated claude/codex CLI exists in this sandbox.
# ---------------------------------------------------------------------------


def test_main_missing_required_apk_arg_exits_usage_error(capsys):
    # NOTE: argparse's own required-argument check calls parser.error(),
    # which calls sys.exit() directly -- it raises SystemExit rather than
    # letting main() return normally. This differs from our own checks
    # below (--input-range validation), which return EXIT_USAGE_ERROR as a
    # plain value. Both produce the same real process exit code for an
    # actual `python cli.py ...` invocation (`raise SystemExit(main())`
    # handles a returned int the same as a raised SystemExit), but calling
    # main() in-process -- as this test, or any future embedding, does --
    # has to handle both shapes. Worth flagging: this split is a minor
    # inconsistency worth unifying if cli.py is ever embedded as a library
    # rather than only invoked as a subprocess.
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--oracle", "whatever.py"])

    assert exc_info.value.code == cli.EXIT_USAGE_ERROR
    assert "--apk" in capsys.readouterr().err


def test_main_malformed_input_range_exits_usage_error(tmp_path, capsys):
    apk_path = _build_fake_apk(tmp_path)
    oracle_path = _oracle_path(tmp_path)

    exit_code = cli.main(
        [
            "--apk", str(apk_path),
            "--oracle", str(oracle_path),
            "--input-range", "not-a-range",
        ]
    )

    assert exit_code == cli.EXIT_USAGE_ERROR
    assert "START:STOP" in capsys.readouterr().err


def test_main_oversized_input_range_is_refused_before_touching_the_apk(tmp_path, capsys):
    # Deliberately points at an APK that doesn't exist: if this is refused
    # for being oversized (not for a missing file), we've proven the size
    # check runs before any decompile/investigate work is attempted.
    exit_code = cli.main(
        [
            "--apk", str(tmp_path / "does_not_exist.apk"),
            "--oracle", str(tmp_path / "also_missing.py"),
            "--input-range", f"0:{cli.MAX_INPUT_RANGE_SIZE + 1}",
        ]
    )

    err = capsys.readouterr().err
    assert exit_code == cli.EXIT_USAGE_ERROR
    assert "exceeds" in err and "limit" in err


def test_main_pipeline_stopped_exits_distinct_nonzero_code(tmp_path, capsys):
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    exit_code = cli.main(
        [
            "--apk", str(tmp_path / "does_not_exist.apk"),
            "--oracle", str(oracle_path),
            "--out", str(out_path),
        ]
    )

    assert exit_code == cli.EXIT_PIPELINE_STOPPED
    assert exit_code not in (cli.EXIT_OK, cli.EXIT_USAGE_ERROR)
    assert out_path.exists(), "a report must still be written"
    assert "Pipeline stopped" in out_path.read_text()


def test_report_is_written_even_when_out_path_parent_dir_does_not_exist_yet(tmp_path):
    # A real review found this: on a successful (or jadx-reached) run,
    # jadx's own -d work_dir call happens to create out_path's parent as a
    # side effect, masking that _write_and_return never created it itself.
    # The gap shows up specifically when the pipeline fails *before* jadx
    # ever runs (here: a missing --apk, the most ordinary mistake there
    # is) combined with an --out path whose directory doesn't exist yet
    # (e.g. scripted/CI usage that creates its own run-specific output
    # directory) -- previously this raised FileNotFoundError, uncaught,
    # and wrote no report at all.
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "brand_new_missing_dir" / "report.md"
    assert not out_path.parent.exists()

    outcome = cli.run(str(tmp_path / "does_not_exist.apk"), str(oracle_path), str(out_path))

    assert out_path.exists(), "a report must be written even when --out's directory doesn't exist yet"
    assert outcome.completed is False
    assert "Pipeline stopped" in outcome.report


def test_main_full_success_exits_zero(tmp_path, monkeypatch, capsys):
    apk_path = _build_fake_apk(tmp_path)
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    monkeypatch.setattr(cli, "make_provider", lambda provider_id: MockProvider(_CANNED_RESPONSE))

    exit_code = cli.main(
        [
            "--apk", str(apk_path),
            "--oracle", str(oracle_path),
            "--out", str(out_path),
            "--input-range", "0:20",
        ]
    )

    assert exit_code == cli.EXIT_OK
    assert "Report written to" in capsys.readouterr().out
    assert "Pipeline stopped" not in out_path.read_text()
