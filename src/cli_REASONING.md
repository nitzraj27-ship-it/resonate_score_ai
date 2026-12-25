# Task E — orchestrator CLI: reasoning

This is the hand-written glue piece (per the roadmap: "built last, by
hand"), not an agent task — it has no real design decisions of its own,
it just chains the three contract modules in the order contracts.md
specifies. The real design work already happened in Tasks A/B/C.

## What this PR actually contains

1. `src/cli.py` — the orchestrator: `decompile_and_filter` → `investigate`
   → `sandbox_score` → `generate_report`, plus an `argparse` CLI wrapper
   (`--apk`, `--oracle`, `--out`, `--provider`, `--input-range`). Each
   stage's expected failure (bad APK, unparseable AI response) is caught
   and turned into a partial report showing exactly where the pipeline
   stopped, rather than a stack trace -- `sandbox_score` already never
   raises on bad Kotlin by contract, so it needs no catching here.

2. **Two real bugs found and fixed while building this**, in already-merged
   code from PR #2 (Task C):

   - `ClaudeCodeProvider` invoked `claude` with a `--cwd <dir>` flag that
     does not exist on the real CLI (`claude --help` confirms there is no
     such flag; the correct mechanism is the ordinary subprocess working
     directory). This was never caught by Task C's own tests because its
     mocked `subprocess.run` didn't fail on an unexpected argument -- it
     only checked its own fake's expectations, which encoded the same
     bug. Verified the real failure mode by actually running the real,
     installed `claude` CLI against the old code (`unknown option
     '--cwd'`) and against the fix (fails only on auth, since this build
     sandbox has no signed-in Claude Code session -- expected and out of
     scope here).
   - A related real error message was going to stdout, not stderr, so a
     failure's `error` field in `ProviderError`/the report body came back
     empty. Fixed to fall back to stdout when stderr is empty, and added
     a test for that fallback specifically (`test_claude_code_provider_
     nonzero_exit_falls_back_to_stdout`).
   - Also added `stdin=subprocess.DEVNULL`: the real CLI printed a
     "waiting for stdin" warning and paused for several seconds on every
     call otherwise, which is pure overhead for this always-non-
     interactive use.

   Existing tests in `test_providers.py` were updated to match the real,
   corrected invocation (cwd kwarg instead of a `--cwd` arg), not just
   patched to pass -- the old assertions were themselves wrong.

## End-to-end verification done

- Real jadx decompiles a minimal real `.apk` (a `.class` file zipped and
  renamed, since no Android SDK is available here to build a true signed
  app) -- genuine subprocess invocation, not mocked.
- Real `kotlinc` compiles and runs the reconstructed function in Task B's
  sandbox -- genuine compile + execution, not mocked.
- `investigate()` was run twice: once against the real, installed
  `claude` CLI (confirms the --cwd bug is gone -- it now fails only on
  auth, with a clear error surfaced in the report), and once with
  `MockProvider` returning a canned correct answer, to prove the full
  happy path: decompile → investigate → sandbox_score → report, with a
  genuine 50/50 (100%) match on a real compiled Kotlin reconstruction.

## What's still not exercised

- A real signed, obfuscated Android APK (no Android SDK here).
- A live authenticated `claude-code` run producing a real investigation
  (needs your own machine/session, not this build sandbox).
- `codex`, `claude-api`, `local:<model>` providers remain interface-only
  stubs, as scoped.

## Self-review

- Stays within `src/cli.py` and this file, plus the two targeted bug
  fixes in `src/investigate/providers.py` and its tests -- nothing under
  `docs/`, nothing in Task A's or Task B's folders.
- Full combined suite (`src tests`): 44/44 passing.
- No network calls in any test; the two `claude` CLI invocations against
  the real binary were manual verification runs, not part of the
  automated test suite.
