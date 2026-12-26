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

## Verification

Every fix above has a dedicated regression test reproducing the original
finding against the real, fixed code (not a weakened/mocked version of
the scenario), plus the full pre-existing suite was re-run after each
change. Final combined suite: **76/76 passing**
(decompile_filter + cli + sandbox_score + docker_backend + io_limits +
investigate), including real jadx, real kotlinc compile-and-run, and real
environment-detection tests, not just mocks.
