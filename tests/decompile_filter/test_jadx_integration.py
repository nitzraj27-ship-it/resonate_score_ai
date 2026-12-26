"""Integration tests that invoke the REAL jadx binary as a subprocess.

No Android SDK is available in this environment, so we can't build a
conventional signed release APK (needs aapt/d8 + the Android build
toolchain). What we CAN do, and do here for real (no mocking of jadx
itself), is:

  1. Compile a tiny, genuinely real .java file with `javac`.
  2. Package the resulting .class file with the standard `jar` tool.
  3. Copy/rename the jar to `<name>.apk` (jadx inspects zip contents, not
     the extension, so this is accepted as input).
  4. Run decompile_and_filter() against that file for real, invoking the
     real jadx binary.

This exercises: real jadx subprocess invocation, --no-replace-consts flag,
-d output flag, real sources/ tree production, and the real post-jadx
filtering/validation pipeline end-to-end. It does NOT exercise
Android-specific decompilation (AndroidManifest.xml, resources.arsc,
multidex, R8-obfuscated names) -- see REASONING.md for why and what would
close that gap.

These tests are skipped (not silently passed) if `jadx` or `javac`/`jar`
aren't available in the current environment, so CI output honestly
reflects what ran.
"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from decompile_filter.core import DecompileError, decompile_and_filter

JADX_AVAILABLE = shutil.which("jadx") is not None
JAVAC_AVAILABLE = shutil.which("javac") is not None and shutil.which("jar") is not None

pytestmark = pytest.mark.skipif(
    not (JADX_AVAILABLE and JAVAC_AVAILABLE),
    reason="requires a real `jadx` plus a JDK (`javac`/`jar`) on PATH",
)


def _build_fake_apk(tmp_path: Path, class_name: str = "Secret", extra_source: str = "") -> Path:
    """Build a real minimal "APK-like" zip: a .jar (real .class bytecode)
    renamed to .apk. jadx decompiles based on zip contents, so this is a
    genuine (if minimal) exercise of the real decompile pipeline.
    """
    src_root = tmp_path / "javasrc"
    pkg_dir = src_root / "com" / "example" / "app"
    pkg_dir.mkdir(parents=True)
    java_file = pkg_dir / f"{class_name}.java"
    java_file.write_text(
        f"""
package com.example.app;

