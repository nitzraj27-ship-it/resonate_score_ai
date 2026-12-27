"""Unit tests for the noise-package filtering logic.

These do NOT invoke jadx or need an APK at all: they build a fake
"already decompiled" sources/ directory by hand and exercise
filter_noise_packages() directly, plus decompile_and_filter()'s
post-jadx checks via a stubbed jadx executable.
"""

from __future__ import annotations

import os
import stat
import subprocess
import zipfile
from pathlib import Path

import pytest

import decompile_filter.core as core_module
from decompile_filter.core import (
    DecompileError,
    _check_decompressed_size,
    _check_jadx_version,
    _jadx_env,
    _jadx_isolation_preexec_fn,
    _parse_jadx_version,
    _run_jadx,
    decompile_and_filter,
    filter_noise_packages,
)
from decompile_filter.noise_packages import DEFAULT_NOISE_PACKAGES


def _touch(path: Path, content: str = "// fake source\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _build_fake_sources_tree(root: Path) -> None:
    """Build a sources/ tree mixing noise packages and app packages."""
    # Noise packages (should all be removed).
    _touch(root / "androidx" / "core" / "app" / "CoreComponentFactory.java")
    _touch(root / "kotlin" / "collections" / "CollectionsKt.java")
    _touch(root / "kotlinx" / "coroutines" / "Dispatchers.kt")
    _touch(root / "com" / "google" / "gson" / "Gson.java")
    _touch(root / "org" / "jetbrains" / "annotations" / "NotNull.java")
    _touch(root / "_COROUTINE" / "ArtificialStackFrames.java")
    _touch(root / "jspecify" / "annotations" / "Nullable.java")
    _touch(root / "META-INF" / "services" / "SomeService.java")

    # App's own code (should survive).
    _touch(root / "com" / "example" / "app" / "MainActivity.java")
    _touch(root / "com" / "example" / "app" / "crypto" / "SecretKeys.kt")

    # Edge case: a package that merely *starts with* a noise prefix as a
    # raw string, but is NOT the noise package at the path-segment level.
    # "com/google" must not match "com/google_analytics_clone" by prefix.
    _touch(root / "com" / "google_analytics_clone" / "NotActuallyGoogle.java")


def test_filter_removes_default_noise_packages(tmp_path):
    sources = tmp_path / "sources"
    _build_fake_sources_tree(sources)

    filter_noise_packages(str(sources), DEFAULT_NOISE_PACKAGES)

    remaining = sorted(
        str(p.relative_to(sources)) for p in sources.rglob("*") if p.is_file()
    )

    assert remaining == sorted(
        [
            "com/example/app/MainActivity.java",
            "com/example/app/crypto/SecretKeys.kt",
            "com/google_analytics_clone/NotActuallyGoogle.java",
        ]
    )

    # Noise directories themselves should be gone too (not just emptied).
    assert not (sources / "androidx").exists()
    assert not (sources / "kotlin").exists()
    assert not (sources / "kotlinx").exists()
    assert not (sources / "com" / "google").exists()
    assert not (sources / "org").exists()
    assert not (sources / "_COROUTINE").exists()
    assert not (sources / "jspecify").exists()
    assert not (sources / "META-INF").exists()


def test_filter_respects_path_segment_boundaries(tmp_path):
    """A substring match on the noise prefix string must not false-positive."""
    sources = tmp_path / "sources"
    _touch(sources / "com" / "google_analytics_clone" / "Foo.java")
    _touch(sources / "com" / "google" / "real" / "Gson.java")

    filter_noise_packages(str(sources), ["com/google"])

    assert (sources / "com" / "google_analytics_clone" / "Foo.java").exists()
    assert not (sources / "com" / "google" / "real" / "Gson.java").exists()


def test_filter_is_extensible_with_custom_noise_list(tmp_path):
    """A caller can pass its own/extended noise_packages without touching
    core.py -- this is the extensibility requirement from the contract."""
    sources = tmp_path / "sources"
    _touch(sources / "com" / "example" / "app" / "Main.java")
    _touch(sources / "com" / "thirdpartylib" / "Helper.java")

    custom_noise = list(DEFAULT_NOISE_PACKAGES) + ["com/thirdpartylib"]
    filter_noise_packages(str(sources), custom_noise)

    assert (sources / "com" / "example" / "app" / "Main.java").exists()
    assert not (sources / "com" / "thirdpartylib").exists()


def test_filter_on_missing_sources_dir_is_a_noop(tmp_path):
    missing = tmp_path / "does_not_exist"
    # Must not raise.
    filter_noise_packages(str(missing), DEFAULT_NOISE_PACKAGES)
    assert not missing.exists()


def _make_stub_jadx(tmp_path: Path, behavior: str) -> Path:
    """Create a fake executable standing in for jadx, for testing
    decompile_and_filter's own orchestration logic (exit-code handling,
    "no sources produced" and "nothing left after filtering" cases)
    without a real jadx/APK. Real jadx invocation is covered separately
    in test_jadx_integration.py.
    """
    script = tmp_path / "fake_jadx.py"
    stub_dir = None
    if behavior == "fail":
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.stderr.write('simulated jadx failure\\n')\n"
            "sys.exit(1)\n"
        )
    elif behavior == "no_sources":
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.exit(0)\n"  # succeeds but writes nothing
        )
    elif behavior == "only_noise":
        out_dir_index = 3  # argv: [prog, --no-replace-consts, -d, out_dir, apk]
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, os\n"
            f"out_dir = sys.argv[{out_dir_index}]\n"
            "sources = os.path.join(out_dir, 'sources')\n"
            "os.makedirs(os.path.join(sources, 'androidx', 'core'), exist_ok=True)\n"
            "with open(os.path.join(sources, 'androidx', 'core', 'Foo.java'), 'w') as f:\n"
            "    f.write('// noise only')\n"
            "sys.exit(0)\n"
        )
    elif behavior == "success":
        out_dir_index = 3
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, os\n"
            f"out_dir = sys.argv[{out_dir_index}]\n"
            "sources = os.path.join(out_dir, 'sources')\n"
            "os.makedirs(os.path.join(sources, 'com', 'example', 'app'), exist_ok=True)\n"
            "os.makedirs(os.path.join(sources, 'androidx'), exist_ok=True)\n"
            "with open(os.path.join(sources, 'com', 'example', 'app', 'Main.java'), 'w') as f:\n"
            "    f.write('// app code')\n"
            "with open(os.path.join(sources, 'androidx', 'Noise.java'), 'w') as f:\n"
            "    f.write('// noise')\n"
            "sys.exit(0)\n"
        )
    elif behavior == "partial_errors_but_usable":
        # Mimics what a real-world signed APK actually did against real
        # jadx: exits non-zero ("finished with errors, count: N") while
        # still writing real, usable application source files for most
        # classes. jadx's own docs are explicit that it can't decompile
        # 100% of real code -- this is a common, expected outcome, not a
        # total failure.
        out_dir_index = 3
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, os\n"
            f"out_dir = sys.argv[{out_dir_index}]\n"
            "sources = os.path.join(out_dir, 'sources')\n"
            "os.makedirs(os.path.join(sources, 'com', 'example', 'app'), exist_ok=True)\n"
            "with open(os.path.join(sources, 'com', 'example', 'app', 'Main.java'), 'w') as f:\n"
            "    f.write('// app code, most classes decompiled fine')\n"
            "sys.stdout.write('INFO - progress: 1252 of 1324 (94%)\\n')\n"
            "sys.stderr.write('ERROR - finished with errors, count: 72\\n')\n"
            "sys.exit(3)\n"
        )
    else:
        raise ValueError(behavior)

    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_decompile_and_filter_raises_on_jadx_failure(tmp_path):
    # A non-zero jadx exit is no longer fatal by itself (see the
    # partial-errors-but-usable test below) -- this "fail" stub produces
    # NO sources directory at all, so this still raises, just via the
    # downstream "no sources directory" check rather than jadx's exit
    # code directly.
    stub = _make_stub_jadx(tmp_path, "fail")
    apk = tmp_path / "input.apk"
    apk.write_bytes(b"not a real apk, just needs to exist")

    with pytest.raises(DecompileError, match="no sources directory"):
        decompile_and_filter(
            str(apk),
            str(tmp_path / "out"),
            jadx_executable=str(stub),
        )


