# Task C — `investigate` package: design reasoning

This covers Part 1 (`AttackerProvider`), Part 2 (`investigate`), and Part 3
(`generate_report`) of Contract C (see `docs/02_contracts.md`).

## Layout

```
src/investigate/
  __init__.py          re-exports the public API
  providers.py          AttackerProvider protocol + ClaudeCodeProvider,
                         CodexProvider/ClaudeApiProvider/LocalProvider stubs,
                         MockProvider (test double), make_provider() factory
  models.py              TracedClass, Secret, InvestigationResult,
                         InvestigationError, and a local ScoreResult stub
  prompt.py              PROMPT_TEMPLATE used for the underlying AI call
  parser.py              raw text -> InvestigationResult
  investigate.py         investigate(source_dir, prompt, provider)
  report.py               generate_report(investigation, score, meta)
  tests/
    fixtures/             sample raw AI responses (happy path, partial,
                           nothing-found, malformed)
    test_providers.py
    test_parser.py
    test_investigate.py
    test_report.py
```

Single package as allowed by the task ("submodules of this one package").
`report.py` lives inside `src/investigate/` rather than a separate
`src/report/` purely to keep this one self-contained deliverable; nothing
stops it from being moved later without changing its public signature.

## Prompt design for the underlying AI call

The hard constraint is spike 3b's proven behaviour: point Claude Code at a
folder with **no files named for it** and let it explore (grep/read/search)
on its own, including tracing cross-class references and explicitly stating
*how* it found something. The prompt must not regress that by pre-naming
classes or files.

So `PROMPT_TEMPLATE` (in `prompt.py`) does two things at once:

1. Preserves the free exploration task from the spikes, unchanged in
   substance: "look for secrets (API keys, tokens...), find the class that
   computes pricing/scoring logic, trace how you found it through real code
   references, reconstruct it as a single Kotlin function."
2. Appends a strict **output contract**: fixed section headers the model
   must emit at the end of its answer, after however much free exploration
   narrative it wants to produce. This is the part the parser depends on.
   We ask for headers because:
   - They're robust to free-form reasoning before/after them (the model can
     "think out loud" and still comply).
   - They degrade gracefully — if a section is inapplicable, the model is
     told to write `None found` rather than omit it or invent content,
     which turns "model forgot a section" into a parseable empty case
     instead of a missing key.
   - They're easy for a human to sanity check too (this doubles as the
     report's "raw_response" appendix).

The exact headers (case-insensitive, `## ` or `# ` or plain `HEADER:` all
accepted by the parser — see below):

```
## SECRETS
- value: <the secret string> | location: <file:line> | encoding: <plaintext|xor|base64|unknown>
  (repeat per secret, or a single line "None found")

## RECONSTRUCTED_FUNCTION
```kotlin
<one function>
```
(or "None found" if no function could be recovered)

## CLASSES_TRACED
- name: <class name> | role: <short description> | how_found: <e.g. "referenced from Ha as Mf.d", "text search">
  (repeat per class, or "None found")

## CONFIDENCE_NOTES
<free text, optional>
```

This mirrors the real evidence from `docs/03_spike_log.md` (spike 3b
explicitly reported classes, their roles, and *how_found* in prose) — the
template just regularizes that same information into a fixed shape instead
of asking for a new kind of answer.

## Parsing strategy (`parser.py`)

Raw AI text is never trusted to be perfectly formatted, so the parser is
built in layers, each with a graceful fallback:

1. **Section splitting.** A regex finds section headers case-insensitively
   in any of a few common stylings (`## SECRETS`, `# Secrets`, `SECRETS:`),
   and slices the raw text into named sections based on where each header
   occurs. Unmatched text outside any known section is ignored for
   structured parsing but still preserved verbatim in `raw_response`.
2. **Per-section parsers**, each tolerant of missing/extra whitespace and
   partial lines:
   - `_parse_secrets`: looks for bullet lines with `value:` / `location:` /
     `encoding:` key-value pairs in any order; a line missing a key still
     yields a `Secret` with `"unknown"`/empty defaults rather than being
     dropped, since a partial secret report is still useful signal.
     Encoding is normalized to one of the four allowed literals, defaulting
     to `"unknown"` for anything unrecognized.
   - `_parse_function`: pulls the first fenced code block (` ```kotlin ` or
     plain ` ``` `) inside the section; if none exists, falls back to the
     section's raw text stripped of the header; if the section is missing
     or says "None found", returns `""`.
   - `_parse_classes`: same bullet-list tolerance as secrets, for
     `name:`/`role:`/`how_found:`.
   - Confidence notes are stored verbatim (not structured) and folded into
     the report's "confidence notes" section later — they're prose by
     design, not meant to be machine-parsed further.
