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

    report = cli.run(
        str(apk_path), str(oracle_path), str(out_path), provider_id="totally-unknown-provider"
    )

    assert out_path.exists(), "a report must be written even for a bad --provider value"
    assert "Pipeline stopped" in report
    assert "Unknown provider id" in report
    assert out_path.read_text() == report


def test_pathologically_long_apk_name_still_produces_a_written_report(tmp_path):
    long_name = "a" * 240 + ".apk"
    long_apk_path = tmp_path / long_name
    long_apk_path.write_bytes(b"not a real apk, just needs to exist")
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    report = cli.run(str(long_apk_path), str(oracle_path), str(out_path))

    assert out_path.exists(), "a report must be written even for a pathological filename"
    assert "Pipeline stopped" in report


def test_failure_report_never_contains_internal_task_labels(tmp_path):
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    report = cli.run(str(tmp_path / "does_not_exist.apk"), str(oracle_path), str(out_path))

    assert "Task A" not in report
    assert "Task B" not in report
    assert "Task C" not in report
    assert "contract" not in report.lower()


def test_report_shows_only_apk_basename_not_full_host_path(tmp_path, monkeypatch):
    apk_path = _build_fake_apk(tmp_path)
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    monkeypatch.setattr(cli, "make_provider", lambda provider_id: MockProvider(_CANNED_RESPONSE))

    report = cli.run(str(apk_path), str(oracle_path), str(out_path))

    assert "app-release.apk" in report
    # the full absolute path (specifically its parent directory names)
    # must not appear in the report, only the filename
    assert str(apk_path.parent) not in report


def test_successful_run_end_to_end_with_mock_provider(tmp_path, monkeypatch):
    apk_path = _build_fake_apk(tmp_path)
    oracle_path = _oracle_path(tmp_path)
    out_path = tmp_path / "report.md"

    monkeypatch.setattr(cli, "make_provider", lambda provider_id: MockProvider(_CANNED_RESPONSE))

    report = cli.run(str(apk_path), str(oracle_path), str(out_path), input_range=range(0, 20))

    assert "# Exposure Report" in report
    assert "Pipeline stopped" not in report
    assert "20/20 inputs matched (100.0%)" in report
