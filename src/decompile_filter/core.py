"""Core implementation of decompile_and_filter.

Pure file processing: runs the `jadx` CLI as a subprocess and deletes known
library-noise package directories from the resulting `sources/` tree. No AI
calls. No network access at runtime (the only network access anywhere in
this package is the one-time, out-of-band install of the `jadx` binary
itself -- see REASONING.md).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, Optional

from .noise_packages import DEFAULT_NOISE_PACKAGES

# Generous default: real APKs can take a while to decompile; a unit-test
# fixture takes a couple of seconds.
DEFAULT_JADX_TIMEOUT_SECONDS = 600

# Truncate captured subprocess output embedded in error messages so a huge
# jadx log doesn't blow up exception messages / logs.
_MAX_ERROR_OUTPUT_CHARS = 4000


class DecompileError(Exception):
    """Raised when jadx fails to run, or produces no usable app source."""


def _resolve_jadx_executable() -> str:
    """Find the jadx executable.

    Resolution order:
      1. JADX_PATH environment variable, if set (path to the executable).
      2. `jadx` on PATH.

    Raises DecompileError if neither resolves, so callers get a clear,
    actionable error instead of a confusing subprocess failure.
    """
    env_path = os.environ.get("JADX_PATH")
    if env_path:
        if shutil.which(env_path) or Path(env_path).is_file():
            return env_path
        raise DecompileError(
            f"JADX_PATH is set to {env_path!r} but no executable was found there."
        )

    found = shutil.which("jadx")
    if found:
        return found

    raise DecompileError(
        "Could not find a `jadx` executable. Install jadx (see "
        "src/decompile_filter/REASONING.md for the exact steps used) and "
        "either put it on PATH or set the JADX_PATH environment variable "
        "to its full path."
    )


def _jadx_env() -> dict:
    """Environment for the jadx subprocess.

    jadx is itself a JVM program, so (confirmed live) it emits the exact
    same "Picked up JAVA_TOOL_OPTIONS: ..." banner that kotlinc does --
    this project's own build env sets that variable to an internal proxy
    configuration. jadx was previously launched with no `env=` override at
    all, i.e. the *entire* host environment, inherited silently. Since
    jadx's stdout/stderr get embedded verbatim into DecompileError's
    message on any failure (bad/corrupt APK, unsupported format, etc.) ->
    the user-facing exposure report, this is the same leak kotlinc had,
    just in a second location that earlier review missed.

    jadx needs no network access (see this module's docstring) and no
    JVM tuning via env vars, so it gets the same minimal env as kotlinc:
    just enough to find a JVM, nothing inherited from the host otherwise.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "JAVA_TOOL_OPTIONS": "",
        "_JAVA_OPTIONS": "",
    }
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        env["JAVA_HOME"] = java_home
    return env


def _run_jadx(
    apk_path: str,
    out_dir: str,
    jadx_executable: str,
    timeout_seconds: int,
) -> None:
    """Invoke `jadx --no-replace-consts -d out_dir apk_path`.

    Raises DecompileError if jadx is missing, times out, or exits non-zero.
    """
    cmd = [jadx_executable, "--no-replace-consts", "-d", out_dir, apk_path]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=_jadx_env(),
        )
    except FileNotFoundError as exc:
        raise DecompileError(f"jadx executable not runnable: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise DecompileError(
            f"jadx timed out after {timeout_seconds}s decompiling {apk_path!r}"
        ) from exc

    if result.returncode != 0:
        stdout = (result.stdout or "")[:_MAX_ERROR_OUTPUT_CHARS]
        stderr = (result.stderr or "")[:_MAX_ERROR_OUTPUT_CHARS]
        raise DecompileError(
            "jadx failed with exit code "
            f"{result.returncode} on {apk_path!r}.\n"
            f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
        )


