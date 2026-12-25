"""Tests for bounded_communicate: a communicate() replacement that caps
captured stdout/stderr instead of buffering an unbounded amount into this
process's own memory. See _io_limits.py's module docstring for why this
exists -- a real print-flood from AI-generated Kotlin was demonstrated to
grow the HOST orchestrator's own RSS by several GB using plain
communicate(), independent of the sandboxed child's own RLIMIT_AS/
--memory limits.

Uses real subprocesses (python3 -c "...") rather than mocks, since the
whole point is the actual threaded read/write/kill behavior around a
real pipe -- a mock would just assert the test's own assumptions back at
itself.
"""
from __future__ import annotations

import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sandbox_score._io_limits import bounded_communicate  # noqa: E402


class BoundedCommunicateTests(unittest.TestCase):
    def test_normal_small_output_returns_promptly_and_in_full(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "print('hello world')"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        result = bounded_communicate(proc, None, timeout_secs=10, max_bytes=1_000_000)
        self.assertFalse(result.timed_out)
        self.assertFalse(result.truncated)
        self.assertEqual(result.stdout.strip(), "hello world")

    def test_stdin_is_actually_delivered_for_large_payloads(self):
        # A payload bigger than a typical OS pipe buffer (64KB) -- this
        # would deadlock with a naive write-then-read if stdin weren't
        # written from a background thread while stdout is drained
        # concurrently.
        payload = "\n".join(str(i) for i in range(50_000)) + "\n"
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; data = sys.stdin.read(); print(len(data))"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        result = bounded_communicate(proc, payload, timeout_secs=15, max_bytes=10_000_000)
        self.assertFalse(result.timed_out)
        self.assertFalse(result.truncated)
        self.assertEqual(int(result.stdout.strip()), len(payload))

    def test_runaway_output_is_capped_and_process_is_killed(self):
        # Simulates the exact scenario the review found: a tight loop
        # that just prints forever. Must be caught by the byte cap, not
        # by the timeout (the timeout is deliberately generous here so a
        # pass can only mean the cap itself did its job).
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "while True:\n    print('A' * 1_000_000)",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        start = time.monotonic()
        result = bounded_communicate(proc, None, timeout_secs=30, max_bytes=2_000_000)
        elapsed = time.monotonic() - start

        self.assertTrue(result.truncated, "expected the output cap to trigger")
        self.assertFalse(
            result.timed_out,
            "expected the byte cap to stop this long before the 30s timeout",
        )
        self.assertLess(
            elapsed, 15, "runaway output should be cut off quickly, not run near the timeout"
        )
        # Captured output should be in the right ballpark (at or just over
        # the cap), not unbounded.
        self.assertLess(len(result.stdout), 5_000_000)
        # The process must actually be dead, not left running.
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.poll())

    def test_genuine_timeout_is_reported_as_timed_out_not_truncated(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        result = bounded_communicate(proc, None, timeout_secs=1, max_bytes=1_000_000)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.truncated)
        proc.kill()
        proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
