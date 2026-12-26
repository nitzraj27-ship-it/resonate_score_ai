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
        # never hang indefinitely.
        self.assertLess(elapsed, 60)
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

    def test_forcing_docker_backend_fails_cleanly_when_unusable(self):
        os.environ["SANDBOX_SCORE_BACKEND"] = "docker"
        result = sandbox_score(self.GOOD_KT, ORACLE_PATH, INPUT_RANGE)
        # Must not crash or silently fall back -- "docker" is a strict
        # request, so an honest, specific error is the correct outcome
        # here, not a quiet retry on another backend.
        self.assertIsNotNone(result.error)
        self.assertIn("docker", result.error.lower())
        self.assertEqual(result.isolation, "none")


if __name__ == "__main__":
    unittest.main()
