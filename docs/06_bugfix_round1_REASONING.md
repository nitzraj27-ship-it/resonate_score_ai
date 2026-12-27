# Bug-fix round 1 — reasoning

Triggered by an explicit ask: before relying on Docker-based sandboxing,
re-review the whole codebase for real security issues and edge
cases/bugs, with three independent review passes (one per module:
decompile_filter+cli, sandbox_score+Docker, investigate), and specifically
check whether any internal build-process artifacts are visible in real
tool output (CLI stdout/stderr, the generated Markdown report).

All three reviews ran fresh — re-reading and re-verifying the actual code
rather than trusting any prior REASONING.md's claims — and each one ran
the real test suites plus its own hand-built adversarial inputs against
the real code, not just reasoning about it abstractly. Every finding
below was independently reproduced before being fixed; nothing here is
taken on the reviewing agent's word alone.

## Findings fixed

### 1. Internal build-process labels leaking into the user-facing report
**Found by:** the decompile_filter/cli review and the investigate review,
independently, from two different angles.

`cli.py`'s `_failure_report()` embedded literal `"(Task A)"` / `"(Task C)"`
into the Markdown report on any early pipeline failure — a very common
path (missing jadx, bad provider id, unauthenticated CLI, etc). Fixed by
removing the labels entirely and renaming stages to plain descriptions
("decompiling the APK", "investigating the decompiled source").
Regression test: `tests/cli/test_cli.py::
test_failure_report_never_contains_internal_task_labels`.

### 2. Two real crashes that bypassed the "always write a report" guarantee
**Found by:** the decompile_filter/cli review.

An unrecognized `--provider` value (`make_provider` raising `ValueError`)
and a pathologically long APK filename (a raw `OSError` from the
filesystem) both propagated past `run()`'s narrow, type-specific
`except` clauses, so NO report was written at all — directly
contradicting the module's own stated design. Fixed by widening each
stage's exception handling to `except Exception`, which still preserves
the specific, useful error message of every known exception type (they're
all still `Exception` subclasses) while also catching anything
unanticipated. Regression tests:
`test_bad_provider_id_still_produces_a_written_report`,
`test_pathologically_long_apk_name_still_produces_a_written_report`.

### 3. Full host APK path disclosed in the report
**Found by:** the investigate review.

`meta["apk"]` was the raw `--apk` CLI argument, which in real/scripted
use is very often an absolute path (`/home/alice/clients/acme-corp/
app.apk`) — disclosing the *host's* directory layout (usernames,
client/project names) in a report explicitly meant to be shared. Fixed by
showing only `Path(apk_path).name` in the report; the full path is still
used internally for the actual decompile step. Regression test:
`test_report_shows_only_apk_basename_not_full_host_path`.

### 4. Host environment variables leaking into the report via a compile error
**Found by:** the sandbox_score/Docker review — demonstrated live, not
theoretically: this project's own build environment's `JAVA_TOOL_OPTIONS`
(containing an internal proxy host/port) appeared in a compile-failure
error message, which flows verbatim into `ScoreResult.error` and then the
report.

Root cause: the kotlinc compile subprocess was run with
`env={**os.environ, "JAVA_TOOL_OPTIONS": ""}` — the *entire* host
environment, with only one variable blanked. Fixed with a new
`_compile_env()` that passes through only the small, specific set kotlinc
actually needs (`PATH`, `HOME`, blanked `JAVA_TOOL_OPTIONS`/
`_JAVA_OPTIONS`, and `JAVA_HOME`/`KOTLIN_HOME` only if set) — mirroring
the run step's env, which was already this minimal. Verified live with a
fake secret injected into `JAVA_TOOL_OPTIONS`: no longer appears in the
resulting error.

### 5. Unbounded stdout buffering could OOM the host process
**Found by:** the sandbox_score/Docker review — demonstrated live: a
simple Kotlin print-loop grew the *host* orchestrator process's own RSS
by several GB within the run timeout window. `RLIMIT_AS`/`--memory` only
bound the sandboxed child's own address space, not how much of its stdout
this process buffers via plain `communicate()`.

Fixed with a new shared helper, `src/sandbox_score/_io_limits.py`'s
`bounded_communicate()`, used by both the unshare path and the Docker
path: reads stdout/stderr in a bounded loop via background threads (so a
large stdin payload can't deadlock against undrained output) and kills
the process the instant combined output exceeds a cap (10MB default),
rather than after the fact. Regression tests: a real, unmocked
subprocess-level test suite (`test_io_limits.py`) plus a real end-to-end
test through `sandbox_score()` itself reproducing the exact print-loop
scenario (`test_runaway_print_loop_is_capped_not_left_to_grow_host_memory`),
which now returns in ~10s instead of growing host memory unboundedly.

### 6. Last-resort exception handler leaked a full host-path traceback
**Found by:** the sandbox_score/Docker review — demonstrated live by
forcing the path: the resulting `ScoreResult.error` contained a literal
absolute path like `/home/.../sandbox_score.py:302`.

Fixed: the full traceback now goes to stderr only (for local debugging),
never into the report; the report gets a short, truncated exception
message only.

### 7. A stray print could wrongly tank a correct reconstruction's score
**Found by:** the sandbox_score/Docker review. Matching output to input
by raw line *position* meant any incidental extra output line (a stray
debug `println` left in by the AI, very plausible for LLM-generated code)
shifted every subsequent comparison by one, corrupting the score of an
otherwise-correct function. The review confirmed this never produces a
false *pass* (desync only ever pushes scores down), but it's a real
fairness/accuracy bug given the tool's whole purpose is scoring
reconstructions fairly.

Fixed by tagging every real result line with its input's index
(`__SANDBOX_SCORE_RESULT__:<idx>:<value>`) and scoring by that index
instead of raw position — any untagged stray line is now simply ignored,
not consumed as data. Regression test:
`test_stray_print_does_not_desync_an_otherwise_correct_function`.

### 8. Parser: a repeated section header could silently drop a found secret
**Found by:** the investigate review — demonstrated live: a response that
repeats `## SECRETS` later (the model second-guessing itself) made an
earlier, genuinely-found secret vanish from the result with zero
indication, even though it's still in `raw_response`.

Root cause: `_split_sections()` stored one body per header name in a
plain dict — last occurrence silently overwrote any earlier one. Fixed:
`_split_sections()` now keeps every occurrence; list-shaped sections
(SECRETS, CLASSES_TRACED) concatenate all substantive occurrences instead
of keeping only one, so nothing found is ever lost to a later repeat.
Regression test:
`test_repeated_section_header_does_not_silently_drop_a_found_secret`.

### 9. Parser: a nested code fence silently truncated the reconstructed function
**Found by:** the investigate review — demonstrated live: a function body
legitimately containing its own triple-backtick (e.g. documenting a
markdown sample in a Kotlin raw string) caused the lazy fence regex to
stop at that inner fence, silently producing a broken fragment that then
looked like "the AI failed to reconstruct the logic" in the report, when
the real cause was this parsing bug.

Fixed: the fence regex is now greedy (matches to the *last* closing fence
in the section, not the first), correctly handling the common case where
the model closes the block with a single final fence. Regression test:
`test_nested_triple_backtick_does_not_truncate_reconstructed_function`.

### 10. Parser: an unclosed fence's fallback left a visible fence marker
**Found by:** the investigate review. If a response is cut off before the
closing fence, the fallback returned the raw section text including the
literal opening ` ```kotlin ` marker, which then got double-fenced when
`report.py` wrapped it in its own fence. Fixed: the fallback now strips a
leading fence marker. Regression test:
`test_unclosed_fence_fallback_strips_leading_fence_marker`.

### 11. Report: backtick/HTML injection in table cells
**Found by:** the investigate review — demonstrated live, through the
real parser, not a hand-built object: a backtick inside an AI-reported
secret value broke out of its `` ` `` code span, letting raw HTML
(`<b>injected</b>`) ride unescaped into the rendered Markdown, which
would render as live HTML in any viewer that renders embedded HTML
(GitHub, browser/editor previews).

Fixed: a new `_escape_cell()`/public `escape_markdown_text()` HTML-escapes
(in addition to the existing `|` escaping) every AI-or-exception-derived
string before it reaches a table cell or the failure-report text in
`cli.py` — so even if a backtick breaks a code span, there's no live
markup left to render. Regression test:
`test_backtick_in_secret_value_cannot_inject_html_into_the_report`.

### 12. Report: confidence notes could leak other sections' raw content
**Found by:** the investigate review — demonstrated live: `report.py`
used to re-derive the Confidence Notes section itself via an unanchored
`raw_response.upper().find("CONFIDENCE_NOTES")` substring search,
completely bypassing the already-correctly-parsed sections. If the
model's own free-form narrative happened to mention that string before
the real section, the report's Confidence Notes block would start from
that wrong occurrence and include a raw dump of every later section's
markup.

Fixed at the root: `InvestigationResult` gained a proper
`confidence_notes` field (additive, defaulted, so existing construction
elsewhere is unaffected), parsed once in `parser.py` the same way every
other section is; `report.py` just renders it now, with no re-derivation
from `raw_response`. Regression test:
`test_confidence_notes_does_not_leak_other_sections_raw_markup`.

### 13. Defense-in-depth: `--` separator before the prompt in ClaudeCodeProvider
**Found by:** the investigate review, flagged as a latent footgun, not a
present vulnerability (today's prompt is always a fixed template, never
attacker-controlled). Added `--` before the prompt argument in the
`claude` CLI invocation so a future caller passing an untrusted prompt
starting with `-` can't have it misread as a flag. Verified against the
real `claude` CLI that this doesn't change behavior (`-p`/`--print` is a
boolean flag; the prompt is the positional `[prompt]` argument per
`claude --help`'s own usage line, and `--` correctly marks end-of-options
before it).

