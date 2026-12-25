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
