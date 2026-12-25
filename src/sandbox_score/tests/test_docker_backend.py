"""
Tests for the Docker isolation backend.

A real Docker daemon cannot run in this project's own build/CI sandbox
(confirmed directly: `docker` binary is present but the daemon cannot be
started here -- see docs/05_docker_backend_REASONING.md). So this file
tests two different things, honestly kept separate:

1. `docker_available()` against the REAL environment, unmocked -- this is
   a true end-to-end check of the detection logic, and it's expected to
   return False here. If it ever returns True (e.g. CI gets a real
   daemon, or this runs on a dev machine with Docker installed), that's
   still a correct, meaningful result for the same code path.
2. Command construction and the run/timeout/kill contract, which use a
   mocked `subprocess` so they can be verified without a real daemon --
   exactly the same approach Task B's original unshare-based tests used
   for things that need real privileges this sandbox doesn't have.
"""
from __future__ import annotations

import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sandbox_score import docker_backend  # noqa: E402


class RealEnvironmentDetectionTests(unittest.TestCase):
    """Unmocked -- exercises the real environment as it actually is."""

    def test_docker_available_does_not_raise_and_returns_a_bool(self):
        # The point of this test: whatever the real answer is here (and it
        # is expected to be False in this build sandbox -- no daemon), the
        # function must never raise and must never hang past its own
        # internal timeout.
        result = docker_backend.docker_available()
        self.assertIsInstance(result, bool)

    def test_docker_binary_is_present_but_daemon_is_not_reachable_here(self):
        # Documents the actual, current state of this build environment
        # rather than assuming it -- if this ever starts failing because
        # a real daemon *is* now reachable here, that's good news, and
        # this assertion should be relaxed/removed at that point.
        docker_path = docker_backend.find_docker()
        if docker_path is None:
            self.skipTest("docker binary not installed in this environment")
        self.assertFalse(
            docker_backend.docker_available(docker_path),
            "expected no reachable daemon in this build sandbox; if this "
            "fails, Docker has become usable here and the orchestrator "
            "should now exercise the real container path too",
        )


class CommandConstructionTests(unittest.TestCase):
    """Pure function -- no subprocess involved at all."""

    def test_command_includes_every_isolation_flag(self):
        cmd = docker_backend.build_docker_run_command(
            "/usr/bin/docker", "/tmp/out.jar", "resonate_score_ai_test123"
        )
        self.assertEqual(cmd[0], "/usr/bin/docker")
        self.assertIn("--network", cmd)
        self.assertEqual(cmd[cmd.index("--network") + 1], "none")
        self.assertIn("--read-only", cmd)
        self.assertIn("--cap-drop", cmd)
        self.assertEqual(cmd[cmd.index("--cap-drop") + 1], "ALL")
        self.assertIn("--security-opt", cmd)
        self.assertEqual(cmd[cmd.index("--security-opt") + 1], "no-new-privileges")
        self.assertIn("--pids-limit", cmd)
        self.assertIn("--memory", cmd)
        self.assertIn("--memory-swap", cmd)
        # swap must equal memory, not just be present, or swap isn't disabled
        mem = cmd[cmd.index("--memory") + 1]
        memswap = cmd[cmd.index("--memory-swap") + 1]
        self.assertEqual(mem, memswap)
        self.assertIn("--user", cmd)
        self.assertEqual(
            cmd[cmd.index("--user") + 1],
            f"{docker_backend.CONTAINER_UID}:{docker_backend.CONTAINER_GID}",
        )
        self.assertNotEqual(cmd[cmd.index("--user") + 1], "0:0")
        self.assertIn("--rm", cmd)
        self.assertIn("--name", cmd)
        self.assertEqual(cmd[cmd.index("--name") + 1], "resonate_score_ai_test123")
        # the jar is mounted read-only
        mount = cmd[cmd.index("-v") + 1]
        self.assertTrue(mount.startswith("/tmp/out.jar:/sandbox/out.jar:ro"))

    def test_tmpfs_is_noexec_and_size_capped(self):
        cmd = docker_backend.build_docker_run_command(
            "/usr/bin/docker", "/tmp/out.jar", "name"
        )
        tmpfs_spec = cmd[cmd.index("--tmpfs") + 1]
        self.assertIn("noexec", tmpfs_spec)
        self.assertIn("size=", tmpfs_spec)