## Explicitly checked and found NOT to be a problem

- No command injection or shell interpolation anywhere (`decompile_filter`,
  `cli.py`, `sandbox_score`, `docker_backend`, `providers.py` all use
  argument-list `subprocess` calls, never `shell=True`).
- No path traversal via `--apk`/`--out` (`Path.stem` semantics block it).
- Privilege drop under the unshare backend is correctly ordered (verified
  live: a snippet that shells out to `id -u` returns 65534, not 0).
- Network isolation works under both backends.
- `RLIMIT_NPROC` genuinely bounds a thread-bomb.
- Timeout + process-group/container kill works, including for forked
  child processes.
- `sandbox_score()`'s cleanup (`finally: shutil.rmtree(...)`) covers every
  exit path.
- Docker command construction matches the stated design exactly (every
  isolation flag present and correctly valued).
- Parser has no ReDoS / pathological-input slowdown (tested up to 2.2MB
  inputs, 20,000 header-like lines, all well under 100ms).
- Internal task-label comments/docstrings (`"Task B"` etc. in
  `models.py`, `report.py`, a test-file docstring) are never interpolated
  into any generated output — traced explicitly, confirmed by two
  independent reviews from different angles. Left as legitimate internal
  documentation rather than scrubbed, since the actual concern (output
  visibility) doesn't apply to them.

## Addendum: found during a live CLI audit (same branch, follow-up pass)

Before moving to broader testing, the actual CLI entry point (`cli.main()`,
not just `cli.run()`) was exercised live for the first time: a real test
APK built with `javac`+`jar`, decompiled with real `jadx`, run through
real argparse, both a real (unauthenticated) `claude-code` failure path
and a full success path (provider substituted only because no credentials
exist in this sandbox). This surfaced four more real, concrete issues:

