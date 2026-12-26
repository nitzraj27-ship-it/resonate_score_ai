"""
sandbox_score: compile and run untrusted, AI-generated Kotlin code against a
trusted Python "oracle" function, in as much isolation as this environment
allows, and score how well it matches.

See REASONING.md in this directory for the isolation strategy, what was
checked (Docker availability, etc.), and the honest list of gaps vs. a real
container-based deployment.

This module NEVER raises on bad or hostile input Kotlin. Every failure mode
(doesn't compile, throws at runtime, hangs, tries to do something it
shouldn't) is turned into a ScoreResult with compiled/error fields set
appropriately. A bug in sandbox_score's own plumbing is the only thing that
should produce an unhandled exception here.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

try:
    import resource
except ImportError:
    # Windows has no `resource` module. A live test on a real Windows
    # machine hit this as a hard ImportError at `import sandbox_score` time
    # -- before this module's code could run at all. The run-step isolation
    # this module builds (_drop_privileges_and_limit_resources, the
    # unshare-based network namespace, the sandbox-user privilege drop) is
    # all POSIX-specific by construction and was built/tested only against
    # this sandbox's Linux environment; there's no equivalent wired up for
    # Windows yet. `resource = None` lets the rest of this module import
    # cleanly; the one call site that wires up
    # _drop_privileges_and_limit_resources as a real preexec_fn checks for
    # this and passes None instead on a platform without it, which is the
    # one value subprocess accepts for preexec_fn everywhere (only a real
    # callable raises on Windows) -- see that call site for what this means
    # for isolation strength on this platform.
    resource = None

from . import docker_backend
from ._io_limits import DEFAULT_MAX_OUTPUT_BYTES, bounded_communicate

# --------------------------------------------------------------------------
# Public result type
# --------------------------------------------------------------------------


@dataclass
class ScoreResult:
    total: int
    matches: int
    mismatches: list[tuple]  # (input, expected, got), capped at ~20
    compiled: bool
    error: Optional[str] = None
    # "docker" or "unshare" -- which isolation backend actually ran the
    # untrusted code this time. Not part of the original contract fields,
    # but every existing consumer (generate_report included) only reads
    # the fields above via getattr, so adding this is additive-only and
    # never breaks callers that don't know about it.
    # Default "none": no sandboxed run step was reached at all (e.g. the
    # oracle failed to load, or kotlinc itself is missing) -- "unshare" or
    # "docker" is only set once a run step actually happened.
    isolation: str = "none"


# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------

MISMATCH_CAP = 20

COMPILE_TIMEOUT_SECS = 90  # kotlinc JVM startup + compile is slow but bounded
MAX_RUN_OUTPUT_BYTES = DEFAULT_MAX_OUTPUT_BYTES  # combined stdout+stderr cap
# for the sandboxed run -- bounds what THIS (host) process buffers in
# memory, independent of RLIMIT_AS/--memory which only bound the child's
# own address space. See _io_limits.py's module docstring for why this
# exists: a plain print-loop in AI-generated code was shown to grow the
# host process's RSS by several GB without this cap.

RUN_TIMEOUT_SECS = 10  # wall-clock budget for running the compiled program
                        # against the *entire* input_range in one process

# Hard ceiling on len(input_range). An independent review found that
# --input-range is parsed straight from CLI text (two int()s, no upper
# bound) and immediately materialized as `list(input_range)` then joined
# into one stdin string -- all in THIS (host) process's memory, before any
# sandbox boundary is even reached. A range like 0:5_000_000_000 would
# attempt to build a many-GB string purely from one CLI flag. 2,000,000 is
# ~100x the default (20,001) -- generous for real use, far short of a
# host-memory-exhaustion size. cli.py also rejects an oversized range
# early (before decompiling/investigating anything), but the check is
# repeated here, returning a normal ScoreResult rather than raising, so
# this function's documented "never raises" contract holds for anyone
# calling it directly instead of through the CLI.
MAX_INPUT_RANGE_SIZE = 2_000_000

RLIMIT_CPU_SECS = 10          # CPU seconds for the run
RLIMIT_AS_BYTES = 3 * 1024 * 1024 * 1024  # 3GB address space -- the JVM
# reserves a lot of *virtual* address space up front (heap + metaspace +
# per-thread stacks) even when actual RSS usage is small, so RLIMIT_AS has
# to be generous or the JVM fails to start threads at all (manifests
# confusingly as "pthread_create failed (EAGAIN)"). Actual resident memory
# is still bounded in practice by the heap/metaspace defaults; this rlimit
# is a backstop against unbounded growth, not a tight memory cap.
RLIMIT_FSIZE_BYTES = 10 * 1024 * 1024  # 10MB max file it can create
RLIMIT_NOFILE = 512
# The JVM itself spins up a couple dozen threads (GC, JIT compiler, GC
# refinement, etc.) even for a trivial program, and RLIMIT_NPROC counts
# threads too. We still want a cap to bound a deliberate fork-bomb / thread
# bomb, just well above the JVM's own baseline thread count.
RLIMIT_NPROC = 1024

SANDBOX_UID = 65534  # "nobody" on virtually every Linux distro
SANDBOX_GID = 65534  # "nogroup" / "nobody"

ERROR_SENTINEL = "__SANDBOX_SCORE_ERROR__"

# Every real result line the driver prints is tagged with this prefix plus
# the 0-based index of the input it answers, e.g.
# "__SANDBOX_SCORE_RESULT__:3:42". The Python side only scores lines
# matching this exact tag and ignores everything else. This closes a real
# fairness bug an independent review found: matching output to input by
# raw line POSITION means any incidental extra line the AI's code emits
# (a stray debug println, output from a background thread, etc.) shifts
# every subsequent comparison by one and silently tanks the score of an
# otherwise-correct reconstruction. Tagging by index instead of position
# makes stray untagged output simply invisible to scoring, rather than
# corrupting it.
RESULT_LINE_PREFIX = "__SANDBOX_SCORE_RESULT__:"

# "auto" (default): use Docker when a real daemon is reachable, else fall
# back to the unshare-based isolation. "docker" / "unshare": force one
# backend; "docker" raises a clear, honest error instead of silently
# falling back if Docker turns out not to be usable -- useful for CI/tests
# that want to assert Docker was really used.
BACKEND_ENV_VAR = "SANDBOX_SCORE_BACKEND"

_DRIVER_TEMPLATE = """
import java.io.BufferedReader
import java.io.InputStreamReader

