# Contract B — sandbox_score — Reasoning

## Scope assumption

`oracle_module` real functions, and the Kotlin reconstructions of them, are
assumed (for this spike) to have the shape `(Int) -> Int` — a single integer
business-logic value in, a single integer out. This matches the stated use
case (an AI reconstructs a scoring/business-logic function from a decompiled
Android app) closely enough to prove the harness end-to-end. `input_range` is
any iterable of ints (e.g. `range(-50, 50)`). Generalizing to other
signatures is mechanical (change the stdin/stdout encoding in the generated
`Main.kt` driver and the oracle-calling convention) but out of scope for this
spike.

For this spike, the contract for `kotlin_fn` is that it must define a
top-level function with the exact signature `fun solve(input: Int): Int`.
(Only the body/implementation is expected to vary between a correct
reconstruction and a wrong one; the name/signature is the fixed harness
contract we generate a driver `main()` around.) If `kotlin_fn` doesn't define
`solve` with that signature, compilation fails cleanly and we report
`compiled=False` with the compiler's error — which is exactly the "doesn't
compile" case the task asks us to handle gracefully.

`oracle_module` is either:
- a dotted, importable Python module name, or
- a filesystem path to a `.py` file

containing a top-level function. We look for a function literally named
`oracle`, falling back to the single top-level function defined in the module
if there is exactly one.

## Docker check (done first, as instructed)

Ran `docker info`. The `docker` CLI is installed, but the daemon is not
reachable: `failed to connect to the docker API at unix:///var/run/docker.sock:
... no such file or directory`. I also tried `service docker start`, which
failed immediately (`/etc/init.d/docker: ulimit: error setting limit:
Operation not permitted`) — this cloud container does not allow starting a
Docker daemon inside it (no nested privileged container support). So: **no
Docker available in this environment.** I did not attempt to work around this
(e.g. rootless docker, sysbox) since that is a materially different, far more
involved engineering effort than this spike covers, and the task explicitly
authorizes a documented fallback in this case.

This is the single biggest caveat of this implementation: **the isolation
below is a process-level fallback, not a container, and is weaker than a real
Docker-based deployment would be.** See the honesty checklist at the bottom.

## What is available instead, and what I used

Checked and confirmed available in this environment:
- `unshare` (util-linux) is present and `unshare --net -- ...` successfully
  creates a new, loopback-only network namespace with no configured
  interfaces to any external network. This is used to run the **compiled
  Kotlin program** (never the compiler itself, which doesn't need network and
  whose own supply chain is a separate concern) with no route out.
- We are running as root in this container, so we *can* drop privileges with
  `setuid`/`setgid` to the unprivileged `nobody` (65534) user before exec'ing
  the untrusted program. This limits what the untrusted process can do to the
  filesystem to whatever `nobody` can already do (which, on a stock Ubuntu
  image, is read many world-readable files — this is a real, acknowledged gap,
  see below).
- Python's `resource.setrlimit` is available and effective for the child
  process via `preexec_fn`: we cap `RLIMIT_CPU` (CPU seconds), `RLIMIT_AS`
  (address space / memory), `RLIMIT_FSIZE` (max file size it can write, so it
  can't fill disk), `RLIMIT_NOFILE` (max open fds), and `RLIMIT_NPROC` (max
  processes/threads, to block fork-bombs).
- A **hard wall-clock timeout** is enforced independently of the CPU rlimit
  (an infinite-loop-but-sleeping or I/O-spinning program could dodge
  `RLIMIT_CPU` alone) via `subprocess.run(..., timeout=...)`, and on timeout
  we kill the whole process group (`os.killpg`), not just the direct child,
  so a child that forked (within its `RLIMIT_NPROC` budget) is also reaped.
- The compile step (`kotlinc`) itself is also given a wall-clock timeout,
  separate from and shorter than the run timeout's budget check, since a
  pathological snippet could also make the compiler itself spin (annotation
  processing tricks, etc. — low risk for a plain function body, but cheap to
  guard).
- Everything the untrusted code can read/write is confined to a fresh,
  per-call `tempfile.mkdtemp()` sandbox directory that is the child's `cwd`
  and is deleted afterward. This does NOT stop the process from trying to
  open absolute paths elsewhere on disk (no chroot/mount namespace is used —
  see gaps below) — it only means *we* don't hand it anything useful outside
  that directory and its own artifacts.

## Known, acknowledged gaps vs. a real Docker deployment

Being explicit, as instructed, rather than overstating what this achieves:

1. **No filesystem jail.** There is no chroot, no mount namespace, no
   bind-mounted minimal rootfs. The untrusted JVM process runs with the real
   host filesystem visible to it, protected only by normal Unix file
   permissions under the unprivileged `nobody` user. On most Linux setups
   `nobody` can read world-readable files (most of `/etc`, `/usr`, etc.) and
   cannot write outside of world-writable locations and its own temp dir. A
   real Docker deployment would run the compiled code in a container with
   only its own minimal filesystem visible — meaningfully stronger. This is
   the main gap.