### 14. jadx inherits the full host environment, same leak class as finding #4
**Found by:** re-tracing `decompile_filter/core.py`'s jadx subprocess call
after the live audit, then demonstrated live: jadx is itself a JVM
program, and (confirmed by direct comparison, full-env vs minimal-env, on
identical input) it prints the exact same "Picked up JAVA_TOOL_OPTIONS:
..." banner containing this host's real internal proxy configuration that
kotlinc did -- just in a second location finding #4's fix didn't touch,
because the decompile-focused review pass and the sandbox_score-focused
review pass each looked at a different subprocess call. This only reaches
the report if jadx itself exits non-zero (its own stdout/stderr get
embedded in `DecompileError`'s message); jadx was found to treat a
malformed/corrupt archive as a soft, continuable warning (exit 0, no
output) rather than a hard failure, but a genuine jadx-level failure
(OOM, bad flags, disk-full, etc.) would still hit the embedding path.
Fixed the same way as #4: a `_jadx_env()` helper passing through only
`PATH`/`HOME`/`JAVA_HOME` plus blanked `JAVA_TOOL_OPTIONS`/`_JAVA_OPTIONS`.
Verified live with a direct side-by-side: identical zip-parse failure and
stack trace under both envs, but the real secret only appears under the
unfiltered one -- confirming the fix closes the leak without changing
jadx's actual decompilation behavior.

### 15. `--input-range` had no upper bound -- a host-memory-exhaustion DoS from one flag
**Found by:** tracing `--input-range`'s path end to end after the live
audit. It's parsed straight from CLI text (`int(p) for p in
args.input_range.split(":")`) with no size check, then `sandbox_score()`
immediately does `inputs = list(input_range)` and
`"\n".join(str(x) for x in inputs)` -- materializing the *entire* range as
a Python list and then a single string, in this (host) process's memory,
before any sandbox boundary is reached. `--input-range 0:5000000000`
would attempt a many-GB allocation purely from one flag. Not triggered
live against the shared container (that would risk actually OOMing it),
but traced conclusively in code, then the fix verified live instead:
the same oversized value is now refused in 0.049s, before any decompile
or AI-investigation work is attempted.

Fixed in two places: `cli.py`'s `main()` rejects an oversized range
immediately (exit code 2, before touching the APK at all -- avoids
wasting a real decompile+investigation call on a request that's going to
be refused anyway), and `sandbox_score()` itself also refuses one
(`MAX_INPUT_RANGE_SIZE = 2_000_000`, ~100x the default), returning a
normal `ScoreResult(compiled=False, error=...)` rather than raising --
consistent with the module's own documented "never raises" contract --
as defense-in-depth for anyone calling it directly, bypassing the CLI.

### 16. Exit code didn't distinguish "pipeline stopped" from real success
**Found by:** the live audit -- the real unauthenticated-`claude-code`
run above printed "Report written to ..." and exited 0, identical to the
full-success run, even though the report's own body said "Pipeline
stopped." A script checking `$?` alone (the normal thing to do after a
CLI tool) couldn't tell the two apart; only the report's text could, and
nothing structured said so.

Fixed: `run()` now returns a small `RunOutcome(report, completed)` instead
of a bare string (`completed` is true once the pipeline reaches a full
report with a score section, regardless of what that score says -- an
honest low/zero score is a valid result, not a pipeline failure, so only
an early decompile/investigate-stage stop counts as "not completed").
`main()` uses this to exit `3` (`EXIT_PIPELINE_STOPPED`) distinctly from
`0` (full success) and `2` (a CLI usage error). Verified live: the same
unauthenticated-provider run that used to exit 0 now exits 3, with the
report unchanged and still written.

### 17. Zero test coverage of `main()`/argparse itself
**Found by:** noticing every existing CLI test called `cli.run()`
directly, never `cli.main()` with an argv list -- meaning argparse
parsing, exit codes, and stdout/stderr were entirely unverified by any
automated test, only by ad hoc manual runs. Added six tests that call
`cli.main()` with a real argv list: missing required arg, malformed
`--input-range`, oversized `--input-range`, a full success path (exit 0),
a pipeline-stopped path (exit 3), plus confirmed and documented one minor
inconsistency along the way: argparse's own required-argument check
calls `sys.exit()` directly (raises `SystemExit`), while this project's
own `--input-range` checks return an int from `main()` -- both produce
the same real process exit code when run as `python cli.py ...`
(`raise SystemExit(main())` handles either shape), but it's a split worth
unifying if `cli.main()` is ever called in-process rather than only via
subprocess.

## What's deliberately NOT fixed yet (by design, not oversight)

Two gaps the live audit also found are real, but out of scope for this
pass -- explicitly deferred to the upcoming 4-agent industry-standard
review (one agent per module: decompile_filter, investigate+providers,
sandbox_score+Docker, cli.py), because both are judgment calls that
deserve research rather than a quick patch:

- **Only `claude-code` is a real provider.** `codex`, `claude-api`, and
  `local:<model>` are `NotImplementedError` stubs, and there's no
  `--api-key` flag or env-var plumbing at all, even though
  `ClaudeApiProvider.__init__` already expects a key.
- **The AI-investigation subprocess itself is unsandboxed.** Unlike the
  verification step (network-isolated, read-only root, resource-limited),
  the `claude`/`codex` CLI subprocess that actually reads the user's
  decompiled app runs with full filesystem and network access and (same
  bug class as #4/#14) the full host environment. Unlike the verification
  step, this one has a genuine, legitimate need for *some* network access
  (to reach its own AI backend), so it can't simply copy the
  `--network none` approach -- it needs its own design, informed by how
  real products sandbox AI coding agents, not a copy-paste.

## Verification

Every fix above has a dedicated regression test reproducing the original
finding against the real, fixed code (not a weakened/mocked version of
the scenario), plus the full pre-existing suite was re-run after each
change. Final combined suite after the addendum: **81/81 passing**
(decompile_filter + cli + sandbox_score + docker_backend + io_limits +
investigate), including real jadx, real kotlinc compile-and-run, real
environment-detection tests, and (new) real `cli.main()`/argparse tests
-- not just mocks. The jadx-env-leak and exit-code fixes were each also
verified live, as a real subprocess invocation, not only via pytest.

## Addendum 2: the 4-agent industry-standard review and its fix round

Per the user's own explicit ask after the live CLI audit above: four
background agents, one per real module (decompile_filter;
investigate+providers; sandbox_score+docker_backend; cli.py), each
researched 2-4 *named* industry standards relevant to their module (OWASP
ASVS, the OWASP Top 10 for LLM Applications, CWE entries, the CIS Docker
Benchmark, clig.dev, sysexits.h, and others -- cited per finding below),
assessed the real code against them, and independently re-verified
everything themselves (real adversarial inputs, real subprocess runs, not
just reading the prior REASONING.md and trusting it). All four finished
with extensive, non-overlapping, independently-verified findings. This
addendum covers the fix-now bucket the user asked to apply before
reviewing judgment calls; see "What's still deliberately NOT fixed" below
for the items held back for the user's own sign-off.

### 18. `sandbox_score()`'s new input-range cap was itself checked too late
**Found by:** the sandbox_score+docker_backend agent, live, in code
written earlier the same day (this same bug-fix round's finding #15). The
cap (`MAX_INPUT_RANGE_SIZE`) was enforced via `len(list(input_range))` --
materializing the *entire* iterable before ever checking its length. For
a direct caller bypassing the CLI (the CLI's own separate pre-check,
pure integer arithmetic, was and is unaffected) with a generator that's
cheap-until-some-point, the dangerous cost was already paid before the
refusal fired; and if the iterable raised partway through, the exception
propagated completely unhandled, violating `sandbox_score()`'s own
documented "never raises" contract. Reproduced live with a generator
yielding past the cap, and a second one raising partway through.

Fixed: the probe now uses `itertools.islice(input_range, MAX_INPUT_RANGE_SIZE + 1)`
wrapped in `try/except Exception`, so at most `MAX_INPUT_RANGE_SIZE + 1`
items are ever materialized regardless of what `input_range` actually is,
and a raising iterable is reported through the normal `ScoreResult.error`
channel instead of propagating. Two new regression tests assert the probe
never over-consumes and that a mid-iteration exception is reported, not
raised.

### 19. The output-cap truncation message blamed the wrong thing
**Found by:** the sandbox_score+docker_backend agent, live. The new
`MAX_INPUT_RANGE_SIZE = 2,000,000` cap (finding #15) was never
coordinated with the pre-existing `MAX_RUN_OUTPUT_BYTES = 10MB` cap: a
run of 250,000 inputs (12.5% of the new ceiling) against the exact
*correct* reconstruction hit the output cap and was reported as "likely a
runaway print loop" -- normal, legitimate output volume mislabeled as a
bug in the AI's own code, undermining this tool's whole "honest exposure
report" principle.

Fixed: a new `_output_cap_hint(total)` helper returns a
total-count-aware message ("N inputs were requested... may simply mean
the range was too large") instead of the old unconditional "runaway
print loop" phrasing when `total` is large enough that volume alone
plausibly explains the truncation; wired into both the Docker-path and
unshare-path truncation errors.

### 20. Timeout-to-kill latency could run ~2x the configured timeout
**Found by:** the sandbox_score+docker_backend agent, live-instrumented
with two independent repros (a `yes`-flooding grandchild, and a
disk-fill-only variant with no stdout). On a wall-clock timeout,
`bounded_communicate()` only *set a flag*; the actual kill happened only
after it returned, delayed by up to two sequential 5-second
thread-join grace periods if a (grand)child kept stdout/stderr open. A
configured 10s timeout measured ~20.0s end-to-end. Not an escape (nothing
was left orphaned), but a real tail-latency / DoS-amplification gap.

Fixed: the wall-clock-timeout branch in `bounded_communicate()` now kills
the process immediately, symmetric with the byte-cap branch (which
already did). The existing infinite-loop-timeout test's bound was
tightened from 60s to 20s as its own regression test.

### 21. A compiler `PermissionError`'s own message text could leak a host path
**Found by:** the sandbox_score+docker_backend agent. The already-fixed
last-resort-handler traceback suppression (round 1, finding #6) is
narrower than it looked: only `subprocess.TimeoutExpired` was caught
around the kotlinc compile call, so a genuine `PermissionError` (e.g.
from a bad `KOTLINC_PATH`) fell through to the generic last-resort
handler, which doesn't scrub a real exception's own *message text* (only
its traceback) -- and `PermissionError`'s message embeds the full path it
failed on.

Fixed: a new `except OSError as exc` branch around the compile
`subprocess.run` call reports `f"failed to execute kotlinc
({type(exc).__name__}): check that {Path(kotlinc_path).name!r} is a
valid, executable kotlinc binary"` -- the error *type* and the
binary's *basename*, never the raw exception text that would carry the
full path. New regression test confirms the path is absent and
`PermissionError` (the type) is present.

### 22. Parser: several plausible header-formatting variants made a whole section vanish
**Found by:** the investigate+providers agent (OWASP Top 10 for LLM
Applications 2025, LLM02 Sensitive Information Disclosure), sweeping 17
plausible header variants a model might produce. `_HEADER_RE` required
0-3 leading `#`s and nothing else; a 4th-level heading (`#### SECRETS`),
a blockquoted heading (`> ## SECRETS`), a closed ATX heading
(`## SECRETS ##`), and a trailing period instead of a colon
(`CONFIDENCE_NOTES.`) all failed to match -- demonstrated end-to-end: both
a genuine secret and the genuine reconstructed function vanished from the
report with zero error when the model nested its final answer one
heading level deeper than expected.

Fixed: `_HEADER_RE` now tolerates up to 6 `#`s (ATX's real max, not an
arbitrary 3), an optional leading `>`, an optional trailing run of `#`s,
and a trailing `.` as an alternative to `:`. Deliberately NOT widened to
tolerate bullet/numbered-list-wrapped headers (e.g. `- ## SECRETS`) --
considered and rejected as too permissive, risking false-positive header
detection inside ordinary prose. New regression test covers all four
variants in one response.

### 23. Parser: an earlier "decoy" section could beat the model's real final answer
**Found by:** the investigate+providers agent -- a sophisticated finding
matching this project's own threat model directly. `_merge_scalar_section`
(used for `RECONSTRUCTED_FUNCTION`/`CONFIDENCE_NOTES`) returned the
*first* substantive occurrence of a repeated header, not the last.
Demonstrated: a decoy string in the AI's own exploration narrative --
explicitly labeled by the model itself as a decoy it's disregarding --
beat the model's real, correctly-labeled, final answer, simply because it
appeared first. Since app content under investigation is attacker-
controlled by this project's own premise, a planted decoy resembling a
section header is a realistic adversarial input, not a contrived one.

Fixed: `_merge_scalar_section` now prefers the *last* substantive
occurrence instead of the first -- the model is always instructed to give
its authoritative answer last, so the last occurrence is both the most
recent and the most trustworthy one. New regression test reproduces the
decoy-then-real-answer pattern and asserts the real one wins.

### 24. Parser: a secret value containing a literal `|` was silently truncated
**Found by:** the investigate+providers agent. `_parse_kv_bullets` split
unconditionally on every `|` in a line; a secret value shaped like
`51|4a|2c|19` (a pipe-delimited byte list -- the prompt never specifies a
sub-delimiter, so this is a plausible model choice, not a contrived
edge case) was silently cut down to `"51"`, with the rest dropped and no
error raised -- corrupting the one thing this tool's whole job is to
report faithfully.

Fixed: the split is now a regex that only treats `|` as a field separator
when it's immediately followed by one of the section's own recognized
keys and a `:` (e.g. `| location:`); a `|` anywhere else in a value is
left alone. New regression test confirms a pipe-containing value survives
intact alongside correctly-parsed `location`/`encoding` fields.

### 25. Report: Unicode bidi-control characters passed through unescaped
**Found by:** the investigate+providers agent (the "Trojan Source" class,
CVE-2021-42574, verified independently against NVD before writing the
fix). HTML-escaping alone never touches bidi-control characters (none is
`<`, `>`, or `&`), so a value containing e.g. U+202E (RIGHT-TO-LEFT
OVERRIDE) could make a viewer that applies bidi reordering display text
whose visual order doesn't match its real content -- with no markup of
any kind needed.

Fixed: `_escape_cell` now strips the nine characters implicated in
Trojan Source (LRE/RLE/PDF/LRO/RLO/LRI/RLI/FSI/PDI) outright, since none
has any legitimate meaning in this tool's output. New regression test
covers both a table cell and free-flowing text (confidence notes).

### 26. Report: `[text](javascript:...)` link syntax wasn't neutralized
**Found by:** the investigate+providers agent, confirmed against three
real Markdown renderers. A value shaped like a Markdown link was only
*accidentally* inert in a table cell (saved by cell-splitting and
backtick-wrapping as a side effect of where it happened to be embedded,
not by deliberate escaping) -- and turned out to be live-exploitable
right now, not just in theory, in the one section that isn't
backtick-wrapped: `_confidence_notes`, which rendered free text via a
direct `html.escape` call rather than the shared cell-escaping helper.
Verified against `python-markdown`: the escaped form renders as inert
literal text, the unescaped form renders a real `<a href="javascript:...">`.

Fixed: `_escape_cell` now also backslash-escapes `[` / `]`, so
AI-controlled text can never form link syntax at all; `_confidence_notes`
now routes through the shared `escape_markdown_text` instead of calling
`html.escape` directly, closing the one place those protections were
actually missing in practice. New regression test renders the result
through a precise unescaped-link-syntax check (a naive substring check
doesn't work here: an escaped `\]` still leaves the literal substring
`](` sitting in the raw text, since the backslash precedes the bracket
rather than removing it).

### 27. `ClaudeCodeProvider` inherited the full host environment -- broadest instance of this leak class
**Found by:** the investigate+providers agent, live, with this exact
sandbox's *real* credentials: a fake `claude` binary harness confirmed
`AWS_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `GH_TOKEN`, `GITHUB_TOKEN`,
and `CLOUDSDK_AUTH_ACCESS_TOKEN` all reached the subprocess, since
`ClaudeCodeProvider.run()` had no `env=` override at all -- same bug
class as findings #4 and #14 (kotlinc, jadx), but broader: this one leaks
on every ordinary successful run, not just a crash/error path, since
there's no narrow "only visible in an error message" containment at all.

Fixed: a new `_claude_subprocess_env()` builds a real allowlist (not a
blank-plus-two-vars override like kotlinc/jadx get, since this
subprocess has a genuine network need) -- `PATH`, `HOME` (so `claude`
still finds the user's own `claude login` state), `ANTHROPIC_API_KEY`/
`ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_BASE_URL`, and the standard proxy/CA-
bundle variable families. Everything else, AWS/GH/CloudSDK credentials
included, is stripped. New regression test confirms the exact leaked
variables from the live finding are absent while the allowed ones survive.

### 28. The AI-investigation subprocess had no tool restriction at all
**Found by:** the investigate+providers agent (OWASP Top 10 for LLM
Applications 2025, LLM06 Excessive Agency) -- flagged as a large, cheap
win. The prompt only ever needs read-only exploration (per the
`AttackerProvider` contract's own docstring), but the CLI invocation
granted whatever its default tool set is.

Fixed, after checking the real installed binary's own `--help` directly
(found independently, going further than the reviewing agent's own
narrower `--disallowedTools` suggestion): `--restricted --tools
"Read,Grep,Glob"`. `--restricted` removes the code-running tools and
WebFetch, ignores project/local settings files (relevant specifically
because `source_dir` is attacker-controlled decompiled output -- a
planted `.claude/settings.json` in it must not be able to grant itself
more tools), confines file tools to the working directory, and refuses
`bypassPermissions`; `--tools` then narrows the built-in set itself down
to exactly `Read,Grep,Glob`, so `Write`/`Edit`/`NotebookEdit` (not
covered by `--restricted`'s own removal) are excluded too. Verified live
against the real installed binary: both flags are accepted and the
invocation proceeds to the authentication stage, not a parse error.

### 29. No output cap on the `claude` subprocess
**Found by:** the investigate+providers agent -- same bug class as
finding #5 (sandbox_score's own run step), just not reapplied here.
`ClaudeCodeProvider` used `subprocess.run(..., capture_output=True)`,
buffering unbounded output into this host process's own memory.

Fixed: switched to `subprocess.Popen` plus the same `bounded_communicate`
helper `sandbox_score/_io_limits.py` already provides (imported directly
rather than duplicated -- see the comment in `providers.py`: unlike the
small, simple, genuinely-per-module `_compile_env`/`_jadx_env` helpers,
`bounded_communicate` is substantial, already-tested logic, including the
timeout-kill-latency fix from finding #20, and duplicating it would mean
carrying a second copy of that same bug surface forward). New regression
test confirms a truncated result raises a clear `ProviderError`.

### 30. jadx: a flag-shaped filename could be silently misread as a flag
**Found by:** the decompile_filter agent, verified both ways. A file
named exactly `--no-res` (a real jadx flag) passed as the APK path gets
silently misread as that flag rather than as the input path, with no
error; confirmed jadx has no `--` end-of-options marker to fall back on
either (it makes things worse, not better, when tried).

Fixed: `_run_jadx` now resolves `apk_path`/`out_dir` to absolute paths
before building argv -- an absolute path always starts with `/`, which
can never be parsed as a flag. New regression test uses a real file
literally named `--no-res` and confirms the absolute form reaches argv.

### 31. jadx version safety: two real CVEs, neither previously enforced
**Found by:** the decompile_filter agent, who found jadx pinned at 1.5.1
sits outside two real CVE ranges by luck, not by any enforced floor.
Independently re-verified directly against NVD/OSV/the GitHub security
advisories before writing the fix (not taken on the agent's word), which
also surfaced a *second*, higher-severity CVE the agent hadn't found:

- An un-numbered zip-slip path-traversal bug, fixed before 1.5.0.
- **CVE-2026-54684** (CWE-22, CVSS 7.0): a malicious `.xapk` archive's
  XAPK-loader plugin code can write entry contents outside the intended
  unpack directory. Affects 1.5.2-1.5.5 inclusive, fixed in 1.5.6.
  Directly reachable through this project's own invocation, since
  `decompile_and_filter`'s own docstring says it accepts "any
  jadx-supported archive", not just `.apk`.
- **CVE-2026-42049** (CWE-94, CVSS 8.4, found independently while
  verifying the above): Groovy code injection via a malicious
  `AndroidManifest` `versionName`, when jadx's Gradle-project-export
  feature is used and the exported project is then opened or built.
  Affects every version below 1.5.6 -- a wider range than the CVE above --
  but NOT reachable through this project's own invocation: `_run_jadx`
  never requests a Gradle export and nothing here opens/builds one.

Fixed with a version check that hard-blocks only what's directly
reachable through this project's own usage (the pre-1.5.0 zip-slip bug
and the CVE-2026-54684 range), and separately warns (without blocking)
when running below the fully-recommended 1.5.6 floor otherwise -- hard-
blocking on CVE-2026-42049 alone would stop every run on an otherwise-
fine install over a feature this tool never invokes, including this
project's own pinned dev/test version (1.5.1, which sits in the safe gap
between the two blocked ranges but still gets the general upgrade
warning). Fails open if the version can't be parsed at all. New
regression tests cover version parsing, both blocked ranges, the warning
case, the fully-safe case, and failing open on unparseable output.

### 32. jadx had no network-namespace isolation or resource limits
**Found by:** the decompile_filter agent -- "no network access at
runtime" was only a code-comment claim, never enforced, and there was no
CPU/memory rlimit at all.

Fixed: `_run_jadx` now wraps the command in `unshare --net` when
available (a fresh network namespace with no configured interfaces --
mirrors `sandbox_score.py`'s own `_build_run_command`, minus
`--setuid`/`--setgid`, since jadx must keep running as the invoking user
to read/write the real APK path and out_dir the caller supplied), and a
new `preexec_fn` applies `RLIMIT_CPU` (tied to the caller's own configured
timeout), a generous `RLIMIT_AS` backstop (6GB -- a JVM reserves a lot of
virtual address space up front, and a real APK can legitimately need a
sizeable heap, so this guards against truly unbounded growth, not normal
operation), and `RLIMIT_FSIZE` (200MB per file). Falls back to running
jadx directly if `unshare` isn't on the host, same graceful-degradation
style as `sandbox_score.py`. All three real jadx integration tests
(decompile, filter, corrupt-input) still pass with this wrapping in
place, confirming it doesn't interfere with real decompilation.

### 33. `filter_noise_packages` had no containment check of its own
**Found by:** the decompile_filter agent -- noted as defense-in-depth,
not a live bug: jadx's own zip-slip handling and its not materializing
zip-entry symlink metadata as real OS symlinks were both independently
confirmed solid. But `filter_noise_packages` itself had no assertion
that what it's about to unlink is actually inside `sources_dir`.

Fixed: before unlinking a matched file, its resolved real path is
checked against `sources_dir`'s own resolved real path; a mismatch raises
`DecompileError` instead of deleting. This protects against a future jadx
version or an alternate decompiler plugged in here with different
guarantees, not just today's. New regression test plants a real symlink
inside a noise-package directory pointing outside `sources_dir` and
confirms it's refused, not deleted.

### 34. No cap on the input archive's aggregate decompressed size
**Found by:** the decompile_filter agent, live-demonstrated: 100 entries
of 15MB each (each individually under jadx's own per-entry ratio/size
detection) wrote 1.5GB to disk in two seconds from a 1.5MB input zip --
nothing anywhere capped cumulative decompressed size, scaling to a
multi-terabyte worst case given jadx's own 100,000-entry cap.

Fixed: a new pre-flight check (`_check_decompressed_size`) sums every
entry's *declared* size from the zip's central directory -- never by
extracting anything -- before jadx ever runs, and refuses anything over
2GB (generous for any legitimate real-world APK, far short of a
disk-exhaustion size). Fails open if the input can't even be parsed as a
zip, leaving that failure to jadx's own clearer error. New regression
tests build real (if tiny-on-disk, highly-compressible) zips whose
declared sizes exceed a small test cap, and confirm a normal archive
under the cap is unaffected.

## What's still deliberately NOT fixed (judgment calls for the user)

> **Status: DEFERRED.** Explicitly held back pending the user's own
> hands-on test of the CLI (real `claude-code` provider, own machine, own
> APK/oracle -- see PR #8 for the branch this applies to). None of the
> three items below should be started until the user gives an explicit
> go-ahead after that test; this is a standing instruction, not a
> one-time note.

Three items came up during this review that are genuine judgment calls,
not clear-cut fixes, and are being surfaced for explicit sign-off rather
than applied silently:

- **The unshare fallback's ~41GB disk-fill gap.** The
  sandbox_score+docker_backend agent live-reproduced 4,538 files
  totaling ~40.8GB written in ~18 seconds through the unshare backend
  (each file individually under the existing `RLIMIT_FSIZE` cap, which
  only bounds any *one* file, not serial creation of many). The concrete
  fix -- the parent is still root at fork time, so it could additionally
  `unshare --mount` and bind a small size-capped tmpfs as the child's
  working directory before the privilege drop, mirroring Docker's own
  `--tmpfs ...,size=16m` -- is real but is also the riskiest, most
  invasive change in this whole review, since it touches the only
  sandbox backend that actually works in this cloud environment (Docker
  itself is unreachable here).
- **Deeper AI-subprocess sandboxing.** The quick wins (env allowlist,
  `--restricted --tools`, output cap -- findings #27-29) are applied.
  The bigger lift the investigate+providers agent also described --
  reusing this project's own Docker hardening (read-only root, tmpfs
  scratch, pids-limit/memory, non-root) with the network leg replaced by
  a proxy-allowlist instead of `--network none` -- is not.
- **Building out the non-`claude-code` providers for real.** `--provider
  codex`, `--provider claude-api`, and `--provider local:<model>` are all
  still documented stubs today -- each one's `run()` raises
  `NotImplementedError`, which the CLI reports cleanly as a "Pipeline
  stopped" result (exit code 3), not a crash, but none of the three
  produces an actual score. Only `--provider claude-code` (the real
  `claude` CLI, shelled out to with `--restricted --tools
  Read,Grep,Glob`) is wired up end to end today. The investigate+providers
  agent's own recommendation, if/when the user signals to proceed:
  `ClaudeApiProvider` first (most portfolio-relevant, and the only stub
  where the API-key-handling question actually bites), `CodexProvider`
  only if time allows (near-copy of the working `claude-code` provider),
  `LocalProvider` correctly left as a documented extension point given
  the contract's own note that most local models can't reliably drive
  file-search tools.

## Verification (this addendum)

Every fix above has a dedicated regression test reproducing the original
finding against the real, fixed code, plus the full pre-existing suite
was re-run after each change. Final combined suite after this addendum:
**112/112 passing** (up from 81/81 at the end of the live-CLI-audit
addendum), including real jadx (now wrapped in `unshare --net` plus
rlimits), real kotlinc compile-and-run, and real subprocess-level
verification of the jadx env-leak fix using a harder technique (a
truncated, genuinely-corrupt zip that forces a real non-zero exit code,
rather than the simpler garbage-content input used to first verify that
fix, which jadx tolerates with a soft warning and exit 0).

## Addendum 3: Windows compatibility (found during the user's own first test)

The user started testing the CLI on their own Windows machine (the actual
point of PR #8 -- real auth, real machine, per the earlier-agreed test
plan) and hit an immediate crash:

```
ModuleNotFoundError: Standard library module 'resource' was not found
```

### 20. `import resource` at module level in two files, unconditional

**Found by:** the user's own live run on Windows, not any review agent --
none of the 4-agent review or anything before it ran on, or considered,
Windows at all. `resource` is POSIX-only and does not exist on Windows in
any form. Both `src/decompile_filter/core.py` and
`src/sandbox_score/sandbox_score.py` did a bare `import resource` at the
top of the file -- since `cli.py` imports both of these (transitively,
through `decompile_and_filter`/`sandbox_score`), this crashed before a
single line of this tool's own code could run, for every Windows user,
unconditionally. Not a feature gap -- a total block.

Fixed: both files now do
```python
try:
    import resource
except ImportError:
    resource = None
```
so the rest of each module imports cleanly everywhere.

### 21. A real (non-`None`) `preexec_fn` also raises outright on Windows

Making the import succeed isn't sufficient by itself: both files pass a
POSIX-only *callable* as `subprocess`'s `preexec_fn=` argument
unconditionally, and passing any non-`None` value there raises
`ValueError: preexec_fn is not supported on Windows platforms` before the
callable's own body (all POSIX-only: `resource.setrlimit`,
`os.geteuid`/`setuid`/`setgid`) would ever run.

Fixed:
- `decompile_filter.core._jadx_isolation_preexec_fn()` now returns `None`
  outright when `resource is None`, instead of building a real closure.
- `sandbox_score.sandbox_score`'s one call site (the unshare-fallback run
  step) now passes
  `preexec_fn=(_drop_privileges_and_limit_resources if resource is not None else None)`
  instead of the bare function reference.

`None` is the one value `preexec_fn` accepts on every platform, so both
fixes are platform-safe without touching the POSIX-only function bodies
themselves.

### What this means for isolation strength on Windows -- an honest gap, not just a crash fix

Making the tool *run* on Windows is not the same as giving Windows the
same sandboxing Linux gets. On Windows today:
- jadx runs with no rlimit bounds at all (no CPU/memory/file-size caps on
  the jadx subprocess itself -- the aggregate-decompressed-size check and
  version/CVE gating, both pure Python, are unaffected and still apply).
- The Kotlin compile-and-run step gets **no OS-level isolation
  whatsoever**: no network-namespace isolation (`_find_unshare()` also
  returns `None` on Windows, since `unshare` doesn't exist there either),
  no rlimits, no privilege drop to an unprivileged sandbox user. It runs
  as a bare subprocess on the host, under the invoking user's own account.

This is a real, meaningful difference from Linux/Mac, not a cosmetic one
-- directly relevant to the user's own "secure env" goal for this round of
testing. It was surfaced to the user directly (not just logged here) along
with the practical alternative: running the CLI inside WSL2 (a real Linux
environment, built into Windows) gets the actual `unshare`/rlimit-based
isolation this tool was designed and tested against, rather than the
bare-subprocess fallback native Windows gets today. Building out a
Windows-native equivalent of that isolation (Job Objects for resource
limits, `runas`/a restricted token for privilege drop, WFP or a loopback-
only interface for network isolation) is a real, distinct piece of work,
not attempted here -- flagged, not fixed.

### Verification

New regression tests added for both fixes, run against the real code (not
just mocked): `test_jadx_isolation_preexec_fn_returns_none_without_resource_module`
monkeypatches `decompile_filter.core.resource` to `None` and confirms the
preexec-fn builder returns `None`; `test_unshare_backend_still_works_without_resource_module`
does the same to `sandbox_score.sandbox_score`'s `resource` global and
confirms a real kotlinc compile-and-run still completes successfully
end-to-end through the unshare-fallback code path with `preexec_fn=None`
-- proving the fallback actually works against a real subprocess call, not
just that it type-checks. Full suite: **114/114 passing** (up from
112/112), still on this sandbox's Linux environment -- neither of these
tests can fully simulate Windows itself (genuinely missing `unshare`/
rlimits there is a real environment difference, not something a monkeypatch
on Linux can stand in for), but they do prove the crash is gone and the
fallback path is sound.

### 22. jadx/kotlinc/claude subprocess env builders didn't pass through TEMP/TMP

**Found by:** the user's own continued Windows testing, immediately after
finding #20/#21 above. With the import/preexec_fn crashes fixed, jadx ran
but failed differently:

```
java.nio.file.AccessDeniedException: C:\WINDOWS\jadx-instance-17731040040425950201
Caused by: jadx.core.utils.exceptions.JadxRuntimeException: Failed to create temp root directory
ERROR: JAVA_HOME is set to an invalid directory: ...
```

(The `JAVA_HOME` message was a separate, pre-existing misconfiguration on
the user's own machine -- an old system-wide value pointing at Android
Studio's own `bin` folder instead of a real JDK -- fixed on their end by
pointing it at their actual OpenJDK install, not a code change here.)

The `C:\WINDOWS\...` one is a real bug in this codebase: `_jadx_env()`,
`_compile_env()`, and the hardcoded run-step env dict in
`sandbox_score.py`, plus `_claude_subprocess_env()`'s `_ALLOWED_ENV_VARS`
in `providers.py`, all build a minimal/allowlisted environment that never
included `TEMP`/`TMP`. On Linux/Mac this never surfaced because `/tmp` is
a fixed OS path the JVM (and most tools) fall back to regardless of any
env var -- the whole 4-agent review and everything before it was built
and verified only against that assumption. On Windows there is no such
fixed fallback: a JVM's temp-directory setup genuinely depends on
`TEMP`/`TMP`, and without them jadx's JVM fell back to `%SystemRoot%`
(`C:\WINDOWS`), which an ordinary user account can't write to.

Fixed in all four places:
- `decompile_filter.core._jadx_env()` and
  `sandbox_score.sandbox_score._compile_env()` now pass through
  `TEMP`/`TMP` where set, alongside the existing `JAVA_HOME`/
  `KOTLIN_HOME` handling.
- `sandbox_score.sandbox_score`'s unshare-fallback run-step env dict (the
  step that executes untrusted AI-generated code) also had a second,
  separate bug: a literal hardcoded `"PATH": "/usr/bin:/bin"`, meaningless
  on Windows. Changed to `os.environ.get("PATH", "/usr/bin:/bin")`,
  matching the other two builders. For `TEMP`/`TMP` specifically, this
  step deliberately redirects them to `sandbox_dir` (the same isolated
  directory `HOME` is already redirected to there) rather than passing
  through the real host temp directory -- consistent with that existing
  isolation choice, not just a copy of the other two fixes.
- `investigate.providers._ALLOWED_ENV_VARS` gained `TEMP`/`TMP` too, for
  the `claude` CLI subprocess (a Node-based CLI that plausibly has the
  same need, though not yet confirmed live the way the other three were --
  flagged here in case it surfaces once the user reaches that stage).

None of these are secrets -- directory-path hints only, unlike
`JAVA_TOOL_OPTIONS`/`_JAVA_OPTIONS`, which stay zeroed everywhere.

**Verification:** three new regression tests, one per fixed function
(`_jadx_env`, `_compile_env`, `_claude_subprocess_env`), each asserting
`TEMP`/`TMP` survive into the built env dict when set. Full suite:
**117/117 passing** (up from 114/114). This whole finding -- unlike
everything before it in this document -- was never caught by the 4-agent
review or any test run in this sandbox; it only surfaced because the user
tested on real Windows hardware, which is exactly why that test was worth
doing rather than treating the Linux-only verification above as
sufficient on its own.

### 23. A non-zero jadx exit was treated as total failure -- even when jadx mostly succeeded

**Found by:** the user's own real signed APK, immediately after fixes
#20-22. jadx decompiled the APK, logged progress through 1324 classes,
then: `ERROR - finished with errors, count: 72`, exit code 3. The
previous code treated ANY non-zero exit from `_run_jadx` as an
unconditional `DecompileError`, aborting the whole pipeline.

jadx's own troubleshooting docs are explicit that this is expected,
common behavior, not a sign of total failure: "Jadx can't decompile 100%
of code, so error can occur... In most cases, this means jadx can't
restore code structure" for specific classes, while still producing real,
usable output for the rest. 1252 of 1324 classes (94.5%) had decompiled
successfully here -- more than enough application source for the
investigate/sandbox_score stages to do their jobs. Hard-failing the whole
pipeline on any per-class error would make this tool unusable against
exactly the real-world, often-obfuscated apps it exists to analyze --
this is not a hypothetical, it blocked the very first real APK tested
against it.

**Fixed:** `_run_jadx` no longer raises on a non-zero exit code by
itself. It prints a warning to stderr instead (jadx's stdout/stderr
still included, through the same already-scrubbed `_jadx_env()`, so no
secret-leak regression), and lets `decompile_and_filter`'s own existing
downstream check -- did any `.java`/`.kt` application source files
actually get produced, after noise filtering -- decide pass/fail. That
check is a strictly better, version-independent signal than guessing at
jadx's undocumented exit-code table: a genuinely corrupt/unsupported
input still correctly raises `DecompileError` (via "no sources
directory" or "no .java/.kt application source files"), while a run that
produced real output despite some per-class errors now succeeds, with
the error count surfaced as a warning rather than swallowed.

**Verification:** `test_decompile_and_filter_raises_on_jadx_failure`
updated (a stub producing zero output still raises, now via the "no
sources directory" message rather than jadx's exit code). New test
`test_decompile_and_filter_succeeds_despite_nonzero_jadx_exit_when_usable`
reproduces the exact real-world shape (exit 3, "finished with errors,
count: 72", but real sources on disk) and confirms the run now succeeds
while still printing the warning. The existing env-leak integration test
(`test_real_jadx_does_not_leak_env_secrets_on_a_genuine_nonzero_exit`)
was updated to check both the raised message AND the stderr warning for
the leak, since jadx's output now flows through a different path for a
partial (not total) failure. Full suite: **118/118 passing** (up from
117/117). Like finding #22, this was never caught by the 4-agent review
or anything run in this sandbox -- it took a real signed APK, which is
exactly the point of the user doing this test themselves rather than
relying on synthetic fixtures alone.

### 24. `ClaudeCodeProvider` couldn't find the real `claude` CLI on Windows at all

**Found by:** the user's own Windows test, right after fix #23 got them
past decompiling. The pipeline failed with `'claude' CLI not found on
PATH`, even though `where.exe claude` found it fine (both an
extension-less `claude` shim and `claude.cmd`, the standard pair npm
installs globally on Windows).

Root cause: `ClaudeCodeProvider.run()` passed the bare name `"claude"`
straight to `subprocess.Popen([...])` without `shell=True`. On Windows,
`Popen` without `shell=True` goes through the Win32 `CreateProcess` API,
whose own implicit executable search does **not** consult the `PATHEXT`
environment variable -- so it never tries appending `.cmd`. An
interactive shell's own command resolution (and `where.exe`, and
Python's `shutil.which()`) all do consult `PATHEXT` -- none of them go
through `CreateProcess`'s search at all -- which is why the same name
"worked" everywhere the user checked it by hand but not from inside this
tool. This silently made the one real, working provider (`claude-code`)
completely unusable on Windows -- a total block, not a degraded mode,
for the single platform this provider has a real implementation on.

**Fixed:** `ClaudeCodeProvider.run()` now resolves `self.binary` through
`shutil.which()` before building the subprocess command, and uses that
fully-resolved path (e.g. `...\npm\claude.cmd`) instead of the bare name.
`shutil.which()` already performs the PATHEXT-aware search `CreateProcess`
doesn't -- sidestepping the limitation entirely rather than guessing at
which extension to append. If `shutil.which()` finds nothing, the same
`ProviderError` message is raised immediately. The original
`except FileNotFoundError` around the `Popen` call is kept too, as
defense-in-depth for the narrow race where the resolved binary is removed
between the `which()` check and the call itself. On Linux/Mac this is a
no-op change: `shutil.which("claude")` resolves to the same
extension-less shim `Popen` already found directly.

**Verification:** all 5 existing `ClaudeCodeProvider` tests updated to
mock `shutil.which` (keeping their `cmd[0]` assertions meaningful and
independent of whatever happens to be installed in whatever environment
runs this suite, rather than relying on this sandbox's own real `claude`
binary by accident). `test_claude_code_provider_missing_binary` updated
to exercise the new primary path (`which()` returns `None`, `Popen` is
never called). New test
`test_claude_code_provider_binary_vanishes_between_which_and_popen` covers
the retained defense-in-depth path. Full suite: **119/119 passing** (up
from 118/118). Like findings #20-23, this was never caught by the
4-agent review or anything run in this sandbox -- Linux's `Popen` never
had this problem in the first place, which is exactly why testing on
real Windows hardware mattered here.

### 25. `claude` CLI refused to make network requests on Windows: missing `SystemRoot`

**Found by:** the user's own Windows test, right after fix #24 got the
`claude` CLI actually launching. It now ran, but exited with code 1:
`error: The %SystemRoot% environment variable is not set. Bun needs this
set in order for network requests to work.` The real `claude` CLI is
built on Bun, which refuses to do any networking on Windows without
`SystemRoot` set -- and the `claude-code` provider's entire job is
network requests to the Anthropic API, so this failed on every attempt.

Same bug class as finding #22 (`TEMP`/`TMP`): `_claude_subprocess_env()`'s
allowlist is a real security fix (stripping real host credentials that
were leaking), but it's not a secret-vs-everything-else split in
practice -- it's missing several OS-required, non-secret variables that
Linux never needed because Linux processes don't depend on them the way
Windows ones do.

**Fixed:** added `SystemRoot`/`SYSTEMROOT` (both casings -- the allowlist
check is a case-sensitive match against the real `os.environ`, and this
variable has been observed under either casing depending on context) to
`_ALLOWED_ENV_VARS`.

**Verification:** new test `test_claude_subprocess_env_passes_through_system_root`
confirms both casings survive into the built env dict when set. Full
suite: **120/120 passing** (up from 119/119). Like findings #20-24, this
was invisible to the 4-agent review and this sandbox's own test suite --
Linux has no such requirement -- and surfaced only because the user kept
testing on real Windows hardware past each previous fix rather than
stopping at the first one that looked plausible.

**A pattern worth naming across findings #20-25:** every one of these six
findings is the same root cause wearing a different coat -- an
env-minimization fix that was correctly protecting against real credential
leaks on Linux turned out to also strip several non-secret, OS-required
variables that only matter on Windows (`resource`'s absence aside, which
is a different mechanism entirely). None of this was guessable from this
sandbox alone; each one needed a real Windows run to surface. If more
"needs this to function, not a credential" variables turn up during the
rest of this test (e.g. `windir`, `COMSPEC`, `USERPROFILE`/`APPDATA` for
Node's own home-directory resolution), the fix is the same shape every
time: add the specific variable to the relevant allowlist with a comment
naming the live error that justified it, never widen to "pass everything
through" as a shortcut.

## Finding #26: parser failure gave no insight into what the provider actually returned

After finding #25, the `claude-code` provider ran end-to-end for the
first time in this whole test -- 25.4s of real work, no subprocess error,
no env-var crash. This was also the **first time anyone had run the real
prompt against a real `claude-code` call exploring a real decompiled
app** -- every earlier pass through `investigate()`, in this sandbox and
in the 4-agent review, used `MockProvider` with a hand-written, perfectly
-formatted canned response. Whether a real agent reliably follows the
`PROMPT_TEMPLATE`'s exact section-header format when given messy,
real-world decompiled source had never actually been exercised until
this run.

The pipeline then stopped at parsing with: `Could not find any expected
section headers (SECRETS, RECONSTRUCTED_FUNCTION, CLASSES_TRACED,
CONFIDENCE_NOTES) in provider response; response may be malformed or the
provider may have failed.` That message is honest about *what* happened
but gives zero insight into *why* -- the raw text the provider actually
returned was discarded the moment `parse_investigation_response` raised,
never reaching the report, a log, or anywhere else inspectable. A parse
failure on the very first real response was, as shipped, a dead end to
debug.

**Not yet known:** whether the real cause is the model not following the
section-header format closely enough, the `--restricted`/tool-limited
mode changing how `claude -p` shapes its final answer, or something else
entirely. This finding does not claim to have found or fixed that root
cause -- only the fact that it was undiagnosable is fixed.

**Fixed:** `parse_investigation_response` now includes up to 4000 chars
of the raw response (matching the truncation convention already used for
jadx's stdout/stderr in `decompile_filter/core.py`'s
`_MAX_ERROR_OUTPUT_CHARS`) in the `InvestigationError` it raises when no
section headers are found at all. This is not a new leak: the text is
the AI's own exploration of the user's already-own decompiled source, not
a host secret, and surfacing it is exactly the kind of transparency this
tool's "honest exposure report" principle calls for elsewhere.

**Verification:** new test
`test_malformed_response_error_includes_a_snippet_of_what_was_received`
confirms the raw text appears in the raised message. Full suite:
**121/121 passing** (up from 120/120). Next step is for the user to
re-run and paste back whatever this snippet now shows, so the real root
cause (prompt, mode, or something else) can be diagnosed from actual
data instead of guessed.

## Finding #27: the real root cause behind #26 -- argv to a `.cmd` shim gets re-parsed by cmd.exe on Windows

The user re-ran after #26 and the snippet it surfaced made the real cause
obvious: Claude Code's response opened with *"Your message describes the
folder but doesn't include a task. What would you like me to find or
do?"*, followed by a generic folder skim and -- tellingly -- a question
about whether this was an authorised security test. That's not a model
refusal or a prompt-wording problem: `EXPLORATION_TASK`/`OUTPUT_CONTRACT`
in `prompt.py` are an explicit, clearly-stated task ("Your goals: 1. Find
any hardcoded secrets... 2. Find the class(es)..."). Something was
destroying the prompt's content before Claude Code ever saw it.

**Root cause:** `ClaudeCodeProvider.run()` passed `prompt` as a trailing
CLI argument (`[..., "--", prompt]`). On the user's Windows machine,
`shutil.which("claude")` (added in finding #24) resolves to `claude.cmd`
-- an npm shim batch file, not a native `.exe`. Per CPython's own bug
tracker, `subprocess.Popen` invoking a `.bat`/`.cmd` file "always acts as
if shell=True" regardless of how args are passed: Windows silently routes
the call through `cmd.exe`, which re-parses the entire command line using
its own escaping rules -- a different dialect from the VC++/CreateProcess
rules Python's `list2cmdline` correctly implements for native
executables (`subprocess.list2cmdline assumes VC++ rules... cmd's
parsing rules are very different`, per a Python core developer on the
docs tracker). Our prompt is long, multi-line, and full of exactly the
characters cmd.exe treats specially: `|` as a field separator in the
bullet formats, `<>` angle brackets, embedded newlines. Passed as a
trailing argv string to a batch file, cmd.exe's reparse mangled it down
to a fragment -- consistent with Claude Code receiving something that
read like a bare folder description with no instruction attached.

This bug could not have surfaced before finding #24: before that fix,
`claude` wasn't found on Windows at all, so the pipeline never got far
enough to reach this failure mode. Fixing #24 got the CLI invocation
working; this finding is what showed up immediately behind it, on the
very first real end-to-end run.

**Fixed:** stopped passing `prompt` as a CLI argument entirely. It now
travels over stdin: `cmd` drops `"--", prompt`; `stdin=subprocess.DEVNULL`
became `stdin=subprocess.PIPE`; `bounded_communicate(proc, None, ...)`
became `bounded_communicate(proc, prompt, ...)` (the stdin-writing
background-thread plumbing already existed in `_io_limits.py`, it just
had never been given a payload here). stdin is a raw byte/text stream,
never subject to shell/cmd.exe command-line splitting, regardless of
whether the resolved binary is a native executable or a batch shim. This
is also the officially documented way to feed `claude -p` a prompt
(`code.claude.com/docs/en/headless`: `echo "..." | claude -p`, no
trailing prompt argument, stdin is read and used directly).

**Verification:** `test_claude_code_provider_success` updated to assert
the new argv shape (no trailing prompt), `stdin=subprocess.PIPE`, and
that `bounded_communicate` receives the prompt as its `stdin_payload`
argument rather than `None`. Full suite: **121/121 passing**. Documented
in `README.md`'s new "How providers are handled" section as the lesson
for whoever builds out `CodexProvider` next -- if that provider also
shells out to a CLI that resolves to a Windows batch/shell shim, prefer
stdin delivery from the start rather than rediscovering this the same
way.