{user_code}

fun main() {{
    val br = BufferedReader(InputStreamReader(System.`in`))
    var line: String?
    var idx = 0
    while (true) {{
        line = br.readLine() ?: break
        if (line.isEmpty()) continue
        try {{
            val x = line.trim().toInt()
            val result = solve(x)
            println("{result_prefix}" + idx + ":" + result.toString())
        }} catch (t: Throwable) {{
            println("{result_prefix}" + idx + ":" + "{sentinel}:" + (t.message ?: t.javaClass.simpleName))
        }}
        idx++
    }}
}}
"""


# --------------------------------------------------------------------------
# Oracle loading
# --------------------------------------------------------------------------


def _load_oracle_function(oracle_module: str) -> Callable[[int], int]:
    """
    Load the real/oracle function from oracle_module, which is either a
    dotted importable module name or a filesystem path to a .py file.
    Looks for a function literally named `oracle`, else the sole top-level
    function defined in the module.
    """
    path = Path(oracle_module)
    if oracle_module.endswith(".py") and path.exists():
        spec = importlib.util.spec_from_file_location(path.stem, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"could not load spec for {oracle_module}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
    else:
        module = importlib.import_module(oracle_module)

    if hasattr(module, "oracle") and callable(module.oracle):
        return module.oracle

    candidates = [
        obj
        for name, obj in inspect.getmembers(module, inspect.isfunction)
        if obj.__module__ == module.__name__
    ]
    if len(candidates) == 1:
        return candidates[0]
    raise AttributeError(
        f"{oracle_module!r} must define a function named 'oracle', or "
        f"exactly one top-level function (found {len(candidates)})"
    )


# --------------------------------------------------------------------------
# Compiler discovery
# --------------------------------------------------------------------------


def _find_kotlinc() -> Optional[str]:
    env_path = os.environ.get("KOTLINC_PATH")
    if env_path and Path(env_path).exists():
        return env_path
    found = shutil.which("kotlinc")
    if found:
        return found
    default = "/opt/kotlinc/bin/kotlinc"
    if Path(default).exists():
        return default
    return None


def _find_unshare() -> Optional[str]:
    return shutil.which("unshare")


def _compile_env() -> dict:
    """Environment for the kotlinc compile subprocess.

    This used to be `{**os.environ, "JAVA_TOOL_OPTIONS": ""}` -- the
    *entire* host process environment, forwarded to a subprocess whose
    stderr (on any compile failure) is embedded verbatim into the
    user-facing report. An independent security review demonstrated this
    live: this project's own build environment sets JAVA_TOOL_OPTIONS to
    an internal proxy configuration, and a single trivially-broken Kotlin
    snippet caused that value to appear in `ScoreResult.error` ->
    the generated exposure report. In a real deployment, JAVA_TOOL_OPTIONS/
    _JAVA_OPTIONS or other inherited env vars could just as easily carry a
    proxy password, an internal hostname, or any other host secret.

    Only pass through the small, specific set of variables kotlinc
    actually needs to find a JVM, exactly mirroring the run step's
    already-minimal env below -- nothing else from the host environment.

    TEMP/TMP: found missing by a live Windows run against the sibling
    jadx subprocess (same minimal-env pattern, same gap) -- the JVM's temp
    directory setup needs TEMP/TMP on Windows, where there's no fixed
    fallback path the way /tmp is on Linux/Mac; without them, kotlinc's
    own JVM startup can fail the same way jadx's did. Not secrets (unlike
    JAVA_TOOL_OPTIONS), just directory-path hints -- passing them through
    where set is safe and fixes this on every platform.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "JAVA_TOOL_OPTIONS": "",
        "_JAVA_OPTIONS": "",
    }
    for var in ("JAVA_HOME", "KOTLIN_HOME", "TEMP", "TMP"):
        value = os.environ.get(var)
        if value:
            env[var] = value
    return env