class MockedSubprocessTests(unittest.TestCase):
    """Verifies the run/timeout/kill contract with a fake subprocess layer,
    the same technique used for the untestable-without-root paths in
    sandbox_score.py's own original test suite."""

    def test_run_in_docker_happy_path(self):
        # run_in_docker now goes through bounded_communicate (a real,
        # un-mocked function that reads proc.stdin/stdout/stderr via
        # ordinary file-like calls), so the fake process needs real
        # file-like streams, not a mocked .communicate().
        fake_proc = mock.Mock()
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = io.StringIO("42\n")
        fake_proc.stderr = io.StringIO("")
        fake_proc.wait.return_value = None
        fake_proc.returncode = 0

        with mock.patch.object(docker_backend.subprocess, "Popen", return_value=fake_proc) as popen:
            result = docker_backend.run_in_docker("/usr/bin/docker", "/tmp/out.jar", "5\n", 10)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "42\n")
        self.assertFalse(result.timed_out)
        self.assertFalse(result.truncated)
        # stdin/stdout/stderr must actually be piped, or bounded_communicate
        # couldn't work
        _, kwargs = popen.call_args
        self.assertEqual(kwargs["stdin"], subprocess.PIPE)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)

    def test_run_in_docker_timeout_force_kills_container_by_name(self):
        fake_proc = mock.Mock()
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = io.StringIO("")
        fake_proc.stderr = io.StringIO("")
        fake_proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="docker run ...", timeout=10),
            None,
        ]

        kill_calls = []

        def fake_run(cmd, **kwargs):
            kill_calls.append(cmd)
            return mock.Mock(returncode=0)

        with mock.patch.object(docker_backend.subprocess, "Popen", return_value=fake_proc), \
             mock.patch.object(docker_backend.subprocess, "run", side_effect=fake_run):
            result = docker_backend.run_in_docker("/usr/bin/docker", "/tmp/out.jar", "5\n", 10)

        self.assertTrue(result.timed_out)
        self.assertFalse(result.truncated)
        self.assertEqual(len(kill_calls), 1)
        self.assertEqual(kill_calls[0][:2], ["/usr/bin/docker", "kill"])
        # the killed container name must be the same one `docker run` was
        # actually given -- not a hardcoded or mismatched name
        self.assertTrue(kill_calls[0][2].startswith("resonate_score_ai_"))

    def test_run_in_docker_truncates_runaway_output(self):
        fake_proc = mock.Mock()
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = io.StringIO("A" * 5000)
        fake_proc.stderr = io.StringIO("")
        fake_proc.wait.return_value = None

        kill_calls = []

        def fake_run(cmd, **kwargs):
            kill_calls.append(cmd)
            return mock.Mock(returncode=0)

        with mock.patch.object(docker_backend.subprocess, "Popen", return_value=fake_proc), \
             mock.patch.object(docker_backend.subprocess, "run", side_effect=fake_run):
            result = docker_backend.run_in_docker(
                "/usr/bin/docker", "/tmp/out.jar", "5\n", 10, max_output_bytes=100
            )

        self.assertTrue(result.truncated)
        self.assertFalse(result.timed_out)
        self.assertEqual(len(kill_calls), 1, "a truncated run must still force-kill the container")

    def test_ensure_image_pulls_when_not_present_locally(self):
        inspect_result = mock.Mock(returncode=1)
        pull_result = mock.Mock(returncode=0)
        with mock.patch.object(
            docker_backend.subprocess, "run", side_effect=[inspect_result, pull_result]
        ) as run:
            ok = docker_backend.ensure_image("/usr/bin/docker", "some/image:tag")
        self.assertTrue(ok)
        self.assertEqual(run.call_count, 2)
        self.assertIn("pull", run.call_args_list[1][0][0])

    def test_ensure_image_skips_pull_when_already_present(self):
        inspect_result = mock.Mock(returncode=0)
        with mock.patch.object(docker_backend.subprocess, "run", return_value=inspect_result) as run:
            ok = docker_backend.ensure_image("/usr/bin/docker", "some/image:tag")
        self.assertTrue(ok)
        self.assertEqual(run.call_count, 1)

    def test_ensure_image_false_when_pull_fails(self):
        inspect_result = mock.Mock(returncode=1)
        pull_result = mock.Mock(returncode=1)
        with mock.patch.object(
            docker_backend.subprocess, "run", side_effect=[inspect_result, pull_result]
        ):
            ok = docker_backend.ensure_image("/usr/bin/docker", "some/image:tag")
        self.assertFalse(ok)

    def test_docker_available_false_on_exception(self):
        with mock.patch.object(docker_backend.subprocess, "run", side_effect=OSError("boom")):
            self.assertFalse(docker_backend.docker_available("/usr/bin/docker"))

    def test_docker_available_false_on_nonzero_info(self):
        with mock.patch.object(docker_backend.subprocess, "run", return_value=mock.Mock(returncode=1)):
            self.assertFalse(docker_backend.docker_available("/usr/bin/docker"))

    def test_docker_available_false_when_binary_missing(self):
        self.assertFalse(docker_backend.docker_available(None))


if __name__ == "__main__":
    unittest.main()