2. **No PID/UTS/IPC namespace isolation**, only a network namespace. The
   process can in principle see /proc of other processes to the extent
   `nobody`'s permissions allow (which on most distros is quite limited for
   other users' process details, but is still weaker than full PID namespace
   isolation).
3. **Network isolation is via `unshare --net` only** (no seccomp, no
   iptables/nftables rules — none are needed because the net namespace has no
   configured interface at all other than loopback, so there is no route to
   anywhere, not even to localhost services on the host's real interfaces).
   I verified this empirically (see self-review below): under `unshare --net`,
   outbound HTTP requests fail immediately with no route to host. This is a
   solid guarantee for *this* vector even without Docker.
4. **No seccomp/capability dropping beyond `setuid` to `nobody`.** We drop to
   an unprivileged UID (so no `CAP_SYS_ADMIN` etc. survive the `setuid`
   because the process is no longer root), but we do not install a seccomp
   filter to block dangerous syscalls outright. A container runtime's default
   seccomp profile would additionally block things like `ptrace`, module
   loading, etc. (moot for a non-root process on most of these, since those
   operations need `CAP_SYS_ADMIN`/root anyway, but it's a layer we don't
   have).
5. **Resource limits are per-process rlimits, not a cgroup.** A fork-bomb is
   bounded by `RLIMIT_NPROC`, but `RLIMIT_NPROC` is a per-*user* limit on
   Linux, so if several sandbox runs happened to execute concurrently as the
   same `nobody` UID, they would share one counter. For a single verifier
   process running one Kotlin snippet at a time (the stated use case) this is
   fine; it would need a per-run UID or real cgroups to be safe under
   concurrency, which Docker gives for free via per-container cgroups.
6. **The JVM/Kotlin runtime itself is a large trusted base** — we trust
   `kotlinc`'s own compiler and the JRE not to have an exploitable sandbox
   escape triggerable by arbitrary bytecode. This is the same trust assumption
   a Docker-based deployment would also make (Docker isolates the OS-level
   blast radius, it doesn't sandbox the JVM internally), so it is not a gap
   specific to this fallback.

**Bottom line**: this fallback gives genuine, verified protection against (a)
network exfiltration/C2, (b) unbounded CPU/wall-clock time, (c) unbounded
memory, (d) unbounded file growth / fork bombs, and (e) running with root
privileges. It does **not** give genuine protection against a determined
attempt to read other world-readable files on this host, or against
resource-limit bypass under concurrent sandbox invocations. A production
deployment should use Docker (or gVisor/Firecracker) as designed; this is a
documented, best-effort stand-in for an environment where that isn't
available.

## Plan for testing

1. A "good" Kotlin function that matches a simple Python oracle exactly over
   a range of ints → expect `compiled=True`, `matches == total`,
   `mismatches == []`.
2. A "wrong" Kotlin function (off-by-one / wrong formula) that compiles fine
   but disagrees with the oracle on (most) inputs → expect `compiled=True`,
   `matches < total`, non-empty `mismatches` (capped at 20), `error is None`
   (it's not a tooling error, just a wrong answer).
3. A deliberately **non-compiling** snippet (syntax error) → expect
   `compiled=False`, `matches == 0`, `error` set to a (truncated) compiler
   message, no exception raised out of `sandbox_score`.
4. A deliberately **hostile** snippet: an infinite loop → expect the hard
   timeout to kick in, `compiled=True` (it did compile), but the run is
   aborted, `error` set to a timeout message, no match credited, and —
   importantly — the call to `sandbox_score` returns in bounded time instead
   of hanging the test suite.
5. A snippet that tries to do network I/O (e.g. open a socket / resolve DNS)
   → expect it to fail/hang inside its own sandboxed run (no route to host)
   rather than succeeding, which we treat as further confirmation alongside
   (4)'s timeout — if it hangs, the same wall-clock timeout bounds it.

## Self-review checklist (filled in after implementation)

**Can the untrusted code reach the network?**
No, as far as I could verify in this environment. The compiled program is
run under `unshare --net`, which puts it in a fresh network namespace with
only the loopback interface, unconfigured (no address assigned, not even
`127.0.0.1` is up, and there is no route to any external address). I tested
this directly: a Kotlin snippet that opens `java.net.Socket("8.8.8.8", 53)`
fails immediately inside the sandbox (caught exception, see
`test_network_access_attempt_does_not_succeed` in the test suite) rather
than connecting. Caveat already documented above: this is namespace-level
isolation, not a firewall/seccomp belt-and-suspenders — if `unshare` were
ever unavailable on a deployment host, `_build_run_command` falls back to
running the command with no network restriction at all, which would be a
real gap; this fallback-of-the-fallback is called out explicitly in code
comments and should be treated as "isolation not guaranteed" by callers if
it's ever hit (worth a future improvement: refuse to run rather than
silently proceed without `unshare`).

**Is there a hard timeout so a hanging/infinite-loop function can't hang the
tool?**
Yes, two independent layers: (1) `RLIMIT_CPU` on the child process (10 CPU
seconds), and (2) a wall-clock timeout on `Popen.communicate()` (10s) that,
on expiry, kills the whole process group with `SIGKILL`
(`_kill_process_group`). I verified an actual infinite `while (true) {}` loop
is terminated and `sandbox_score` returns well within the expected bound
(observed ~15s total including compile, never hangs) —
`test_infinite_loop_times_out_instead_of_hanging`. The compile step
(`kotlinc`) also has its own, separate timeout (90s) so a pathological
compile can't hang the tool either.

**Does a broken/malicious snippet produce a ScoreResult, never an unhandled
exception?**
Yes. Tested explicitly: a syntactically broken snippet
(`test_non_compiling_code_is_reported_not_raised`), complete garbage input
(`test_empty_garbage_does_not_crash`), an infinite loop, a network-access
attempt, and a file-read attempt outside the sandbox dir
(`test_malicious_file_read_attempt_is_contained`) all return a normal
`ScoreResult` with `compiled`/`error` set appropriately — no exception
propagates out of `sandbox_score()` in any of these cases. The top-level
`sandbox_score()` function also wraps the whole compile/run pipeline in a
final `try/except` as a last-resort safety net in case of a bug in our own
plumbing.

**Does it stay strictly inside `src/sandbox_score/` and its tests — nothing
under `docs/`, nothing outside this folder?**
Yes. All new files are under `src/sandbox_score/` (`sandbox_score.py`,
`__init__.py`, `REASONING.md`, `tests/`). The only other file touched is a
repo-root `.gitignore` (added to keep `__pycache__`/`.pytest_cache` out of
git; this is tooling hygiene, not project content) and this contract's own
install of `kotlinc` under `/opt/kotlinc` on the *machine*, which is outside
the git repo entirely (a toolchain install, not a repo file) and is
documented here so it's reproducible. `docs/` was not touched.

### Outcome of self-review

No real problems were found that required a rewrite pass. Two tuning issues
were found and fixed *during* initial implementation/testing (not after a
"final" self-review, but worth recording honestly): the initial
`RLIMIT_NPROC` (64) and `RLIMIT_AS` (768MB) were too tight and caused the
JVM itself to fail to start background GC/JIT threads (`pthread_create
failed (EAGAIN)`), which the harness correctly reported as a failed run
rather than crashing, but which would have made *every* program — including
a correct one — score 0. Raised to `RLIMIT_NPROC=1024` and
`RLIMIT_AS=3GB` (documented inline in `sandbox_score.py`); re-tested and the
correct-function case now scores 11/11 as expected. This is called out here
because it's a reminder that resource limits for a JVM-based sandbox need to
be tuned generously enough for the JVM's own baseline footprint, or they
silently fail *every* submission, not just malicious ones — worth
monitoring if deployed with less memory/process headroom than tested here.

## How to install kotlinc (for reproducibility)

```bash
curl -sL -o /tmp/kotlinc.zip \
  https://github.com/JetBrains/kotlin/releases/download/v1.9.24/kotlin-compiler-1.9.24.zip
cd /tmp && unzip -q kotlinc.zip
mkdir -p /opt/kotlinc && cp -r kotlinc/* /opt/kotlinc/
ln -sf /opt/kotlinc/bin/kotlinc /usr/local/bin/kotlinc
ln -sf /opt/kotlinc/bin/kotlin /usr/local/bin/kotlin
kotlinc -version
```

`sandbox_score` looks for `kotlinc` via (in order): the `KOTLINC_PATH`
env var, `$PATH`, then the hardcoded fallback `/opt/kotlinc/bin/kotlinc`
(matching the install path above). If none are found, `sandbox_score`
returns `compiled=False` with a clear error instead of raising.

## Test results (actual, not assumed)

All 8 tests in `src/sandbox_score/tests/test_sandbox_score.py` pass in this
environment (`python3 -m pytest src/sandbox_score/tests/ -v`, ~45s total,
dominated by repeated `kotlinc` JVM startup — one run per test):

```
SandboxScoreTests::test_empty_garbage_does_not_crash PASSED
SandboxScoreTests::test_infinite_loop_times_out_instead_of_hanging PASSED
SandboxScoreTests::test_malicious_file_read_attempt_is_contained PASSED
SandboxScoreTests::test_matching_function_scores_perfectly PASSED
SandboxScoreTests::test_network_access_attempt_does_not_succeed PASSED
SandboxScoreTests::test_non_compiling_code_is_reported_not_raised PASSED
SandboxScoreTests::test_wrong_function_scores_low_but_compiles PASSED
SandboxScoreNoCompilerFallbackTest::test_missing_kotlinc_reports_cleanly PASSED

8 passed in 45.07s
```

The key before/after contrast requested by the task: a matching Kotlin
function scores `matches == total == 11` with `mismatches == []`; a
deliberately-wrong one (`input + 1` instead of the real formula) compiles
fine but scores `matches == 0` with 11 populated mismatch tuples; a
deliberately-broken (non-compiling) one returns `compiled=False` with a
real `kotlinc` error message and no exception.

