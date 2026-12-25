"""Docker-based isolation backend for the untrusted-code *run* step.

Compilation (kotlinc) is still done on the host, unsandboxed, exactly as
before -- that hasn't changed and isn't what Docker is for here. What
changes is how the compiled jar is *executed*: instead of (or in addition
to) `unshare --net` + setuid + rlimits, this runs it inside a short-lived,
heavily locked-down container.

Honest status (see docs/05_docker_backend_REASONING.md for the full
writeup): this was built and unit-tested against a mocked `docker` CLI,
the same way sandbox_score.py's original unshare path was built. The
Docker *daemon* cannot actually run in this project's cloud build
environment -- `dockerd` itself fails to start here (confirmed again:
`ulimit: error setting limit (Operation not permitted)`, no
/var/run/docker.sock) -- so a live container has not been run end-to-end
from this sandbox. `docker_available()` detects this at runtime and
`sandbox_score()` falls back to the existing unshare-based isolation
automatically and transparently (the chosen backend is recorded on
`ScoreResult.isolation` and shown in the generated report) -- so this is
safe to ship now and will silently start using real containers the first
time it runs somewhere Docker actually works (e.g. your own machine).

Isolation provided by the Docker path, each independently real and each
stronger than the unshare fallback's equivalent:
  --network none            no network namespace is even attached (the
                             unshare fallback creates an empty one; this
                             removes it entirely)
  --read-only + a small      the untrusted process cannot write anywhere
    noexec,size-capped         in its own filesystem except a tiny tmpfs,
    tmpfs for /tmp             and can't execute anything it did write
                                there (noexec) -- this is the one real gap
                                the unshare fallback admits to (filesystem
                                writes are NOT blocked there), and Docker
                                closes it
  --cap-drop ALL             no Linux capabilities at all (no raw
                             sockets, no ptrace, nothing), on top of
                             already running as an unprivileged UID
  --security-opt
    no-new-privileges        the container (and anything it execs) can
                             never gain privileges via setuid binaries
  --user <uid>:<gid>         runs as the same unprivileged UID/GID used
                             by the fallback path (65534/65534), never root
  --pids-limit               caps forked/thread processes (fork-bomb
                             backstop), independent of the host's own
                             RLIMIT_NPROC
  --memory / --memory-swap   a hard memory ceiling enforced by the kernel
    (equal, to disable swap)   cgroup, not just an advisory rlimit
  --cpus                     a hard CPU share cap
  --rm                       the container (and its tmpfs) is destroyed on
                             exit; nothing persists between runs
  -v <jar>:/sandbox/out.jar:ro
                             the only thing mounted in is the compiled jar
                             itself, read-only -- no access to the rest of
                             sandbox_dir, let alone the host filesystem

What Docker does NOT change: the wall-clock run timeout and forced kill
logic (still enforced by this module, via `docker kill` on timeout, same
as the fallback's process-group kill), and the fact that kotlinc itself
still runs unsandboxed on the host (compiling untrusted *source text* is
a smaller, differently-shaped risk than running untrusted *bytecode*, and
was explicitly out of scope for sandboxing in the original design too).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Optional

from ._io_limits import DEFAULT_MAX_OUTPUT_BYTES, bounded_communicate

DOCKER_IMAGE = "eclipse-temurin:17-jre-alpine"

DOCKER_INFO_TIMEOUT_SECS = 5
DOCKER_IMAGE_CHECK_TIMEOUT_SECS = 10
DOCKER_PULL_TIMEOUT_SECS = 120
DOCKER_KILL_TIMEOUT_SECS = 5

CONTAINER_MEMORY = "512m"
CONTAINER_PIDS_LIMIT = "128"
CONTAINER_CPUS = "1"
CONTAINER_UID = 65534
CONTAINER_GID = 65534


def find_docker() -> Optional[str]:
    return shutil.which("docker")


def docker_available(docker_path: Optional[str] = None) -> bool:
    """True only if the `docker` CLI exists AND can actually talk to a
    running daemon. A `docker` binary with no reachable daemon (exactly
    the situation in this project's own build sandbox) must report False,
    not raise and not hang -- callers rely on this for a silent,
    automatic fallback decision.
    """
    docker_path = docker_path or find_docker()
    if not docker_path:
        return False
    try:
        proc = subprocess.run(
            [docker_path, "info"],
            capture_output=True,
            timeout=DOCKER_INFO_TIMEOUT_SECS,
        )
        return proc.returncode == 0
    except Exception:
        return False


def ensure_image(docker_path: str, image: str = DOCKER_IMAGE) -> bool:
    """Returns True if `image` is available locally, pulling it if not.
    Never raises -- a pull failure (offline, registry unreachable) just
    means the Docker backend can't be used this run, which the caller
    treats the same as Docker being unavailable at all.
    """
    try:
        check = subprocess.run(
            [docker_path, "image", "inspect", image],
            capture_output=True,
            timeout=DOCKER_IMAGE_CHECK_TIMEOUT_SECS,
        )
        if check.returncode == 0:
            return True
    except Exception:
        return False

    try:
        pull = subprocess.run(
            [docker_path, "pull", image],
            capture_output=True,
            timeout=DOCKER_PULL_TIMEOUT_SECS,
        )
        return pull.returncode == 0
    except Exception:
        return False


def build_docker_run_command(
    docker_path: str,
    jar_path: str,
    container_name: str,
    image: str = DOCKER_IMAGE,
) -> list[str]:
    """Pure function, deliberately -- so tests can assert on the exact
    flag list without needing a real daemon. Every flag is explained in
    this module's docstring.
    """
    return [
        docker_path,
        "run",
        "--rm",
        "-i",
        "--name",
        container_name,
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=16m,noexec,nosuid",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        CONTAINER_PIDS_LIMIT,
        "--memory",
        CONTAINER_MEMORY,
        "--memory-swap",
        CONTAINER_MEMORY,  # equal to --memory: disables swap entirely
        "--cpus",
        CONTAINER_CPUS,
        "-v",
        f"{jar_path}:/sandbox/out.jar:ro",
        "-w",
        "/sandbox",
        "--user",
        f"{CONTAINER_UID}:{CONTAINER_GID}",
        image,
        "java",
        "-jar",
        "out.jar",
    ]


class DockerRunResult:
    __slots__ = ("returncode", "stdout", "stderr", "timed_out", "truncated")

    def __init__(
        self,
        returncode: int,
        stdout: str,
        stderr: str,
        timed_out: bool,
        truncated: bool = False,
    ):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out
        self.truncated = truncated


def run_in_docker(
    docker_path: str,
    jar_path: str,
    stdin_payload: str,
    timeout_secs: int,
    image: str = DOCKER_IMAGE,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> DockerRunResult:
    """Runs the compiled jar inside a locked-down, single-use container.
    Mirrors sandbox_score._compile_and_run's timeout/kill contract: on
    timeout, force-kills the container (not just the local process -- the
    local `docker run` process is just a client; killing it alone would
    leave the container running) and returns timed_out=True rather than
    raising. Output is captured via bounded_communicate, which caps the
    combined stdout+stderr this (host) process buffers, independent of
    the container's own --memory limit -- see _io_limits.py for why: a
    container's memory cgroup bounds what the process inside it can use,
    not how much of its stdout this host-side client reads into memory.
    """
    container_name = f"resonate_score_ai_{uuid.uuid4().hex[:12]}"
    cmd = build_docker_run_command(docker_path, jar_path, container_name, image)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    result = bounded_communicate(proc, stdin_payload, timeout_secs, max_output_bytes)
    if result.timed_out or result.truncated:
        _force_kill_container(docker_path, container_name)
        try:
            proc.wait(timeout=DOCKER_KILL_TIMEOUT_SECS)
        except Exception:
            pass
        return DockerRunResult(
            -1, result.stdout, result.stderr, timed_out=result.timed_out, truncated=result.truncated
        )
    return DockerRunResult(proc.returncode, result.stdout, result.stderr, timed_out=False)


def _force_kill_container(docker_path: str, container_name: str) -> None:
    """`--rm` means the container is removed once it stops, but `docker
    kill` is what makes it stop -- without this, a hung process inside
    keeps running (and holding its resource reservations) until the
    daemon itself is restarted.
    """
    try:
        subprocess.run(
            [docker_path, "kill", container_name],
            capture_output=True,
            timeout=DOCKER_KILL_TIMEOUT_SECS,
        )
    except Exception:
        pass  # best-effort -- if even `docker kill` fails/hangs, there's
        # nothing more this process can safely do synchronously; the
        # daemon's own container lifecycle is the last line of defense.