def _path_matches_noise(
    relative_path: Path, noise_packages: Iterable[str]
) -> bool:
    """True if relative_path falls under one of the noise package prefixes.

    Matching is done on whole path segments (via PurePath.parts), not raw
    string prefixes, so "com/google" matches "com/google/Foo.java" but not
    "com/google_analytics_clone/Foo.java".
    """
    parts = relative_path.parts
    for package in noise_packages:
        package_parts = Path(package).parts
        if len(package_parts) <= len(parts) and tuple(
            parts[: len(package_parts)]
        ) == package_parts:
            return True
    return False


def filter_noise_packages(
    sources_dir: str, noise_packages: Iterable[str] = DEFAULT_NOISE_PACKAGES
) -> None:
    """Delete known-library package directories/files from sources_dir.

    Exposed as a standalone function (in addition to being used internally
    by decompile_and_filter) so it can be unit-tested directly against a
    hand-built fake "decompiled output" directory, without needing jadx or
    an APK at all.
    """
    sources_path = Path(sources_dir)
    if not sources_path.is_dir():
        return

    noise_list = list(noise_packages)

    # Walk top-down; collect matches first so we don't mutate the tree
    # while iterating it.
    to_delete: list[Path] = []
    for entry in sources_path.rglob("*"):
        if not entry.is_file():
            continue
        relative = entry.relative_to(sources_path)
        if _path_matches_noise(relative, noise_list):
            to_delete.append(entry)

    for f in to_delete:
        try:
            f.unlink()
        except FileNotFoundError:
            pass  # already removed, e.g. as part of a deleted parent dir

    # Clean up now-empty directories left behind.
    for dirpath, dirnames, filenames in os.walk(sources_dir, topdown=False):
        if dirpath == str(sources_path):
            continue
        d = Path(dirpath)
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except (FileNotFoundError, OSError):
            pass


def _count_app_source_files(sources_dir: str) -> int:
    sources_path = Path(sources_dir)
    if not sources_path.is_dir():
        return 0
    count = 0
    for ext in ("*.java", "*.kt"):
        count += sum(1 for _ in sources_path.rglob(ext))
    return count


def decompile_and_filter(
    apk_path: str,
    out_dir: str,
    noise_packages: Iterable[str] = DEFAULT_NOISE_PACKAGES,
    jadx_timeout_seconds: int = DEFAULT_JADX_TIMEOUT_SECONDS,
    jadx_executable: Optional[str] = None,
) -> str:
    """Decompile apk_path with jadx into out_dir, then strip library noise.

    Runs `jadx --no-replace-consts` on apk_path into out_dir. Deletes known
    library packages from out_dir/sources (androidx, kotlin, kotlinx,
    com/google, org/jetbrains, _COROUTINE, jspecify, ... -- see
    noise_packages.DEFAULT_NOISE_PACKAGES). Returns the path to the cleaned
    sources folder: out_dir/sources.

    Raises DecompileError if jadx fails or produces no .java/.kt files
    (checked after noise filtering, so an input containing only library
    code also correctly raises).

    Args:
        apk_path: path to the input APK (or any jadx-supported archive).
        out_dir: directory jadx should write its output into.
        noise_packages: override the default noise package list. Pass a
            superset/subset to extend or narrow filtering without touching
            this function's code.
        jadx_timeout_seconds: subprocess timeout for the jadx invocation.
        jadx_executable: override jadx executable path/name directly,
            instead of relying on JADX_PATH / PATH resolution.
    """
    if not Path(apk_path).is_file():
        raise DecompileError(f"apk_path does not exist or is not a file: {apk_path!r}")

    executable = jadx_executable or _resolve_jadx_executable()

    _run_jadx(apk_path, out_dir, executable, jadx_timeout_seconds)

    sources_dir = str(Path(out_dir) / "sources")
    if not Path(sources_dir).is_dir():
        raise DecompileError(
            f"jadx exited successfully but produced no sources directory at {sources_dir!r}"
        )

    filter_noise_packages(sources_dir, noise_packages)

    if _count_app_source_files(sources_dir) == 0:
        raise DecompileError(
            "jadx produced no .java/.kt application source files after "
            f"filtering known library packages (checked {sources_dir!r}). "
            "The APK may contain only library/framework code, or jadx may "
            "have failed to decompile anything useful."
        )

    return sources_dir
