"""Core implementation of decompile_and_filter.

Pure file processing: runs the `jadx` CLI as a subprocess and deletes known
library-noise package directories from the resulting `sources/` tree. No AI
calls. jadx needs no network access to do its job, and this is now an
enforced property of how it's invoked (a network namespace with nothing
configured in it -- see _jadx_isolation_preexec_fn below), not just a
code-comment claim: an independent security review pointed out the two had
drifted apart. The only network access anywhere in this package is the
one-time, out-of-band install of the `jadx` binary itself -- see
REASONING.md.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Iterable, Optional

try:
    import resource
except ImportError:
    # Windows has no `resource` module at all. A live test on a real
    # Windows machine hit this as a hard ImportError at `import
    # decompile_filter` time -- before any code in this package could run,
    # for every user on that platform. Caught, not designed around: the
    # OS-level jadx isolation this module adds (_jadx_isolation_preexec_fn
    # below) was built and tested only against this sandbox's Linux
    # environment; Windows has no rlimit equivalent wired up here yet.
    # `resource = None` lets the rest of this module import cleanly;
    # _jadx_isolation_preexec_fn checks for this and returns None instead
    # of a real preexec_fn when it's set, which is safe to pass to
    # subprocess on every platform (only a *non-None* preexec_fn raises on
    # Windows) -- jadx still runs, just without these OS-level limits.
    resource = None

from .noise_packages import DEFAULT_NOISE_PACKAGES

# Generous default: real APKs can take a while to decompile; a unit-test
# fixture takes a couple of seconds.
DEFAULT_JADX_TIMEOUT_SECONDS = 600

# Truncate captured subprocess output embedded in error messages so a huge
# jadx log doesn't blow up exception messages / logs.
_MAX_ERROR_OUTPUT_CHARS = 4000

# Hard ceiling on the TOTAL decompressed size of the input archive's
# entries, checked before jadx ever runs. An independent security review
# demonstrated live that jadx's own per-entry ratio/size detection doesn't
# cover the aggregate case: 100 entries of 15MB each (each individually
# under jadx's own thresholds) wrote 1.5GB to disk in two seconds from a
# 1.5MB input zip, with no cap anywhere in this module on cumulative
# decompressed size -- scaling to a multi-terabyte worst case given jadx's
# own 100,000-entry cap. 2GB is generous for any legitimate real-world APK
# (which rarely decompiles to more than a few hundred MB of combined
# source) while still being far short of a disk-exhaustion size.
MAX_DECOMPRESSED_SIZE_BYTES = 2 * 1024 * 1024 * 1024

# Resource limits for the jadx subprocess itself (separate from the
# aggregate-disk-usage cap above, which only RLIMIT_FSIZE's single-file
# bound doesn't address). RLIMIT_AS is a generous backstop, not a tight
# operational cap -- a JVM reserves a lot of virtual address space up
# front, and a real-world APK can legitimately need a sizeable heap to
# decompile, so this only guards against truly unbounded growth (e.g. a
# decompression-bomb-style input). RLIMIT_CPU is tied to the same
# jadx_timeout_seconds the caller already configures for the wall-clock
# subprocess timeout, rather than a second, separately-maintained number.
JADX_RLIMIT_AS_BYTES = 6 * 1024 * 1024 * 1024  # 6GB address space backstop
JADX_RLIMIT_FSIZE_BYTES = 200 * 1024 * 1024  # 200MB max for any single file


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

    TEMP/TMP: found missing by a live Windows run -- jadx's JVM startup
    (jadx.core.utils.files.FileUtils.createTempRootDir) needs a writable
    temp directory, resolved from the TEMP/TMP env vars on Windows. On
    Linux/Mac this never came up because /tmp is a fixed OS path the JVM
    falls back to regardless of any env var, so a minimal env with neither
    set is still fine there -- but on Windows, with both absent, the JVM
    fell back to %SystemRoot% (C:\\WINDOWS) instead, which an ordinary user
    account can't write to, and jadx crashed with AccessDeniedException
    before decompiling anything. TEMP/TMP are directory-path hints, not
    secrets (unlike JAVA_TOOL_OPTIONS, which is why that one is zeroed
    instead of passed through) -- passing them through where set poses no
    leak risk and fixes this on every platform.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "JAVA_TOOL_OPTIONS": "",
        "_JAVA_OPTIONS": "",
    }
    for var in ("JAVA_HOME", "TEMP", "TMP"):
        value = os.environ.get(var)
        if value:
            env[var] = value
    return env


# jadx version safety: two real, named CVEs apply to how this project
# actually invokes jadx (the plain CLI, "any jadx-supported archive" per
# decompile_and_filter's own docstring -- not just .apk -- and never its
# Gradle-project-export feature). Verified directly against NVD/OSV/the
# GitHub security advisories, not taken on faith from an earlier review:
#
#  - An un-numbered zip-slip path-traversal bug, fixed before 1.5.0.
#  - CVE-2026-54684 (CWE-22, CVSS 7.0): a malicious .xapk archive's
#    XAPK-loader plugin code can write entry contents outside the
#    intended unpack directory. Affects 1.5.2 through 1.5.5 inclusive,
#    fixed in 1.5.6. Directly reachable through this project's own
#    invocation, since .xapk is a jadx-supported input here.
#  - CVE-2026-42049 (CWE-94, CVSS 8.4): Groovy code injection via a
#    malicious AndroidManifest versionName, triggered only when jadx's
#    Gradle-project-export feature is used and the exported project is
#    then opened or built elsewhere. Affects every version below 1.5.6.
#    NOT reachable through this project: _run_jadx never requests a
#    Gradle export and nothing here opens/builds one. Noted for
#    completeness and covered by the general upgrade warning below, but
#    not hard-blocked on its own, since doing so would stop every run on
#    an otherwise-unaffected install over a feature this tool never uses.
#
# This project's own pinned dev/test jadx (1.5.1) happens to sit in the
# gap between the zip-slip fix and the XAPK-loader bug's introduction --
# by luck, not because anything here enforced either boundary before
# this check existed -- so it is not blocked, but it still gets the
# general "below 1.5.6" warning, since CVE-2026-42049's fix also only
# lands in 1.5.6+.
_JADX_PRE_ZIP_SLIP_FIX = (1, 5, 0)
_JADX_XAPK_CVE_RANGE = ((1, 5, 2), (1, 5, 5))  # CVE-2026-54684, inclusive
_JADX_FULLY_SAFE_VERSION = (1, 5, 6)  # also fixes CVE-2026-42049

_JADX_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def _parse_jadx_version(version_text: str) -> Optional[tuple]:
    match = _JADX_VERSION_RE.search(version_text)
    if not match:
        return None
    major, minor, patch = match.groups()
    return (int(major), int(minor), int(patch or 0))


def _check_jadx_version(executable: str) -> Optional[str]:
    """Returns a warning string if the installed jadx is below the fully
    safe version but not in a range dangerous enough to block outright;
    returns None if there's nothing to warn about.

    Raises DecompileError only for the bug directly reachable through
    this project's own invocation pattern (see the comment above this
    function) -- not for every version below 1.5.6, since blocking on
    CVE-2026-42049 alone would stop every run on an otherwise-fine
    install over a feature (Gradle-project export) this tool never uses.

    Fails open if the version can't be determined at all (unexpected
    `--version` output, jadx not responding, etc.) -- silently returns
    None rather than blocking a run over something this check itself
    failed to parse.
    """
    try:
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_jadx_env(),
        )
    except Exception:
        return None
    version = _parse_jadx_version((result.stdout or "") + (result.stderr or ""))
    if version is None:
        return None

    if version < _JADX_PRE_ZIP_SLIP_FIX:
        raise DecompileError(
            f"jadx version {'.'.join(map(str, version))} predates 1.5.0, "
            "which fixed a zip-slip path-traversal bug. Install jadx "
            ">= 1.5.6 before running this tool."
        )
    if _JADX_XAPK_CVE_RANGE[0] <= version <= _JADX_XAPK_CVE_RANGE[1]:
        raise DecompileError(
            f"jadx version {'.'.join(map(str, version))} is affected by "
            "CVE-2026-54684 (path traversal via a malicious .xapk "
            "archive's XAPK-loader plugin code, CVSS 7.0, CWE-22). "
            "Install jadx >= 1.5.6 before running this tool."
        )
    if version < _JADX_FULLY_SAFE_VERSION:
        return (
            f"jadx version {'.'.join(map(str, version))} is older than "
            "the recommended 1.5.6 floor (which also fixes "
            "CVE-2026-42049, Groovy code injection via Gradle-project "
            "export -- not triggered by this tool's own invocation, but "
            "worth knowing about). Consider upgrading."
        )
    return None


def _check_decompressed_size(apk_path: str, max_bytes: int) -> None:
    """Raises DecompileError if apk_path's entries would decompress to
    more than max_bytes total, summed from the zip central directory's
    own recorded sizes -- never by actually extracting anything.

    Fails open (silently returns) if apk_path can't even be opened/parsed
    as a zip: that's jadx's own failure to report clearly, not this
    check's job to pre-empt with a possibly-misleading error about size.
    """
    try:
        with zipfile.ZipFile(apk_path) as zf:
            total = sum(info.file_size for info in zf.infolist())
    except (zipfile.BadZipFile, OSError):
        return
    if total > max_bytes:
        raise DecompileError(
            f"input archive's entries would decompress to {total} bytes, "
            f"exceeding the {max_bytes}-byte cap; refusing to run jadx on "
            "it. This cap exists to protect the host running this tool "
            "from disk exhaustion via a zip-bomb-style input (many "
            "entries each individually small enough to pass jadx's own "
            "per-entry checks, but enormous in aggregate)."
        )


def _jadx_isolation_preexec_fn(cpu_limit_secs: int):
    """Builds a preexec_fn for the jadx subprocess: resource limits only
    (network isolation is applied via the `unshare --net` argv wrapper in
    _run_jadx instead, since -- unlike sandbox_score.py's run step --
    jadx must keep running as the invoking user to read/write the real
    APK path and out_dir the caller supplied, so this never calls
    --setuid/--setgid or os.setuid/os.setgid).

    cpu_limit_secs ties RLIMIT_CPU to the same jadx_timeout_seconds the
    caller already configures for the wall-clock subprocess timeout,
    rather than a second, separately-maintained magic number.

    Returns None on a platform with no `resource` module (Windows): that's
    the one value subprocess.Popen/run accepts for preexec_fn on every
    platform, since passing any *real* callable there raises outright on
    Windows ("preexec_fn is not supported on Windows platforms") before
    this function's body would ever run. jadx still runs on Windows; it
    just isn't rlimit-bounded there the way it is on Linux/Mac.
    """
    if resource is None:
        return None

    def _preexec():
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit_secs, cpu_limit_secs))
        except Exception:
            pass
        try:
            resource.setrlimit(
                resource.RLIMIT_AS, (JADX_RLIMIT_AS_BYTES, JADX_RLIMIT_AS_BYTES)
            )
        except Exception:
            pass
        try:
            resource.setrlimit(
                resource.RLIMIT_FSIZE,
                (JADX_RLIMIT_FSIZE_BYTES, JADX_RLIMIT_FSIZE_BYTES),
            )
        except Exception:
            pass

    return _preexec


def _run_jadx(
    apk_path: str,
    out_dir: str,
    jadx_executable: str,
    timeout_seconds: int,
) -> None:
    """Invoke `jadx --no-replace-consts -d out_dir apk_path`.

    Raises DecompileError if jadx is missing or times out. A non-zero exit
    code alone is deliberately NOT treated as fatal here -- see the
    comment at that check below for why -- the caller's own downstream
    check (did any .java/.kt files actually get produced?) is the real
    gate for whether this run was usable.
    """
    # Resolve to absolute paths before building argv. An independent
    # security review found that a file named exactly "--no-res" (a real
    # jadx flag) passed as apk_path -- e.g. an APK saved under a
    # user-supplied or attacker-influenced filename -- gets silently
    # misread by jadx as that flag rather than as the input path, with no
    # error; jadx has no "--" end-of-options marker to fall back on
    # (confirmed live: it makes things worse, not better). An absolute
    # path always starts with "/", which can never be parsed as a flag.
    apk_path = str(Path(apk_path).resolve())
    out_dir = str(Path(out_dir).resolve())
    inner_cmd = [jadx_executable, "--no-replace-consts", "-d", out_dir, apk_path]

    # Wrapped in `unshare --net` when available, putting jadx in a fresh
    # network namespace with no configured interfaces -- no route to
    # anywhere, including the host's own localhost. This enforces the
    # "jadx needs no network access" property this module already claimed
    # (see the module docstring) rather than leaving it as an unverified
    # comment; an independent security review found nothing previously
    # backed that claim up. Mirrors sandbox_score.py's own
    # _build_run_command, minus --setuid/--setgid (see
    # _jadx_isolation_preexec_fn's docstring for why). Falls back to
    # running jadx directly if `unshare` isn't on this host at all, same
    # graceful-degradation style as the sandbox_score module.
    unshare_path = shutil.which("unshare")
    cmd = [unshare_path, "--net", "--"] + inner_cmd if unshare_path else inner_cmd

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=_jadx_env(),
            preexec_fn=_jadx_isolation_preexec_fn(timeout_seconds),
        )
    except FileNotFoundError as exc:
        raise DecompileError(f"jadx executable not runnable: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise DecompileError(
            f"jadx timed out after {timeout_seconds}s decompiling {apk_path!r}"
        ) from exc

    if result.returncode != 0:
        # Found live, against a real-world signed APK: jadx exits non-zero
        # ("finished with errors, count: N") whenever it hits per-class
        # decompilation errors -- its own docs are explicit that it "can't
        # decompile 100% of code" and this is an expected, common outcome
        # on real apps, not a sign that the run as a whole failed (see
        # https://github.com/skylot/jadx/wiki/Troubleshooting-Q&A). The
        # previous version of this check treated ANY non-zero exit as
        # fatal, which hard-failed this tool against a real APK that jadx
        # had actually decompiled 1252 of 1324 classes from (94.5%) --
        # unusable for exactly the real-world, non-trivial, often
        # obfuscated apps this tool exists to analyze.
        #
        # Rather than guess at jadx's exact exit-code table (undocumented,
        # and not worth coupling to across jadx versions), this is
        # deliberately NOT raised as fatal here at all: the caller's own
        # downstream check -- did decompile_and_filter's sources_dir
        # actually end up with any .java/.kt application files in it? --
        # is the real, version-independent gate for "did this run produce
        # anything usable," and still correctly raises DecompileError for
        # a genuine total failure (corrupt input, unsupported format, a
        # timeout-adjacent partial run that wrote nothing). This is only a
        # warning, not a silent pass-through: surfaced to stderr so the
        # user can see (and investigate, per jadx's own troubleshooting
        # guide) that some classes didn't decompile cleanly.
        stdout = (result.stdout or "")[:_MAX_ERROR_OUTPUT_CHARS]
        stderr = (result.stderr or "")[:_MAX_ERROR_OUTPUT_CHARS]
        print(
            f"warning: jadx exited with code {result.returncode} on "
            f"{apk_path!r}. jadx reports this whenever it can't fully "
            "decompile every class in a real-world APK -- continuing, "
            "since this tool's own check for whether any usable "
            "application source files were actually produced is what "
            "decides whether this run succeeded, not jadx's exit code.\n"
            f"--- jadx stdout ---\n{stdout}\n--- jadx stderr ---\n{stderr}",
            file=sys.stderr,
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
    sources_real = sources_path.resolve()

    # Walk top-down; collect matches first so we don't mutate the tree
    # while iterating it.
    to_delete: list[Path] = []
    for entry in sources_path.rglob("*"):
        if not entry.is_file():
            continue
        relative = entry.relative_to(sources_path)
        if _path_matches_noise(relative, noise_list):
            # Defense in depth: an independent security review confirmed
            # jadx's own zip-slip handling is solid and that it doesn't
            # materialize zip-entry symlink metadata as real OS symlinks,
            # so this should never fire for jadx's own output -- but
            # filter_noise_packages unlinks files based on their path, so
            # this assertion ensures it can never be tricked (by a
            # symlink, or by a future jadx version/alternate decompiler
            # with different guarantees) into deleting something outside
            # sources_dir entirely.
            resolved = entry.resolve()
            if not resolved.is_relative_to(sources_real):
                raise DecompileError(
                    f"refusing to delete {entry} -- its real path "
                    f"{resolved} is not contained within {sources_real}; "
                    "this should never happen for jadx's own output and "
                    "may indicate a symlink escape."
                )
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

    _check_decompressed_size(apk_path, MAX_DECOMPRESSED_SIZE_BYTES)

    executable = jadx_executable or _resolve_jadx_executable()

    version_warning = _check_jadx_version(executable)
    if version_warning:
        print(f"warning: {version_warning}", file=sys.stderr)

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