# --------------------------------------------------------------------------
# Sandboxed subprocess helpers
# --------------------------------------------------------------------------


def _drop_privileges_and_limit_resources():
    """
    preexec_fn used for the *run* step (never the compiler, which needs more
    headroom and runs before we've written anything untrusted to disk other
    than source text). Runs in the forked child, before exec().
    """
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (RLIMIT_CPU_SECS, RLIMIT_CPU_SECS))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_AS, (RLIMIT_AS_BYTES, RLIMIT_AS_BYTES))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (RLIMIT_FSIZE_BYTES, RLIMIT_FSIZE_BYTES))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (RLIMIT_NOFILE, RLIMIT_NOFILE))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (RLIMIT_NPROC, RLIMIT_NPROC))
    except Exception:
        pass

    # Note: process-group/session creation is handled by the caller via
    # subprocess's start_new_session=True, so we don't call os.setsid() here
    # (it would fail with EPERM since the child is already a session leader
    # by the time preexec_fn runs under start_new_session).
    #
    # Note: privilege drop (setuid/setgid to the unprivileged sandbox user)
    # is handled separately, either by `unshare --net --setuid --setgid`
    # (when unshare is available: it must create the net namespace as root
    # *then* drop privileges before exec'ing the real program) or, if
    # `unshare` is unavailable, directly below.
    if os.geteuid() == 0 and not _find_unshare():
        try:
            os.setgroups([])
            os.setgid(SANDBOX_GID)
            os.setuid(SANDBOX_UID)
        except Exception:
            pass