def test_decompile_and_filter_succeeds_despite_nonzero_jadx_exit_when_usable(
    tmp_path, capsys
):
    # The actual fix this round: found live against a real signed APK,
    # where jadx exited non-zero ("finished with errors, count: 72") after
    # successfully decompiling 1252 of 1324 classes (94.5%) -- jadx's own
    # docs say it can't decompile 100% of real code, so this outcome is
    # expected and common, not a sign the run as a whole failed. The
    # previous version of this check hard-failed the whole pipeline here,
    # making this tool unusable against exactly the real-world, often
    # obfuscated apps it exists to analyze.
    stub = _make_stub_jadx(tmp_path, "partial_errors_but_usable")
    apk = tmp_path / "input.apk"
    apk.write_bytes(b"placeholder")

    sources_dir = decompile_and_filter(
        str(apk),
        str(tmp_path / "out"),
        jadx_executable=str(stub),
    )

    assert Path(sources_dir, "com", "example", "app", "Main.java").is_file()

    # Not a silent pass-through: the non-zero exit is still surfaced as a
    # warning, so the user can see that some classes didn't decompile
    # cleanly, even though the run as a whole succeeded.
    captured = capsys.readouterr()
    assert "warning: jadx exited with code 3" in captured.err
    assert "finished with errors, count: 72" in captured.err


