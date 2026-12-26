"""Shared helper: a `Popen.communicate()` replacement that caps the total
amount of stdout/stderr captured, used by both isolation backends
(sandbox_score.py's unshare path and docker_backend.py's Docker path).

Why this exists: RLIMIT_AS (used by the unshare path) and Docker's
--memory flag both bound the *sandboxed child's own* address space, but
neither bounds how much data flows back through the stdout/stderr pipes
into THIS process. Plain `proc.communicate()` buffers all of that into
Python strings with no cap -- a sandboxed program that just prints a lot
(e.g. a tight `while (true) print(...)` loop, very plausible from
AI-generated code that's buggy rather than malicious) can grow the host
orchestrator's own memory essentially unboundedly before the compiled
program's own RLIMIT_CPU/timeout ever kicks in. This was demonstrated
directly during an independent security review: a trivial Kotlin snippet
drove the host process's RSS up by several GB within the normal run
timeout window.

`bounded_communicate` reads stdout/stderr in a bounded loop (via
background threads, so a large stdin payload can't deadlock against
unread output) and kills the process the moment the combined total
exceeds `max_bytes`, rather than after the fact.
"""
from __future__ import annotations

import subprocess
import threading
from typing import Optional

DEFAULT_MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10MB combined stdout+stderr
_READ_CHUNK_SIZE = 65536
_JOIN_GRACE_SECS = 5


class BoundedCommunicateResult:
    __slots__ = ("stdout", "stderr", "timed_out", "truncated")

    def __init__(self, stdout: str, stderr: str, timed_out: bool, truncated: bool):
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out
        self.truncated = truncated


def bounded_communicate(
    proc: "subprocess.Popen",
    stdin_payload: Optional[str],
    timeout_secs: float,
    max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> BoundedCommunicateResult:
    """Like `proc.communicate()`, but:
      - writes stdin from a background thread, so a large payload can
        never deadlock against stdout/stderr not being drained yet
        (the same problem plain `.write()` + `.read()` would have, which
        is exactly why the stdlib's own `communicate()` needs this too);
      - stops reading and kills the process the instant combined
        stdout+stderr exceeds `max_bytes`, instead of buffering an
        unbounded amount of data into this process's own memory.

    Returns whatever was captured before any cutoff, plus `timed_out`
    (the overall wall-clock budget elapsed) and `truncated` (the output
    cap was hit) as independent flags -- callers decide what to report
    for each case and are still responsible for any further cleanup of
    the process (or, for the Docker backend, the container it started).
    """
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    state = {"total": 0, "truncated": False}
    lock = threading.Lock()

    def _reader(stream, chunks: list) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(_READ_CHUNK_SIZE)
                if not chunk:
                    break
                chunks.append(chunk)
                with lock:
                    state["total"] += len(chunk)
                    over_cap = state["total"] > max_bytes
                if over_cap:
                    with lock:
                        state["truncated"] = True
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    break
        except (ValueError, OSError):
            # Stream closed out from under us (e.g. process already
            # killed by the other reader thread) -- not an error here.
            pass

    writer_thread = None
    if stdin_payload is not None and proc.stdin is not None:
        def _writer() -> None:
            try:
                proc.stdin.write(stdin_payload)
                proc.stdin.close()
            except (ValueError, OSError, BrokenPipeError):
                pass

        writer_thread = threading.Thread(target=_writer, daemon=True)
        writer_thread.start()

    stdout_thread = threading.Thread(target=_reader, args=(proc.stdout, stdout_chunks), daemon=True)
    stderr_thread = threading.Thread(target=_reader, args=(proc.stderr, stderr_chunks), daemon=True)
    stdout_thread.start()
    stderr_thread.start()

    try:
        proc.wait(timeout=timeout_secs)
        timed_out = False
    except subprocess.TimeoutExpired:
        timed_out = True
        # Kill immediately, symmetric with the byte-cap path above (which
        # already calls proc.kill() the instant it detects an overrun,
        # inside the reader thread itself). A live review found this
        # branch used to NOT kill here at all, leaving it to the *caller*
        # to do so only after bounded_communicate() returns -- and until
        # killed, each reader thread below can block for its full
        # _JOIN_GRACE_SECS if a (grand)child keeps the stdout/stderr pipe
        # open, measured live to roughly double the configured timeout
        # end to end (e.g. 10s configured -> ~20s actual) before this
        # function even returned to let the caller's own kill happen.
        # Killing here lets the pipes close immediately, so the joins
        # below finish promptly instead of each waiting out their grace
        # period. Callers' own process-group/container-level cleanup
        # still runs afterward for any descendants this single kill
        # doesn't reach -- that's unchanged and still needed.
        try:
            proc.kill()
        except Exception:
            pass

    stdout_thread.join(timeout=_JOIN_GRACE_SECS)
    stderr_thread.join(timeout=_JOIN_GRACE_SECS)
    if writer_thread is not None:
        writer_thread.join(timeout=_JOIN_GRACE_SECS)

    with lock:
        truncated = state["truncated"]

    return BoundedCommunicateResult(
        stdout="".join(stdout_chunks),
        stderr="".join(stderr_chunks),
        timed_out=timed_out,
        truncated=truncated,
    )