def _build_run_command(jar_or_class_dir: str, kotlinc_path: str) -> list[str]:
    """
    Build the argv to execute the compiled program. Wrapped in `unshare --net`
    when available to put the process in a fresh network namespace with no
    configured interfaces (no route to anywhere, including localhost on the
    host's real interfaces). This is verified in the self-review / tests.
    """
    kotlin_launcher = str(Path(kotlinc_path).parent / "kotlin")
    inner = [kotlin_launcher, "-classpath", jar_or_class_dir, "MainKt"]

    unshare_path = _find_unshare()
    if unshare_path:
        return [
            unshare_path,
            "--net",
            "--setuid",
            str(SANDBOX_UID),
            "--setgid",
            str(SANDBOX_GID),
            "--",
        ] + inner
    return inner


# --------------------------------------------------------------------------
# Main entry point
# --------------------------------------------------------------------------


def sandbox_score(kotlin_fn: str, oracle_module: str, input_range: Iterable[int]) -> ScoreResult:
    # Probe at most MAX_INPUT_RANGE_SIZE + 1 values via islice -- enough to
    # tell whether the range is oversized without ever materializing more
    # than that, regardless of how input_range is implemented.
    #
    # The previous version did `inputs = list(input_range)` unconditionally
    # *before* checking the size, which a live review caught as two real
    # problems: (1) for a direct caller passing something other than a
    # plain range (e.g. a generator that's cheap per-item but doesn't stop
    # on its own), the full materialization cost -- the exact cost this
    # check exists to avoid -- was already paid before the refusal fired;
    # (2) if that iterable ever raised partway through being consumed, the
    # exception propagated completely unhandled out of this function,
    # violating its own documented "never raises" contract. Both are fixed
    # by bounding the probe itself and wrapping it in a try/except.
    try:
        inputs = list(itertools.islice(input_range, MAX_INPUT_RANGE_SIZE + 1))
    except Exception as exc:
        return ScoreResult(
            total=0,
            matches=0,
            mismatches=[],
            compiled=False,
            error=f"input_range raised while being consumed: {exc}",
        )

    if len(inputs) > MAX_INPUT_RANGE_SIZE:
        # We deliberately don't know (and don't want to pay to find out)
        # the *exact* count past this point -- total=0 here, not a
        # misleadingly-precise number, since report.py's compiled=False
        # branch never reads total anyway (it only renders `error`).
        return ScoreResult(
            total=0,
            matches=0,
            mismatches=[],
            compiled=False,
            error=(
                f"input_range has more than {MAX_INPUT_RANGE_SIZE} values, which "
                "exceeds the limit. Refusing to materialize this many values in "
                "memory before any sandboxing applies -- use a smaller range, or "
                "run multiple smaller ranges."
            ),
        )

    total = len(inputs)

    # 1. Load the oracle. If this fails, it's our own setup that's broken,
    #    not the untrusted code's fault -- but we still never want to raise
    #    out of this function, so wrap it defensively too.
    try:
        oracle_fn = _load_oracle_function(oracle_module)
    except Exception as exc:
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=False,
            error=f"failed to load oracle_module {oracle_module!r}: {exc}",
        )

    try:
        expected = [oracle_fn(x) for x in inputs]
    except Exception as exc:
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=False,
            error=f"oracle function raised while computing expected values: {exc}",
        )

    kotlinc_path = _find_kotlinc()
    if kotlinc_path is None:
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=False,
            error="kotlinc not found on this system (set KOTLINC_PATH or install it)",
        )

    sandbox_dir = tempfile.mkdtemp(prefix="sandbox_score_")
    try:
        return _compile_and_run(kotlin_fn, inputs, expected, kotlinc_path, sandbox_dir)
    except Exception as exc:  # pragma: no cover - last-resort safety net
        # The full traceback goes to stderr for local debugging only --
        # NOT into the report. An earlier version embedded
        # `traceback.format_exc()` directly into ScoreResult.error, which
        # an independent review showed leaks absolute host source paths
        # (e.g. "/home/.../sandbox_score.py:302") into the user-facing
        # exposure report. Only a short, truncated exception message goes
        # into the report; the developer running this tool locally still
        # sees the full traceback in their own terminal.
        traceback.print_exc(file=sys.stderr)
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=False,
            error=_truncate(f"internal sandbox_score error: {exc}"),
        )
    finally:
        shutil.rmtree(sandbox_dir, ignore_errors=True)