def test_decompile_and_filter_raises_when_no_sources_dir_produced(tmp_path):
    stub = _make_stub_jadx(tmp_path, "no_sources")
    apk = tmp_path / "input.apk"
    apk.write_bytes(b"placeholder")

    with pytest.raises(DecompileError, match="no sources directory"):
        decompile_and_filter(
            str(apk),
            str(tmp_path / "out"),
            jadx_executable=str(stub),
        )


def test_decompile_and_filter_raises_when_only_noise_remains(tmp_path):
    stub = _make_stub_jadx(tmp_path, "only_noise")
    apk = tmp_path / "input.apk"
    apk.write_bytes(b"placeholder")

    with pytest.raises(DecompileError, match="no .java/.kt"):
        decompile_and_filter(
            str(apk),
            str(tmp_path / "out"),
            jadx_executable=str(stub),
        )


def test_decompile_and_filter_happy_path_with_stub(tmp_path):
    stub = _make_stub_jadx(tmp_path, "success")
    apk = tmp_path / "input.apk"
    apk.write_bytes(b"placeholder")
    out_dir = tmp_path / "out"

    result = decompile_and_filter(
        str(apk),
        str(out_dir),
        jadx_executable=str(stub),
    )

    assert result == str(out_dir / "sources")
    assert Path(result).is_dir()
    assert (Path(result) / "com" / "example" / "app" / "Main.java").exists()
    assert not (Path(result) / "androidx").exists()


def test_decompile_and_filter_raises_for_missing_apk(tmp_path):
    with pytest.raises(DecompileError, match="does not exist"):
        decompile_and_filter(str(tmp_path / "nope.apk"), str(tmp_path / "out"))


# --------------------------------------------------------------------------
# Flag-collision fix: apk_path/out_dir must always reach jadx as absolute
# paths, since jadx has no "--" end-of-options marker to fall back on.
# --------------------------------------------------------------------------


def test_run_jadx_resolves_relative_and_flag_shaped_paths_to_absolute(
    tmp_path, monkeypatch
):
    # Regression test for a real finding: a file named exactly like a
    # real jadx flag (e.g. "--no-res") gets silently misread as that flag
    # instead of as the input path, with no error -- confirmed live, and
    # confirmed that jadx has no "--" separator to fall back on either
    # (it makes things worse, not better). An absolute path always starts
    # with "/", which can never be parsed as a flag.
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.chdir(tmp_path)

    flag_shaped_apk = tmp_path / "--no-res"
    flag_shaped_apk.write_bytes(b"placeholder")

    # Pass a bare, flag-shaped, relative-looking name, exactly as a caller
    # could plausibly end up doing if the APK's own filename collided
    # with a jadx flag.
    _run_jadx("--no-res", "out_dir", "jadx", 60)

    cmd = captured["cmd"]
    expected_apk_arg = str(flag_shaped_apk.resolve())
    expected_out_arg = str((tmp_path / "out_dir").resolve())
    assert expected_apk_arg in cmd
    assert expected_out_arg in cmd
    assert expected_apk_arg.startswith("/")
    assert expected_out_arg.startswith("/")