public class {class_name} {{
    public static String reveal() {{
        return "hello-world-secret-42";
    }}
}}
""".strip()
        + "\n"
        + extra_source
    )

    subprocess.run(
        ["javac", str(java_file)],
        cwd=src_root,
        check=True,
        capture_output=True,
        text=True,
    )

    jar_path = tmp_path / "test.jar"
    subprocess.run(
        ["jar", "cf", str(jar_path), "com"],
        cwd=src_root,
        check=True,
        capture_output=True,
        text=True,
    )

    apk_path = tmp_path / "test.apk"
    shutil.copy(jar_path, apk_path)
    return apk_path


def test_real_jadx_decompiles_and_returns_sources_dir(tmp_path):
    apk = _build_fake_apk(tmp_path)
    out_dir = tmp_path / "out"

    result = decompile_and_filter(str(apk), str(out_dir))

    assert result == str(out_dir / "sources")
    result_path = Path(result)
    assert result_path.is_dir()

    decompiled = result_path / "com" / "example" / "app" / "Secret.java"
    assert decompiled.is_file()
    content = decompiled.read_text()
    assert "reveal" in content
    assert "hello-world-secret-42" in content


def test_real_jadx_filters_noise_packages_alongside_real_app_code(tmp_path):
    """Build a jar containing BOTH an app class and a class under a path
    that matches a default noise package, and confirm jadx really
    decompiles both, but only the noise one gets deleted afterwards.
    """
    src_root = tmp_path / "javasrc"
    app_pkg = src_root / "com" / "example" / "app"
    noise_pkg = src_root / "com" / "google" / "fakelib"
    app_pkg.mkdir(parents=True)
    noise_pkg.mkdir(parents=True)

    (app_pkg / "Main.java").write_text(
        "package com.example.app;\n"
        "public class Main {\n"
        "    public static int add(int a, int b) { return a + b; }\n"
        "}\n"
    )
    (noise_pkg / "FakeLib.java").write_text(
        "package com.google.fakelib;\n"
        "public class FakeLib {\n"
        "    public static int noop() { return 0; }\n"
        "}\n"
    )

    subprocess.run(
        ["javac", "com/example/app/Main.java", "com/google/fakelib/FakeLib.java"],
        cwd=src_root,
        check=True,
        capture_output=True,
        text=True,
    )
    jar_path = tmp_path / "test2.jar"
    subprocess.run(
        ["jar", "cf", str(jar_path), "com"],
        cwd=src_root,
        check=True,
        capture_output=True,
        text=True,
    )
    apk_path = tmp_path / "test2.apk"
    shutil.copy(jar_path, apk_path)

    out_dir = tmp_path / "out2"
    result = decompile_and_filter(str(apk_path), str(out_dir))
    result_path = Path(result)

    assert (result_path / "com" / "example" / "app" / "Main.java").is_file()
    assert not (result_path / "com" / "google").exists()


def test_real_jadx_raises_decompile_error_on_corrupt_input(tmp_path):
    bogus = tmp_path / "corrupt.apk"
    bogus.write_bytes(b"this is definitely not a zip or dex file at all")

    with pytest.raises(DecompileError):
        decompile_and_filter(str(bogus), str(tmp_path / "out3"))


def test_real_jadx_does_not_leak_env_secrets_on_a_genuine_nonzero_exit(
    tmp_path, monkeypatch, capsys
):
    # Regression test for the jadx env-leak fix (_jadx_env in core.py),
    # using a harder technique than a simple garbage-content "apk": a
    # plain non-zip file makes jadx log a soft WARN and exit 0 (no
    # sources produced, but not the result.returncode != 0 warning path at
    # all) -- confirmed by hand while first verifying this fix, and
    # independently confirmed again by a later review, which found this
    # specific technique (truncating an otherwise-valid zip so its
    # central directory is corrupt) reliably forces a genuine non-zero
    # exit, which is the actual path that surfaces jadx's stdout/stderr.
    #
    # A later fix (found against a real signed APK: jadx exits non-zero
    # for ordinary per-class decompile errors, not just total failures --
    # see decompile_and_filter's own docstring/comments) changed where
    # that output goes: a non-zero jadx exit is no longer raised as
    # DecompileError by itself, only printed as a stderr warning, with the
    # caller's own "did any usable output actually get produced" check
    # left as the real pass/fail gate. For THIS input (a genuinely corrupt
    # zip), that downstream check still correctly raises DecompileError,
    # since jadx produces no usable sources from it either way -- so this
    # test now checks both places jadx's output could leak through: the
    # raised message AND the stderr warning.
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "com/example/app/Main.class",
            b"fake class bytes, not real bytecode, but long enough" * 50,
        )
    full_bytes = good_zip.read_bytes()
    truncated = tmp_path / "truncated.apk"
    truncated.write_bytes(full_bytes[: int(len(full_bytes) * 0.6)])

    # A unique, controlled fake "secret" -- not a real credential of any
    # kind -- so this test doesn't depend on whatever happens to be in
    # this environment's real JAVA_TOOL_OPTIONS, and so a failure
    # unambiguously proves THIS value leaked, not some coincidental
    # substring.
    fake_secret = "totally-fake-test-secret-4f9b2c"
    monkeypatch.setenv(
        "JAVA_TOOL_OPTIONS", f"-Dsome.internal.proxy.password={fake_secret}"
    )

    with pytest.raises(DecompileError) as exc_info:
        decompile_and_filter(str(truncated), str(tmp_path / "out4"))

    message = str(exc_info.value)
    captured = capsys.readouterr()

    # Confirms this test actually exercised the "jadx produced nothing
    # usable" downstream path (the thing that makes a leak possible in the
    # first place here), not some earlier, unrelated failure such as a bad
    # apk_path.
    assert "sources" in message
    assert fake_secret not in message, (
        "JAVA_TOOL_OPTIONS's value must never reach a DecompileError "
        "message, even on a genuine jadx parse failure"
    )
    assert fake_secret not in captured.err, (
        "JAVA_TOOL_OPTIONS's value must never reach the stderr warning "
        "jadx's own non-zero-exit output is now surfaced through, either"
    )