def _parse_tagged_result_lines(stdout: str) -> dict:
    """Extracts {input_index: result_text} from the driver's stdout,
    recognizing only lines that start with RESULT_LINE_PREFIX followed by
    "<idx>:". Any other line (a stray println, partial/garbled output,
    anything from a background thread) is simply not a tagged result line
    and is ignored -- it can no longer shift or desync the scoring of
    every input after it, which is exactly the fairness bug this format
    was introduced to close.
    """
    results: dict[int, str] = {}
    prefix_len = len(RESULT_LINE_PREFIX)
    for line in stdout.splitlines():
        if not line.startswith(RESULT_LINE_PREFIX):
            continue
        rest = line[prefix_len:]
        idx_str, sep, value = rest.partition(":")
        if not sep:
            continue
        try:
            idx = int(idx_str)
        except ValueError:
            continue
        # First tagged line for a given index wins -- a legitimate driver
        # only ever emits one per idx, but this keeps behavior well-
        # defined (rather than "last wins silently overwriting") in case
        # something unexpected emits the same tag twice.
        results.setdefault(idx, value)
    return results


def _compile_and_run(
    kotlin_fn: str,
    inputs: list[int],
    expected: list[Any],
    kotlinc_path: str,
    sandbox_dir: str,
) -> ScoreResult:
    total = len(inputs)
    src_path = Path(sandbox_dir, "Main.kt")
    jar_path = Path(sandbox_dir, "out.jar")

    driver_source = _DRIVER_TEMPLATE.format(
        user_code=kotlin_fn, sentinel=ERROR_SENTINEL, result_prefix=RESULT_LINE_PREFIX
    )
    src_path.write_text(driver_source)

    # Make the sandbox dir and source read-only-ish for the eventual
    # unprivileged run step (compile still happens as us, before privileges
    # are dropped for the *run*).
    os.chmod(sandbox_dir, 0o755)

    compile_cmd = [kotlinc_path, str(src_path), "-include-runtime", "-d", str(jar_path)]

    try:
        compile_proc = subprocess.run(
            compile_cmd,
            cwd=sandbox_dir,
            capture_output=True,
            text=True,
            timeout=COMPILE_TIMEOUT_SECS,
            env=_compile_env(),
        )
    except subprocess.TimeoutExpired:
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=False,
            error=f"kotlinc did not finish within {COMPILE_TIMEOUT_SECS}s (compile timeout)",
        )
    except OSError as exc:
        # A live review found that only TimeoutExpired was caught here --
        # kotlinc_path being non-executable/missing at exec time (e.g. a
        # misconfigured KOTLINC_PATH) raises PermissionError/FileNotFoundError
        # instead, whose own str() embeds the full host path. The already-
        # fixed last-resort handler only strips the *traceback*, not an
        # exception's own message text, so this fell through to there and
        # still leaked. Report the error type and just the executable's
        # basename -- never the raw exception text.
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=False,
            error=(
                f"failed to execute kotlinc ({type(exc).__name__}): check that "
                f"{Path(kotlinc_path).name!r} is a valid, executable kotlinc binary"
            ),
        )

    if compile_proc.returncode != 0:
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=False,
            error=_truncate(compile_proc.stderr or compile_proc.stdout),
        )

    # Make the jar world-readable so the unprivileged "nobody" user (which we
    # setuid to below) can read+execute it, but keep the sandbox dir itself
    # otherwise locked down to this run.
    try:
        os.chmod(jar_path, 0o644)
        os.chmod(sandbox_dir, 0o755)
    except Exception:
        pass

    stdin_payload = "\n".join(str(x) for x in inputs) + "\n"

    run_result = _execute_run_step(str(jar_path), kotlinc_path, sandbox_dir, stdin_payload, total)
    if isinstance(run_result, ScoreResult):
        # Backend selection itself, or the run step, hit something that's
        # already a complete, final answer (timeout, exec failure, ...).
        run_result.total = total
        return run_result
    isolation, run_proc = run_result

    if run_proc.returncode != 0 and not run_proc.stdout:
        return ScoreResult(
            total=total,
            matches=0,
            mismatches=[],
            compiled=True,
            error=_truncate(
                f"sandboxed run exited with code {run_proc.returncode}: "
                f"{run_proc.stderr}"
            ),
            isolation=isolation,
        )

    results_by_idx = _parse_tagged_result_lines(run_proc.stdout)
    matches = 0
    mismatches: list[tuple] = []
    run_errors = 0

    for i, (x, exp) in enumerate(zip(inputs, expected)):
        got_line = results_by_idx.get(i)
        if got_line is None:
            got: Any = "<no output>"
        elif got_line.startswith(ERROR_SENTINEL):
            got = f"<runtime error: {got_line[len(ERROR_SENTINEL) + 1:]}>"
            run_errors += 1
        else:
            try:
                got = int(got_line)
            except ValueError:
                got = got_line

        if got == exp:
            matches += 1
        elif len(mismatches) < MISMATCH_CAP:
            mismatches.append((x, exp, got))

    error = None
    if len(results_by_idx) < total:
        error = (
            f"sandboxed run produced tagged results for only "
            f"{len(results_by_idx)}/{total} inputs; it may have crashed "
            "partway through"
        )
    elif run_errors:
        error = f"{run_errors}/{total} inputs raised a runtime exception in the sandboxed code"

    return ScoreResult(
        total=total,
        matches=matches,
        mismatches=mismatches,
        compiled=True,
        error=error,
        isolation=isolation,
    )