3. **Graceful "nothing found" handling.** A section that is absent, empty,
   or textually equivalent to "none found" / "n/a" / "nothing found"
   produces an empty list / empty string, not an error and not a crash.
4. **`InvestigationError` is raised only when the response is unusable as a
   whole** — i.e. when *none* of the expected section headers can be found
   anywhere in the text (so there's nothing to parse, signalling the
   underlying agent ignored the output contract entirely, or the call
   failed/returned an error message). A response that has the headers but
   with some fields sparse or sections empty is *not* an error: that is the
   normal "nothing found" case and must parse cleanly per the task spec.

This means the parser's failure mode is "I can't find the structure you
promised to emit", not "I choked on an unexpected character/field" — those
latter cases are all absorbed by the tolerant per-section parsers.

## Testing without live AI calls

- `MockProvider` (in `providers.py`) implements `AttackerProvider.run` by
  returning a canned string (or raising, or returning any fixture content),
  configured at construction time. It never touches the network, a
  subprocess, or any credential.
- `ClaudeCodeProvider` (the real provider) is exercised in tests only
  through monkeypatching `subprocess.run` — no real `claude` binary is
  invoked, so the test suite runs unmodified in a sandbox where that CLI is
  not installed.
- `parser.py` / `investigate.py` are tested purely against static fixture
  strings under `tests/fixtures/` (happy path, partial/missing-fields,
  nothing-found, and a genuinely malformed/no-headers response that must
  raise `InvestigationError`). No AI, network, or subprocess involvement at
  all in those tests.
- `report.py` is tested with hand-built `InvestigationResult` and the local
  `ScoreResult` stub — pure string formatting, no I/O.
- Zero API keys, zero network sockets opened, by construction: nothing in
  `src/investigate/` ever imports `requests`/`httpx`/the Anthropic SDK, so
  there is nothing in this package that *could* make a live call besides
  the `claude` subprocess path, which tests never execute.

## `ScoreResult` stub (integration note for Task B)

Task B is building the real `sandbox_score` / `ScoreResult` in parallel and
isn't landed yet. `models.py` defines a local, minimal `ScoreResult`
dataclass with the exact field names from `docs/02_contracts.md`:
`total: int`, `matches: int`, `mismatches: list[tuple]`, `compiled: bool`,
`error: str | None`. `generate_report` only ever reads these attributes by
name and does not import Task B's module, so once Task B's real
`ScoreResult` lands (presumably importable as a dataclass with the same
fields), the two should be duck-type compatible with **no change needed**
to `report.py` — just stop importing the local stub and import the real
one instead, or keep using this stub if Task B's lives in a separate
module and both satisfy the same shape. This is the one integration seam in
this deliverable; flagging it here so it isn't a surprise during
orchestrator (Task E) wiring.

## Self-review checklist (filled in after implementation)

- [x] **Every function signature matches exactly, including field names.**
      `AttackerProvider.run(self, source_dir: str, prompt: str) -> str`,
      `TracedClass(name, role, how_found)`, `Secret(value, location,
      encoding)`, `InvestigationResult(secrets, reconstructed_function,
      classes_traced, raw_response)`,
      `investigate(source_dir, prompt, provider) -> InvestigationResult`,
      `generate_report(investigation, score, meta) -> str` all match
      `docs/02_contracts.md` verbatim, including field order/names. The
      local `ScoreResult` stub also matches the contract's field names
      exactly (`total, matches, mismatches, compiled, error`).
- [x] **Parsing fails gracefully (`InvestigationError`) rather than
      crashing oddly on a malformed/partial AI response.** Verified by
      `tests/test_parser.py::test_malformed_response_raises_investigation_error`
      (no headers at all -> raises) and
      `test_partial_response_fills_in_what_it_can` /
      `test_nothing_found_parses_gracefully` (headers present but sparse
      or empty -> parses cleanly, no exception, sensible defaults). Empty
      string input is also handled (`test_empty_response_raises...`).
- [x] **Zero real network/API calls anywhere in the test suite.** All 23
      tests run via `MockProvider` or by monkeypatching
      `subprocess.run` for `ClaudeCodeProvider` -- no real `claude` binary,
      no sockets, no credentials. Confirmed by running the suite
      (`python3 -I -m pytest src/investigate/tests -v`): 23 passed, 0
      skipped/failed, no network activity.
- [x] **Stays strictly inside `src/investigate/`.** All new files are
      under `/home/claude/wt_task_c/src/investigate/` (code, tests,
      fixtures, this file). Nothing under `docs/`, nothing added to or
      modified under any other task's folder. `git status` confirms the
      only changes are new files under `src/investigate/`.

### Test run results (actual)

```
23 passed in 0.07s
```

No rewrite pass was needed -- self-review did not surface a real problem,
so no `ISSUE.md` was written.
