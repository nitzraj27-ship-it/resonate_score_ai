"""AttackerProvider implementations (Part 1 of Contract C).

`claude-code` is the real, working provider (shells out to the `claude`
CLI). `codex`, `claude-api`, and `local:<model>` are interface-only stubs
for extensibility. `MockProvider` is the test double used by this
package's own test suite -- it never touches a network, subprocess, or
credential.
"""
from __future__ import annotations

import subprocess
from typing import Protocol, runtime_checkable


class ProviderError(Exception):
    """Raised when a provider fails to produce a response."""


@runtime_checkable
class AttackerProvider(Protocol):
    def run(self, source_dir: str, prompt: str) -> str:
        """Explores source_dir (read-only) and returns the raw final text answer."""
        ...


class ClaudeCodeProvider:
    """Shells out to the `claude` CLI and captures its final text output.

    NOTE: the `claude` binary is very likely not installed in CI/sandbox
    environments. That's expected -- this class is still exercised in
    tests via monkeypatching subprocess.run, never by actually invoking a
    real CLI or making a network call.
    """

    def __init__(self, binary: str = "claude", timeout_s: int = 600):
        self.binary = binary
        self.timeout_s = timeout_s

    def run(self, source_dir: str, prompt: str) -> str:
        # NOTE: the real `claude` CLI has no --cwd flag (verified against
        # the installed binary -- it errors with "unknown option '--cwd'").
        # The correct way to scope it to source_dir is the ordinary
        # subprocess working directory, same as any other CLI tool.
        #
        # The "--" here is defense-in-depth, not a fix for a current bug:
        # today `prompt` is always PROMPT_TEMPLATE/build_prompt()'s fixed
        # output, never attacker/user-controlled text. An independent
        # review flagged that without "--", a future caller passing a
        # prompt starting with "-" could have it misread as a CLI flag
        # rather than the prompt text. Verified the real `claude` CLI
        # accepts "-- " after "-p" (the prompt still reaches it normally).
        cmd = [self.binary, "-p", "--", prompt]
        try:
            proc = subprocess.run(
                cmd,
                cwd=source_dir,
                stdin=subprocess.DEVNULL,  # non-interactive: never wait on stdin
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ProviderError(
                f"'{self.binary}' CLI not found on PATH. Install/auth the "
                "Claude Code CLI to use the claude-code provider."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(
                f"claude-code provider timed out after {self.timeout_s}s"
            ) from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or '').strip()[:2000]
            raise ProviderError(
                f"claude-code provider exited with code {proc.returncode}: {detail}"
            )
        return proc.stdout


class CodexProvider:
    """Stub: same shape as ClaudeCodeProvider, using the `codex` CLI.

    Not fully built out per the task scope -- claude-code + MockProvider
    are what matter here. Left as a clear extension point.
    """

    def __init__(self, binary: str = "codex", timeout_s: int = 600):
        self.binary = binary
        self.timeout_s = timeout_s

    def run(self, source_dir: str, prompt: str) -> str:
        raise NotImplementedError("codex provider not yet implemented")


class ClaudeApiProvider:
    """Stub: Claude API call with read_file/grep/list_dir tools scoped to
    source_dir. Medium effort, build only after CLI providers work -- not
    in scope for this task beyond the interface shape.
    """

    def __init__(self, api_key: str | None = None, model: str = "claude-sonnet-4-5"):
        self.api_key = api_key
        self.model = model

    def run(self, source_dir: str, prompt: str) -> str:
        raise NotImplementedError("claude-api provider not yet implemented")


class LocalProvider:
    """Stub: local model (e.g. via Ollama). Per the contract, most local
    models can't reliably drive file-search tools, so this path would read
    the whole filtered folder into one prompt instead of exploring. Report
    generation must flag this provider type accordingly -- not built out
    here beyond the interface shape.
    """

    def __init__(self, model_name: str):
        self.model_name = model_name

    def run(self, source_dir: str, prompt: str) -> str:
        raise NotImplementedError(f"local provider ({self.model_name}) not yet implemented")


class MockProvider:
    """Trivial test double: returns a canned response (or raises a given
    exception), regardless of source_dir/prompt. Used by this package's
    own tests so they run with no real installed CLI, network, or API
    credentials.
    """

    def __init__(self, response: str = "", to_raise: Exception | None = None):
        self.response = response
        self.to_raise = to_raise
        self.calls: list[tuple[str, str]] = []

    def run(self, source_dir: str, prompt: str) -> str:
        self.calls.append((source_dir, prompt))
        if self.to_raise is not None:
            raise self.to_raise
        return self.response


def make_provider(provider_id: str) -> AttackerProvider:
    """Factory matching the orchestrator's `--provider` flag, e.g.
    "claude-code", "codex", "claude-api", "local:<model>".
    """
    if provider_id == "claude-code":
        return ClaudeCodeProvider()
    if provider_id == "codex":
        return CodexProvider()
    if provider_id == "claude-api":
        return ClaudeApiProvider()
    if provider_id.startswith("local:"):
        return LocalProvider(provider_id.split(":", 1)[1])
    raise ValueError(f"Unknown provider id: {provider_id!r}")
