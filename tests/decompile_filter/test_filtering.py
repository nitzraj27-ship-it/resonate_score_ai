"""Unit tests for the noise-package filtering logic.

These do NOT invoke jadx or need an APK at all: they build a fake
"already decompiled" sources/ directory by hand and exercise
filter_noise_packages() directly, plus decompile_and_filter()'s
post-jadx checks via a stubbed jadx executable.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from decompile_filter.core import (
    DecompileError,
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
    else:
        raise ValueError(behavior)

    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_decompile_and_filter_raises_on_jadx_failure(tmp_path):
    stub = _make_stub_jadx(tmp_path, "fail")
    apk = tmp_path / "input.apk"
    apk.write_bytes(b"not a real apk, just needs to exist")

    with pytest.raises(DecompileError, match="jadx failed"):
        decompile_and_filter(
            str(apk),
            str(tmp_path / "out"),
            jadx_executable=str(stub),
        )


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
