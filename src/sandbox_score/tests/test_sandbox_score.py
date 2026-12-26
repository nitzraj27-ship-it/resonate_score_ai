"""
Tests for sandbox_score.

These tests actually invoke kotlinc and run compiled programs, so they are
slower than typical unit tests (compilation alone takes several seconds per
case due to JVM startup). They are the real proof this tool works: a
matching Kotlin function scores perfectly, a wrong one scores low/zero, and
hostile/broken code never crashes the harness itself.

Run with: python3 -m pytest src/sandbox_score/tests/ -v
(or plain `python3 -m unittest` — no pytest-specific features are used
beyond test discovery, so unittest works too).
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sandbox_score import sandbox_score  # noqa: E402

# NOT `import sandbox_score.sandbox_score as sandbox_score_module`: the
# package and its submodule share the name `sandbox_score`, and
# sandbox_score/__init__.py does `from .sandbox_score import sandbox_score`
# -- which rebinds the *package's* `sandbox_score` attribute to the
# function above, shadowing the submodule at that same attribute path.
# `import a.b as c` resolves via attribute access on the already-imported
# package `a`, so it would silently bind to that shadowed function instead
# of the real submodule. sys.modules is keyed by the full dotted path and
# isn't affected by that shadowing, so it reliably gives the real submodule
# object instead.
sandbox_score_module = sys.modules["sandbox_score.sandbox_score"]

ORACLE_PATH = str(Path(__file__).resolve().parent / "oracle_example.py")
INPUT_RANGE = range(-5, 6)


def _have_kotlinc() -> bool:
    from sandbox_score.sandbox_score import _find_kotlinc

    return _find_kotlinc() is not None


@unittest.skipUnless(_have_kotlinc(), "kotlinc not available in this environment")
class SandboxScoreTests(unittest.TestCase):
    def test_matching_function_scores_perfectly(self):
        good_kt = """
        fun solve(input: Int): Int {
            if (input < 0) return -input * 2
            return input * input + 3
        }
        """
        result = sandbox_score(good_kt, ORACLE_PATH, INPUT_RANGE)
        self.assertTrue(result.compiled)
        self.assertIsNone(result.error)
        self.assertEqual(result.total, len(list(INPUT_RANGE)))
        self.assertEqual(result.matches, result.total)
        self.assertEqual(result.mismatches, [])

    def test_wrong_function_scores_low_but_compiles(self):
        wrong_kt = """
        fun solve(input: Int): Int {
            return input + 1
        }
        """
        result = sandbox_score(wrong_kt, ORACLE_PATH, INPUT_RANGE)
        self.assertTrue(result.compiled)
        self.assertLess(result.matches, result.total)
        self.assertTrue(len(result.mismatches) > 0)
        # every mismatch tuple has the right shape
        for item in result.mismatches:
            self.assertEqual(len(item), 3)

    def test_non_compiling_code_is_reported_not_raised(self):
        broken_kt = """
        fun solve(input: Int): Int {
            return input +
        }
        """
        result = sandbox_score(broken_kt, ORACLE_PATH, INPUT_RANGE)
        self.assertFalse(result.compiled)
        self.assertEqual(result.matches, 0)
        self.assertIsNotNone(result.error)
        self.assertEqual(result.mismatches, [])

    def test_empty_garbage_does_not_crash(self):
        result = sandbox_score("not even kotlin {{{", ORACLE_PATH, INPUT_RANGE)
        self.assertFalse(result.compiled)
        self.assertIsNotNone(result.error)

    def test_infinite_loop_times_out_instead_of_hanging(self):
        infinite_kt = """
        fun solve(input: Int): Int {
            while (true) { }
            return input
        }
        """
        start = time.time()
        result = sandbox_score(infinite_kt, ORACLE_PATH, [1])
        elapsed = time.time() - start
        # Must return in bounded time (compile + run timeout + slack),
        # never hang indefinitely. The 20s bound (not just "under 60") is
        # itself a regression test: a live review found bounded_communicate
        # used to only kill the process on the *output-cap* path, not on a
        # plain wall-clock timeout -- on timeout it just set a flag and let
        # two reader threads each wait out their own 5s join grace period
        # before the caller's kill ever ran, measured to roughly double a
        # 10s RUN_TIMEOUT_SECS end to end (~20s+). Fixed by killing inside
        # bounded_communicate itself the instant the timeout fires, same as
        # the output-cap path already did.
        self.assertLess(elapsed, 20)
        self.assertTrue(result.compiled)  # it did compile fine
        self.assertEqual(result.matches, 0)
        self.assertIsNotNone(result.error)

    def test_runaway_print_loop_is_capped_not_left_to_grow_host_memory(self):
        # Regression test for a real finding from an independent security
        # review: a tight print loop in AI-generated code was shown to
        # grow the HOST orchestrator process's own memory by several GB
        # before the run timeout, because plain communicate() buffers
        # stdout with no cap. This must now be caught by the output-size
        # cap, well before the 10s run timeout, and reported as a clean,
        # specific error rather than a hang or a host-side crash.
        flood_kt = """
        fun solve(input: Int): Int {
            val chunk = "A".repeat(1_000_000)
            while (true) { println(chunk) }
        }
        """
        start = time.time()
        result = sandbox_score(flood_kt, ORACLE_PATH, [1])
        elapsed = time.time() - start
        self.assertTrue(result.compiled)
        self.assertEqual(result.matches, 0)
        self.assertIsNotNone(result.error)
        self.assertIn("bytes of combined stdout/stderr", result.error)
        self.assertLess(
            elapsed, 20, "the output cap should trigger well before the run timeout"
        )

    def test_stray_print_does_not_desync_an_otherwise_correct_function(self):
        # Regression test for a real finding from an independent security
        # review: with plain positional line-matching, ANY incidental
        # extra output line (a stray debug println left in by the AI,
        # very plausible for LLM-generated code) shifts every subsequent
        # comparison by one, so an otherwise-correct reconstruction
        # scores as almost entirely wrong. The indexed result-tag
        # protocol must make this a non-issue: the stray line is simply
        # not a tagged result line and is ignored.
        correct_with_stray_print_kt = """
        fun solve(input: Int): Int {
            if (input == 0) println("debug: handling zero")
            if (input < 0) return -input * 2
            return input * input + 3
        }
        """
        result = sandbox_score(correct_with_stray_print_kt, ORACLE_PATH, INPUT_RANGE)
        self.assertTrue(result.compiled)
        self.assertEqual(
            result.matches,
            result.total,
            "a stray non-tagged println must not desync scoring of a "
            "correct reconstruction",
        )
        self.assertEqual(result.mismatches, [])

    def test_network_access_attempt_does_not_succeed(self):
        # A snippet that tries to open a socket. Under network-namespace
        # isolation this should fail fast (no route to host) rather than
        # actually reaching the network.
        net_kt = """
        import java.net.Socket
        fun solve(input: Int): Int {
            return try {
                val s = Socket("8.8.8.8", 53)
                s.close()
                1
            } catch (e: Exception) {
                -1
            }
        }
        """
        result = sandbox_score(net_kt, ORACLE_PATH, [1])
        self.assertTrue(result.compiled)
        # The program caught the connection failure and returned -1 (its own
        # "not connected" sentinel), which will not match the oracle's
        # value for input 1, proving the connection attempt did not
        # succeed under the sandbox.
        self.assertEqual(result.matches, 0)
        got = result.mismatches[0][2]
        self.assertEqual(got, -1)

    def test_malicious_file_read_attempt_is_contained(self):
        # Try to read something outside the sandbox dir. We don't assert
        # this *cannot* read anything (documented gap: no filesystem jail),
        # only that doing so doesn't crash the harness and is scored like
        # any other wrong answer if it doesn't match the oracle.
        file_kt = """
        import java.io.File
        fun solve(input: Int): Int {
            return try {
                val content = File("/etc/shadow").readText()
                content.length
            } catch (e: Exception) {
                -999
            }
        }
        """
        result = sandbox_score(file_kt, ORACLE_PATH, [1])
        self.assertTrue(result.compiled)
        self.assertIsInstance(result.matches, int)  # just must not crash


class SandboxScoreNoCompilerFallbackTest(unittest.TestCase):
    def test_missing_kotlinc_reports_cleanly(self):
        import sys as _sys
        from unittest.mock import patch

        import sandbox_score.sandbox_score  # noqa: F401  (ensure submodule imported)

        module = _sys.modules["sandbox_score.sandbox_score"]

        with patch.object(module, "_find_kotlinc", return_value=None):
            result = module.sandbox_score(
                "fun solve(input: Int): Int = input", ORACLE_PATH, [1]
            )
        self.assertFalse(result.compiled)
        self.assertIn("kotlinc not found", result.error)

    def test_unusable_kotlinc_path_does_not_leak_the_host_path(self):
        # Regression test for a real finding: only subprocess.TimeoutExpired
        # was caught around the kotlinc subprocess.run call -- a kotlinc_path
        # pointing at a non-executable file raises PermissionError instead,
        # whose own str() embeds the full host path. The already-fixed
        # last-resort handler only strips the *traceback*, not an
        # exception's own message text, so this leaked straight through.
        import sys as _sys
        import tempfile
        from unittest.mock import patch

        import sandbox_score.sandbox_score  # noqa: F401  (ensure submodule imported)

        module = _sys.modules["sandbox_score.sandbox_score"]

        with tempfile.NamedTemporaryFile(
            prefix="not_executable_kotlinc_", suffix=".secret_host_marker", delete=False
        ) as f:
            fake_kotlinc_path = f.name
        os.chmod(fake_kotlinc_path, 0o644)  # explicitly NOT executable
        try:
            with patch.object(module, "_find_kotlinc", return_value=fake_kotlinc_path):
                result = module.sandbox_score(
                    "fun solve(input: Int): Int = input", ORACLE_PATH, [1]
                )
        finally:
            os.unlink(fake_kotlinc_path)

        self.assertFalse(result.compiled)
        self.assertIsNotNone(result.error)
        self.assertNotIn(fake_kotlinc_path, result.error)
        self.assertNotIn(os.path.dirname(fake_kotlinc_path), result.error)
        self.assertIn("PermissionError", result.error)


@unittest.skipUnless(_have_kotlinc(), "kotlinc not available in this environment")
class BackendSelectionTests(unittest.TestCase):
    """Real environment, real kotlinc/run -- no mocking. This repo's own
    build sandbox has the `docker` binary but no reachable daemon (see
    docs/05_docker_backend_REASONING.md), which is exactly the scenario
    "auto" mode exists to handle gracefully."""

    GOOD_KT = """
    fun solve(input: Int): Int {
        if (input < 0) return -input * 2
        return input * input + 3
    }
    """

    def setUp(self):
        self._orig_backend = os.environ.get("SANDBOX_SCORE_BACKEND")

    def tearDown(self):
        if self._orig_backend is None:
            os.environ.pop("SANDBOX_SCORE_BACKEND", None)
        else:
            os.environ["SANDBOX_SCORE_BACKEND"] = self._orig_backend

    def test_auto_falls_back_to_unshare_when_docker_unusable(self):
        os.environ.pop("SANDBOX_SCORE_BACKEND", None)  # "auto"
        result = sandbox_score(self.GOOD_KT, ORACLE_PATH, INPUT_RANGE)
        self.assertTrue(result.compiled)
        self.assertEqual(result.matches, result.total)
        self.assertEqual(
            result.isolation,
            "unshare",
            "expected auto mode to fall back to the unshare backend in "
            "this environment (no reachable Docker daemon); if this now "
            "fails because a daemon IS reachable, that's a real change "
            "in the environment, not a bug",
        )

    def test_forcing_unshare_backend_works_and_reports_itself(self):
        os.environ["SANDBOX_SCORE_BACKEND"] = "unshare"
        result = sandbox_score(self.GOOD_KT, ORACLE_PATH, INPUT_RANGE)
        self.assertTrue(result.compiled)
        self.assertEqual(result.isolation, "unshare")

    def test_unshare_backend_still_works_without_resource_module(self):
        # Windows has no `resource` module at all -- a live test on a real
        # Windows machine hit `ModuleNotFoundError: Standard library module
        # 'resource' was not found` at `import sandbox_score` time, before
        # any of this module's code could run, because it used to do a bare
        # `import resource` unconditionally. Fixed with a try/except
        # leaving `resource = None` on that platform, plus a platform guard
        # at the one call site that wires up
        # _drop_privileges_and_limit_resources as a real preexec_fn
        # (passing a *real* callable there raises outright on Windows,
        # before that function's own POSIX-only body would ever run).
        #
        # This can't fully simulate Windows (unshare/rlimits genuinely
        # don't exist there, so Windows gets none of this isolation -- a
        # real, documented gap, not just this test's concern), but it does
        # prove the fallback path itself -- preexec_fn=None reaching a real
        # subprocess.Popen call -- actually works end to end against real
        # kotlinc/kotlin, not just that it type-checks.
        os.environ["SANDBOX_SCORE_BACKEND"] = "unshare"
        original_resource = sandbox_score_module.resource
        sandbox_score_module.resource = None
        try:
            result = sandbox_score(self.GOOD_KT, ORACLE_PATH, INPUT_RANGE)
        finally:
            sandbox_score_module.resource = original_resource
        self.assertTrue(result.compiled)
        self.assertEqual(result.matches, result.total)
        self.assertEqual(result.isolation, "unshare")

    def test_forcing_docker_backend_fails_cleanly_when_unusable(self):
        os.environ["SANDBOX_SCORE_BACKEND"] = "docker"
        result = sandbox_score(self.GOOD_KT, ORACLE_PATH, INPUT_RANGE)
        # Must not crash or silently fall back -- "docker" is a strict
        # request, so an honest, specific error is the correct outcome
        # here, not a quiet retry on another backend.
        self.assertIsNotNone(result.error)
        self.assertIn("docker", result.error.lower())


class InputRangeCapOrderingTests(unittest.TestCase):
    """Regression tests for a real bug a live review found in the same-day
    MAX_INPUT_RANGE_SIZE fix: the cap used to be checked *after*
    `list(input_range)` already fully materialized it, so for a direct
    caller it didn't prevent the cost it exists to avoid, and an iterable
    raising partway through propagated completely unhandled (violating
    sandbox_score's own documented "never raises" contract). Neither of
    these needs kotlinc at all -- both are refused before compiling.
    """

    def test_misbehaving_iterable_does_not_get_fully_consumed(self):
        import sys as _sys

        import sandbox_score.sandbox_score  # noqa: F401  (ensure submodule imported)

        # NOTE: `import sandbox_score.sandbox_score as module` does NOT
        # work here -- __init__.py's `from .sandbox_score import
        # sandbox_score` rebinds the *package* attribute `sandbox_score.
        # sandbox_score` to the re-exported function, shadowing the
        # submodule of the same name (a real, if cosmetic, footgun an
        # independent review flagged). Going through sys.modules by the
        # submodule's fully-qualified name sidesteps that shadowing,
        # matching the pattern already used above in this same file.
        module = _sys.modules["sandbox_score.sandbox_score"]

        consumed = {"count": 0}

        def exploding_range():
            # Cheap per item, but raises well past the cap if ever fully
            # drained -- proves the fix doesn't consume more than
            # MAX_INPUT_RANGE_SIZE + 1 items before refusing.
            for i in range(module.MAX_INPUT_RANGE_SIZE + 500_000):
                consumed["count"] += 1
                yield i
            raise AssertionError("should never be reached")

        result = module.sandbox_score("fun solve(input: Int): Int = input", ORACLE_PATH, exploding_range())

        self.assertFalse(result.compiled)
        self.assertIn("exceeds the limit", result.error)
        self.assertLessEqual(consumed["count"], module.MAX_INPUT_RANGE_SIZE + 1)

    def test_iterable_that_raises_partway_is_reported_not_propagated(self):
        import sys as _sys

        import sandbox_score.sandbox_score  # noqa: F401  (ensure submodule imported)

        module = _sys.modules["sandbox_score.sandbox_score"]  # see note above

        def raising_range():
            yield 1
            yield 2
            raise RuntimeError("synthetic failure while iterating")

        # Must return a ScoreResult, never raise -- matches this module's
        # own documented "never raises" contract.
        result = module.sandbox_score(
            "fun solve(input: Int): Int = input", ORACLE_PATH, raising_range()
        )
        self.assertFalse(result.compiled)
        self.assertIn("synthetic failure", result.error)


class OutputCapHintTests(unittest.TestCase):
    """Regression tests for a real finding: the output-cap error message
    used to unconditionally say 'likely a runaway print loop', which a
    live review proved FALSE for a large, legitimate input_range (a
    correct reconstruction, run against 250,000 inputs, hit the output cap
    from normal output volume alone). _output_cap_hint() is a small, pure
    function, so this is tested directly rather than by driving the whole
    pipeline with hundreds of thousands of real inputs.
    """

    def test_large_range_hint_does_not_blame_the_generated_code(self):
        import sys as _sys

        import sandbox_score.sandbox_score  # noqa: F401  (ensure submodule imported)

        module = _sys.modules["sandbox_score.sandbox_score"]  # see note above

        hint = module._output_cap_hint(250_000)
        self.assertNotIn("runaway print loop", hint)
        self.assertIn("250000", hint)

    def test_small_range_hint_still_points_at_the_code(self):
        import sys as _sys

        import sandbox_score.sandbox_score  # noqa: F401  (ensure submodule imported)

        module = _sys.modules["sandbox_score.sandbox_score"]  # see note above

        hint = module._output_cap_hint(5)
        self.assertIn("runaway", hint)


class CompileEnvWindowsCompatTests(unittest.TestCase):
    """A live Windows run hit kotlinc's own JVM startup failing the same
    way jadx's did (see the sibling test/fix in
    tests/decompile_filter/test_filtering.py): _compile_env() not passing
    through TEMP/TMP left the JVM with no writable temp directory to fall
    back to on Windows (no fixed OS path there the way /tmp is on
    Linux/Mac). TEMP/TMP are directory-path hints, not secrets -- no
    reason to withhold them the way JAVA_TOOL_OPTIONS is."""

    def test_compile_env_passes_through_temp_and_tmp(self):
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {
                "TEMP": r"C:\Users\real-user\AppData\Local\Temp",
                "TMP": r"C:\Users\real-user\AppData\Local\Temp",
            },
        ):
            env = sandbox_score_module._compile_env()

        self.assertEqual(env["TEMP"], r"C:\Users\real-user\AppData\Local\Temp")
        self.assertEqual(env["TMP"], r"C:\Users\real-user\AppData\Local\Temp")


if __name__ == "__main__":
    unittest.main()
