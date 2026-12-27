import subprocess

import pytest

from investigate.providers import (
    ClaudeApiProvider,
    ClaudeCodeProvider,
    CodexProvider,
    LocalProvider,
    MockProvider,
    ProviderError,
    _claude_subprocess_env,
    make_provider,
)
from sandbox_score._io_limits import BoundedCommunicateResult


class _FakeProc:
    """Minimal stand-in for a subprocess.Popen handle.

    ClaudeCodeProvider now reads output and handles timeouts entirely
    through bounded_communicate() (see providers.py), so the real
    stdout/stderr pipe reading never needs to be simulated here -- these
    tests stub bounded_communicate() directly and this class only needs
    to carry a `.returncode` and tolerate a `.kill()` call.
    """

    def __init__(self, returncode=0):
        self.returncode = returncode
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self.killed = False

    def kill(self):
        self.killed = True


def test_mock_provider_returns_canned_response():
    p = MockProvider(response="hello world")
    assert p.run("/some/dir", "prompt") == "hello world"
    assert p.calls == [("/some/dir", "prompt")]


def test_mock_provider_can_raise():
    p = MockProvider(to_raise=ProviderError("boom"))
    with pytest.raises(ProviderError):
        p.run("/dir", "prompt")


def test_claude_code_provider_success(monkeypatch):
    captured = {}

    def fake_popen(cmd, cwd, stdin, stdout, stderr, text, env):
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["stdin"] = stdin
        captured["env"] = env
        return _FakeProc(returncode=0)

    def fake_bounded_communicate(proc, stdin_payload, timeout_secs, max_bytes):
        captured["stdin_payload"] = stdin_payload
        return BoundedCommunicateResult(
            stdout="final answer", stderr="", timed_out=False, truncated=False
        )

    # shutil.which is mocked rather than left real: ClaudeCodeProvider now
    # resolves self.binary through it before ever calling Popen (a real
    # Windows bug -- see providers.py and test_claude_code_provider_
    # missing_binary below -- means the bare name alone isn't enough).
    # Returning the name unchanged keeps this test's own cmd[0] assertion
    # meaningful and independent of whatever "claude" happens to resolve
    # to (or not) in whatever environment runs this suite.
    monkeypatch.setattr("investigate.providers.shutil.which", lambda name: name)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        "investigate.providers.bounded_communicate", fake_bounded_communicate
    )
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "super-secret-value")
    provider = ClaudeCodeProvider()
    out = provider.run("/src", "do the thing")
    assert out == "final answer"
    # No --cwd flag -- the real `claude` CLI doesn't support one. Scoping
    # to source_dir is done via the ordinary subprocess working directory.
    # --restricted + --tools "Read,Grep,Glob": narrows the CLI to
    # read-only exploration only (verified against the real installed
    # binary's own --help; see providers.py for the full rationale).
    # No trailing prompt argument any more (finding #27, REASONING.md):
    # a long multi-line prompt passed as argv got mangled on Windows when
    # `claude` resolved to the claude.cmd batch shim, since cmd.exe
    # re-parses argv with its own escaping rules. The prompt now travels
    # over stdin instead, which is never subject to that re-parsing.
    assert captured["cmd"] == [
        "claude",
        "-p",
        "--restricted",
        "--tools",
        "Read,Grep,Glob",
    ]
    assert captured["cwd"] == "/src"
    assert captured["stdin"] == subprocess.PIPE
    assert captured["stdin_payload"] == "do the thing"
    # Regression test for a real finding: the subprocess used to inherit
    # the full host environment with no env= override at all, including
    # this exact sandbox's real AWS/GH/CloudSDK credentials.
    assert "AWS_SECRET_ACCESS_KEY" not in captured["env"]


def test_claude_code_provider_missing_binary(monkeypatch):
    # Primary "not found" path as of the Windows fix: shutil.which()
    # itself returns None, and Popen is never even called.
    monkeypatch.setattr("investigate.providers.shutil.which", lambda name: None)

    def fake_popen(*a, **k):
        raise AssertionError("Popen should not be called when which() finds nothing")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError, match="not found on PATH"):
        provider.run("/src", "prompt")


def test_claude_code_provider_binary_vanishes_between_which_and_popen(monkeypatch):
    # Defense-in-depth path: shutil.which() resolves something, but Popen
    # still raises FileNotFoundError (e.g. a race where the binary was
    # removed in between). Still reported as the same clean ProviderError,
    # not left to bubble up as a raw FileNotFoundError.
    monkeypatch.setattr(
        "investigate.providers.shutil.which", lambda name: "/resolved/claude"
    )

    def fake_popen(*a, **k):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError, match="not found on PATH"):
        provider.run("/src", "prompt")


def test_claude_code_provider_nonzero_exit(monkeypatch):
    def fake_popen(cmd, cwd, stdin, stdout, stderr, text, env):
        return _FakeProc(returncode=1)

    def fake_bounded_communicate(proc, stdin_payload, timeout_secs, max_bytes):
        return BoundedCommunicateResult(
            stdout="", stderr="auth error", timed_out=False, truncated=False
        )

    monkeypatch.setattr("investigate.providers.shutil.which", lambda name: name)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        "investigate.providers.bounded_communicate", fake_bounded_communicate
    )
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError, match="auth error"):
        provider.run("/src", "prompt")