def _output_cap_hint(total: int) -> str:
    """Honest caveat appended to an output-cap-truncation error message.

    A live review found the old wording ("likely a runaway print loop in
    the generated code") is simply FALSE for a large, legitimate
    input_range: an exact-match reconstruction of oracle_example.py's own
    function, run against 250,000 inputs -- 12.5% of MAX_INPUT_RANGE_SIZE,
    not an edge case -- hits MAX_RUN_OUTPUT_BYTES purely from normal,
    correct output volume and was reported as "0/250000 matches...
    runaway print loop", actively misattributing a range-size problem to
    code quality. This doesn't change either cap's value (that's a
    separate tuning question), just stops the message from asserting a
    cause it can't actually distinguish from "the range was just large."
    """
    if total > 10_000:
        return (
            f"note: {total} inputs were requested this run -- a correct "
            "reconstruction's legitimate output naturally grows with "
            "input_range, so this may simply mean the range was too large "
            "for this cap, not a runaway loop in the generated code; try a "
            "smaller --input-range first to tell the two apart."
        )
    return (
        "with only a modest input_range requested, this is more likely a "
        "genuine runaway print loop in the generated code than an output-cap "
        "sizing issue."
    )


def _execute_run_step(
    jar_path: str, kotlinc_path: str, sandbox_dir: str, stdin_payload: str, total: int = 0
):
    """Chooses an isolation backend and runs the compiled jar under it.

    Returns either a finished ScoreResult (an early, final answer -- e.g.
    a timeout, or a forced backend that isn't actually usable) or a tuple
    (isolation_name, run_proc) where run_proc duck-types a subprocess
    result (.returncode, .stdout, .stderr) for the scoring code below,
    which doesn't care which backend produced it.

    Backend choice: SANDBOX_SCORE_BACKEND env var, or "auto" (the
    default): prefer Docker when a real daemon is reachable and the image
    can be pulled/found, else fall back to the unshare-based isolation.
    "docker" forces Docker and fails loudly (not silently falling back)
    if it isn't actually usable -- for callers (tests, CI) that want to
    assert Docker really ran. "unshare" forces the fallback, e.g. to
    reproduce/debug something without Docker in the loop.
    """
    requested = os.environ.get(BACKEND_ENV_VAR, "auto").strip().lower()

    use_docker = False
    docker_path = docker_backend.find_docker()
    if requested == "docker":
        if not docker_path or not docker_backend.docker_available(docker_path):
            return ScoreResult(
                total=0,
                matches=0,
                mismatches=[],
                compiled=True,
                error=(
                    f"{BACKEND_ENV_VAR}=docker was set but Docker isn't usable "
                    "here (no `docker` binary, or daemon unreachable)"
                ),
                isolation="none",
            )
        if not docker_backend.ensure_image(docker_path):
            return ScoreResult(
                total=0,
                matches=0,
                mismatches=[],
                compiled=True,
                error=(
                    f"{BACKEND_ENV_VAR}=docker was set but the sandbox image "
                    f"({docker_backend.DOCKER_IMAGE}) isn't available locally "
                    "and couldn't be pulled"
                ),
                isolation="none",
            )
        use_docker = True
    elif requested == "unshare":
        use_docker = False
    else:  # "auto"
        use_docker = bool(
            docker_path
            and docker_backend.docker_available(docker_path)
            and docker_backend.ensure_image(docker_path)
        )

    if use_docker:
        result = docker_backend.run_in_docker(
            docker_path, jar_path, stdin_payload, RUN_TIMEOUT_SECS,
            max_output_bytes=MAX_RUN_OUTPUT_BYTES,
        )
        if result.timed_out:
            return ScoreResult(
                total=0,
                matches=0,
                mismatches=[],
                compiled=True,
                error=(
                    f"compiled program did not finish within {RUN_TIMEOUT_SECS}s "
                    "(run timeout -- likely an infinite loop or blocking I/O in "
                    "the generated code); container was killed"
                ),
                isolation="docker",
            )
        if result.truncated:
            return ScoreResult(
                total=0,
                matches=0,
                mismatches=[],
                compiled=True,
                error=(
                    f"compiled program produced more than {MAX_RUN_OUTPUT_BYTES} "
                    "bytes of combined stdout/stderr and the container was "
                    "killed; this cap protects the host process running this "
                    "tool, independent of the container's own --memory limit. "
                    f"{_output_cap_hint(total)}"
                ),
                isolation="docker",
            )

        class _R:
            pass

        run_proc = _R()
        run_proc.returncode = result.returncode
        run_proc.stdout = result.stdout
        run_proc.stderr = result.stderr
        return ("docker", run_proc)

    # Unshare-based fallback (original isolation strategy).
    run_cmd = _build_run_command(jar_path, kotlinc_path)
    try:
        proc = subprocess.Popen(
            run_cmd,
            cwd=sandbox_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # None on a platform with no `resource` module (Windows): a
            # *real* preexec_fn callable raises outright there
            # ("preexec_fn is not supported on Windows platforms") before
            # _drop_privileges_and_limit_resources's body -- all of it
            # POSIX-only (resource.setrlimit, os.geteuid/setuid/setgid) --
            # would ever run. This means Windows currently gets NO OS-level
            # isolation on this run step at all (no rlimits, no privilege
            # drop, and -- since _find_unshare() also returns None there --
            # no network-namespace isolation either): this step runs
            # AI-generated code as a bare subprocess on the host. That's a
            # real, meaningful gap versus Linux/Mac, not a cosmetic one;
            # flagged to the user rather than silently accepted.
            preexec_fn=(
                _drop_privileges_and_limit_resources if resource is not None else None
            ),
            start_new_session=True,  # own process group, for group-kill on timeout
            # PATH: was a hardcoded "/usr/bin:/bin" -- meaningless on
            # Windows (wrong separator, wrong directories entirely; the
            # launched `kotlin` launcher couldn't find `java` on it at
            # all there). Pass the real PATH through instead, same as
            # _compile_env()/_jadx_env() already do -- it's not a secret.
            #
            # TEMP/TMP: found missing by a live Windows run against the
            # sibling jadx/kotlinc subprocesses (same gap, hit there
            # first) -- without them, a JVM's temp-directory setup can
            # fail outright on Windows (no fixed OS fallback the way
            # /tmp is on Linux/Mac). Unlike those two helpers, this is
            # the step that runs untrusted AI-generated code, and HOME is
            # already deliberately redirected to sandbox_dir rather than
            # the real one -- so TEMP/TMP are redirected there too,
            # consistently, rather than handing this step the real host
            # temp directory to write into.
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": sandbox_dir,
                "TEMP": sandbox_dir,
                "TMP": sandbox_dir,
                "JAVA_TOOL_OPTIONS": "",
                "_JAVA_OPTIONS": "",
            },
        )
    except Exception as exc:
        return ScoreResult(
            total=0,
            matches=0,
            mismatches=[],
            compiled=True,
            error=f"failed to execute sandboxed run: {exc}",
            isolation="none",
        )

    try:
        result = bounded_communicate(
            proc, stdin_payload, RUN_TIMEOUT_SECS, MAX_RUN_OUTPUT_BYTES
        )
    except Exception as exc:
        _kill_process_group(proc)
        return ScoreResult(
            total=0,
            matches=0,
            mismatches=[],
            compiled=True,
            error=f"error while running sandboxed program: {exc}",
            isolation="unshare",
        )

    if result.timed_out:
        _kill_process_group(proc)
        return ScoreResult(
            total=0,
            matches=0,
            mismatches=[],
            compiled=True,
            error=(
                f"compiled program did not finish within {RUN_TIMEOUT_SECS}s "
                "(run timeout -- likely an infinite loop or blocking I/O in "
                "the generated code); process group was killed"
            ),
            isolation="unshare",
        )
    if result.truncated:
        _kill_process_group(proc)
        return ScoreResult(
            total=0,
            matches=0,
            mismatches=[],
            compiled=True,
            error=(
                f"compiled program produced more than {MAX_RUN_OUTPUT_BYTES} "
                "bytes of combined stdout/stderr and was killed; this cap "
                "exists to protect the host process running this tool, "
                "independent of the sandboxed process's own resource limits. "
                f"{_output_cap_hint(total)}"
            ),
            isolation="unshare",
        )

    class _R:
        pass

    run_proc = _R()
    run_proc.returncode = proc.returncode if proc.returncode is not None else -1
    run_proc.stdout = result.stdout
    run_proc.stderr = result.stderr
    return ("unshare", run_proc)


def _kill_process_group(proc: "subprocess.Popen") -> None:
    """Kill the whole process group started for the sandboxed run (the
    process itself plus anything it may have forked, e.g. the unshare
    wrapper's child or JVM helper threads/processes)."""
    import signal

    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _truncate(s: Optional[str], limit: int = 4000) -> str:
    if s is None:
        return ""
    s = s.strip()
    if len(s) > limit:
        return s[:limit] + "... [truncated]"
    return s