# --------------------------------------------------------------------------
# Aggregate zip-bomb cap: _check_decompressed_size
# --------------------------------------------------------------------------


def _make_zip_with_total_declared_size(path: Path, entry_sizes: list[int]) -> None:
    """Builds a real, valid zip at `path` whose entries' *declared*
    uncompressed sizes sum to sum(entry_sizes) -- using real,
    highly-compressible (all-zero) data, so the actual bytes written and
    read back stay tiny regardless of how large entry_sizes claims to be.
    This is the same structural property a real zip bomb exploits.
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, size in enumerate(entry_sizes):
            zf.writestr(f"entry_{i}.bin", b"\x00" * size)


def test_check_decompressed_size_rejects_oversized_aggregate(tmp_path):
    # Regression test for a real, live-demonstrated finding: 100 entries
    # of 15MB each (each individually under jadx's own per-entry
    # ratio/size detection) wrote 1.5GB to disk in two seconds from a
    # 1.5MB input zip, with no aggregate cap anywhere. Uses a small
    # custom cap here rather than the real multi-GB production constant,
    # so this stays a fast unit test of the logic rather than a slow
    # multi-GB fixture build.
    archive = tmp_path / "bomb.zip"
    _make_zip_with_total_declared_size(archive, [400, 400, 400])  # sums to 1200

    with pytest.raises(DecompileError, match="exceeding the 1000-byte cap"):
        _check_decompressed_size(str(archive), max_bytes=1000)


def test_check_decompressed_size_accepts_archive_under_the_cap(tmp_path):
    archive = tmp_path / "fine.zip"
    _make_zip_with_total_declared_size(archive, [100, 100, 100])  # sums to 300

    _check_decompressed_size(str(archive), max_bytes=1000)  # must not raise


def test_check_decompressed_size_fails_open_on_non_zip_input(tmp_path):
    # Not this check's job to pre-empt jadx's own, clearer error about a
    # genuinely corrupt/non-zip input -- it should just stay silent.
    not_a_zip = tmp_path / "not_a_zip.apk"
    not_a_zip.write_bytes(b"this is definitely not a zip file at all")

    _check_decompressed_size(str(not_a_zip), max_bytes=1000)  # must not raise


# --------------------------------------------------------------------------
# jadx version safety: _parse_jadx_version / _check_jadx_version
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "version_text,expected",
    [
        ("1.5.1\n", (1, 5, 1)),
        ("1.5.6", (1, 5, 6)),
        ("jadx version: 1.6.0\n", (1, 6, 0)),
        ("2.0\n", (2, 0, 0)),
        ("not a version at all", None),
        ("", None),
    ],
)
def test_parse_jadx_version_variants(version_text, expected):
    assert _parse_jadx_version(version_text) == expected


def _stub_jadx_version_output(monkeypatch, version_text: str) -> None:
    def fake_run(cmd, **kwargs):
        class _R:
            stdout = version_text
            stderr = ""

        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)


def test_check_jadx_version_blocks_known_xapk_cve_range(monkeypatch):
    # CVE-2026-54684 (CWE-22, CVSS 7.0): path traversal via a malicious
    # .xapk archive's XAPK-loader plugin code, affecting 1.5.2-1.5.5
    # inclusive. Verified against NVD/OSV/the GitHub security advisory
    # before writing this, not taken on faith.
    _stub_jadx_version_output(monkeypatch, "1.5.3\n")
    with pytest.raises(DecompileError, match="CVE-2026-54684"):
        _check_jadx_version("jadx")


def test_check_jadx_version_blocks_pre_zip_slip_fix(monkeypatch):
    _stub_jadx_version_output(monkeypatch, "1.4.9\n")
    with pytest.raises(DecompileError, match="zip-slip"):
        _check_jadx_version("jadx")


def test_check_jadx_version_warns_below_fully_safe_floor_but_outside_blocked_range(
    monkeypatch,
):
    # This project's own pinned dev/test version (1.5.1) sits in the gap
    # between the two known-bad ranges -- not blocked, but still old
    # enough to warrant the general upgrade warning (CVE-2026-42049's
    # fix also only lands in 1.5.6+).
    _stub_jadx_version_output(monkeypatch, "1.5.1\n")
    warning = _check_jadx_version("jadx")
    assert warning is not None
    assert "1.5.1" in warning
    assert "1.5.6" in warning


def test_check_jadx_version_silent_when_fully_safe(monkeypatch):
    _stub_jadx_version_output(monkeypatch, "1.5.6\n")
    assert _check_jadx_version("jadx") is None

    _stub_jadx_version_output(monkeypatch, "1.6.0\n")
    assert _check_jadx_version("jadx") is None


def test_check_jadx_version_fails_open_on_unparseable_output(monkeypatch):
    _stub_jadx_version_output(monkeypatch, "garbled output, no version here")
    assert _check_jadx_version("jadx") is None


def test_check_jadx_version_fails_open_when_subprocess_itself_fails(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert _check_jadx_version("jadx") is None


# --------------------------------------------------------------------------
# Containment check: filter_noise_packages must never delete outside
# sources_dir, even via a symlink.
# --------------------------------------------------------------------------


def test_filter_noise_packages_refuses_to_delete_outside_sources_dir_via_symlink(
    tmp_path,
):
    # Defense in depth: jadx's own zip-slip handling and its not
    # materializing zip-entry symlinks as real OS symlinks were both
    # independently confirmed solid, so this should never fire for real
    # jadx output -- but filter_noise_packages must still refuse to be
    # tricked into deleting something outside sources_dir, regardless of
    # what put a symlink there.
    sources = tmp_path / "sources"
    outside_target = tmp_path / "outside_secret.txt"
    outside_target.write_text("do not delete me")

    noise_dir = sources / "androidx"
    noise_dir.mkdir(parents=True)
    escaping_link = noise_dir / "escape.java"
    escaping_link.symlink_to(outside_target)

    with pytest.raises(DecompileError, match="not contained within"):
        filter_noise_packages(str(sources), DEFAULT_NOISE_PACKAGES)

    assert outside_target.exists()
    assert outside_target.read_text() == "do not delete me"


# --------------------------------------------------------------------------
# Windows compatibility: `resource` doesn't exist there at all. A live test
# on a real Windows machine hit `ModuleNotFoundError: Standard library
# module 'resource' was not found` at `import decompile_filter` time --
# before any code in this package could run -- because this module used to
# do a bare `import resource` unconditionally. Fixed with a try/except that
# leaves `resource = None` on that platform; this test simulates that by
# monkeypatching the module's already-imported `resource` name, rather than
# needing an actual Windows machine to exercise the fallback path.
# --------------------------------------------------------------------------


def test_jadx_isolation_preexec_fn_returns_none_without_resource_module(monkeypatch):
    monkeypatch.setattr(core_module, "resource", None)
    assert _jadx_isolation_preexec_fn(600) is None


def test_jadx_env_passes_through_temp_and_tmp(monkeypatch):
    # A live Windows run hit jadx's own JVM startup failing with
    # AccessDeniedException while trying to create a temp directory under
    # C:\WINDOWS -- caused by _jadx_env() not passing through TEMP/TMP, so
    # the JVM fell back to the Windows system directory instead of a real
    # writable temp dir (no fixed OS fallback the way /tmp is on
    # Linux/Mac). TEMP/TMP are directory-path hints, not secrets, so
    # there's no reason to withhold them the way JAVA_TOOL_OPTIONS is.
    monkeypatch.setenv("TEMP", r"C:\Users\real-user\AppData\Local\Temp")
    monkeypatch.setenv("TMP", r"C:\Users\real-user\AppData\Local\Temp")

    env = _jadx_env()

    assert env["TEMP"] == r"C:\Users\real-user\AppData\Local\Temp"
    assert env["TMP"] == r"C:\Users\real-user\AppData\Local\Temp"
