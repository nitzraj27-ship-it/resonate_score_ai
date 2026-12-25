import subprocess

import pytest

from investigate.providers import (
    ClaudeApiProvider,
    ClaudeCodeProvider,
    CodexProvider,
    LocalProvider,
    MockProvider,
    ProviderError,
    make_provider,
)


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

    def fake_run(cmd, cwd, stdin, capture_output, text, timeout, check):
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="final answer", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    provider = ClaudeCodeProvider()
    out = provider.run("/src", "do the thing")
    assert out == "final answer"
    # No --cwd flag -- the real `claude` CLI doesn't support one. Scoping
    # to source_dir is done via the ordinary subprocess working directory.
    # "--" marks end-of-options so the prompt is never misread as a flag
    # (defense-in-depth: today the prompt is always a fixed template, but
    # this is cheap insurance against a future untrusted-prompt caller).
    assert captured["cmd"] == ["claude", "-p", "--", "do the thing"]
    assert captured["cwd"] == "/src"


def test_claude_code_provider_missing_binary(monkeypatch):
    def fake_run(*a, **k):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "run", fake_run)
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError):
        provider.run("/src", "prompt")


def test_claude_code_provider_nonzero_exit(monkeypatch):
    def fake_run(cmd, cwd, stdin, capture_output, text, timeout, check):
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="auth error")

    monkeypatch.setattr(subprocess, "run", fake_run)
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError, match="auth error"):
        provider.run("/src", "prompt")


def test_claude_code_provider_nonzero_exit_falls_back_to_stdout(monkeypatch):
    # Some CLI errors (e.g. auth) are written to stdout, not stderr.
    def fake_run(cmd, cwd, stdin, capture_output, text, timeout, check):
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="auth error on stdout", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    provider = ClaudeCodeProvider()
    with pytest.raises(ProviderError, match="auth error on stdout"):
        provider.run("/src", "prompt")


def test_claude_code_provider_timeout(monkeypatch):
    def fake_run(cmd, cwd, stdin, capture_output, text, timeout, check):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", fake_run)
    provider = ClaudeCodeProvider(timeout_s=1)
    with pytest.raises(ProviderError):
        provider.run("/src", "prompt")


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