def test_claude_code_provider_nonzero_exit_falls_back_to_stdout(monkeypatch):
    # Some CLI errors (e.g. auth) are written to stdout, not stderr.
    def fake_popen(cmd, cwd, stdin, stdout, stderr, text, env):
        return _FakeProc(returncode=1)

    def fake_bounded_communicate(proc, stdin_payload, timeout_secs, max_bytes):
        return BoundedCommunicateResult(
            stdout="auth error on stdout", stderr="", timed_out=False, truncated=False
        )

    monkeypatch.setattr("investigate.providers.shutil.which", lambda name: name)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        "investigate.providers.bounded_communicate", fake_bounded_communicate
    )
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError, match="auth error on stdout"):
        provider.run("/src", "prompt")


def test_claude_code_provider_timeout(monkeypatch):
    def fake_popen(cmd, cwd, stdin, stdout, stderr, text, env):
        return _FakeProc(returncode=None)

    def fake_bounded_communicate(proc, stdin_payload, timeout_secs, max_bytes):
        return BoundedCommunicateResult(
            stdout="", stderr="", timed_out=True, truncated=False
        )

    monkeypatch.setattr("investigate.providers.shutil.which", lambda name: name)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        "investigate.providers.bounded_communicate", fake_bounded_communicate
    )
    provider = ClaudeCodeProvider(timeout_s=1)
    with pytest.raises(ProviderError, match="timed out"):
        provider.run("/src", "prompt")


def test_claude_code_provider_truncated_output_raises(monkeypatch):
    # Regression test for a real finding: the subprocess previously had
    # no output cap at all, the same bug class already fixed once for
    # the sandboxed compiled-program run step (a buggy/verbose AI
    # response could grow this host process's own memory unboundedly).
    def fake_popen(cmd, cwd, stdin, stdout, stderr, text, env):
        return _FakeProc(returncode=0)

    def fake_bounded_communicate(proc, stdin_payload, timeout_secs, max_bytes):
        return BoundedCommunicateResult(
            stdout="partial...", stderr="", timed_out=False, truncated=True
        )

    monkeypatch.setattr("investigate.providers.shutil.which", lambda name: name)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        "investigate.providers.bounded_communicate", fake_bounded_communicate
    )
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError, match="bytes of combined stdout"):
        provider.run("/src", "prompt")


def test_claude_subprocess_env_strips_unrelated_credentials_and_keeps_allowed(
    monkeypatch,
):
    # Regression test for _claude_subprocess_env() in isolation: every
    # real credential an independent security review found leaking live
    # in this exact sandbox must be stripped, while the handful of vars
    # the `claude` CLI genuinely needs (auth, routing, proxy, PATH/HOME)
    # must survive.
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "aws-key-id")
    monkeypatch.setenv("GH_TOKEN", "gh-token")
    monkeypatch.setenv("GITHUB_TOKEN", "github-token")
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "cloudsdk-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/real-user")

    env = _claude_subprocess_env()

    for leaked in (
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
    ):
        assert leaked not in env, f"{leaked} must not reach the claude subprocess"

    assert env["ANTHROPIC_API_KEY"] == "anthropic-key"
    assert env["HTTPS_PROXY"] == "http://proxy.example:8080"
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/home/real-user"


def test_claude_subprocess_env_passes_through_temp_and_tmp(monkeypatch):
    # Found missing by a live Windows run against the sibling jadx/kotlinc
    # subprocesses (same minimal/allowlisted-env pattern, same gap): a JVM
    # needs TEMP/TMP to find a writable temp dir on Windows, where there's
    # no fixed fallback the way /tmp is on Linux/Mac. Not credentials (this
    # repo's own security review was about secrets, not path hints), so
    # added to the allowlist alongside that fix.
    monkeypatch.setenv("TEMP", r"C:\Users\real-user\AppData\Local\Temp")
    monkeypatch.setenv("TMP", r"C:\Users\real-user\AppData\Local\Temp")

    env = _claude_subprocess_env()

    assert env["TEMP"] == r"C:\Users\real-user\AppData\Local\Temp"
    assert env["TMP"] == r"C:\Users\real-user\AppData\Local\Temp"


def test_claude_subprocess_env_passes_through_system_root(monkeypatch):
    # Found live: the real `claude` CLI (built on Bun) refuses to do any
    # networking on Windows without SystemRoot set -- "Bun needs this set
    # in order for network requests to work" -- and this provider is
    # nothing but network requests to the Anthropic API. Not a secret
    # (it's just C:\Windows), same class as the TEMP/TMP fix above. Both
    # casings checked since the allowlist match is case-sensitive against
    # the real os.environ.
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")

    env = _claude_subprocess_env()

    assert env["SystemRoot"] == r"C:\Windows"
    assert env["SYSTEMROOT"] == r"C:\Windows"


def test_stub_providers_raise_not_implemented():
    with pytest.raises(NotImplementedError):
        CodexProvider().run("/src", "prompt")
    with pytest.raises(NotImplementedError):
        ClaudeApiProvider().run("/src", "prompt")
    with pytest.raises(NotImplementedError):
        LocalProvider("llama3").run("/src", "prompt")


def test_make_provider_factory():
    assert isinstance(make_provider("claude-code"), ClaudeCodeProvider)
    assert isinstance(make_provider("codex"), CodexProvider)
    assert isinstance(make_provider("claude-api"), ClaudeApiProvider)
    local = make_provider("local:llama3")
    assert isinstance(local, LocalProvider)
    assert local.model_name == "llama3"
    with pytest.raises(ValueError):
        make_provider("nonsense")
