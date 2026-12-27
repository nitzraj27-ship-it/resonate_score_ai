"""AttackerProvider implementations (Part 1 of Contract C).

`claude-code` is the real, working provider (shells out to the `claude`
CLI). `codex`, `claude-api`, and `local:<model>` are interface-only stubs
for extensibility. `MockProvider` is the test double used by this
package's own test suite -- it never touches a network, subprocess, or
credential.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Protocol, runtime_checkable

# Reused rather than duplicated: unlike the small, simple, fully
# independent _compile_env()/_jadx_env() helpers (one in sandbox_score,
# one in decompile_filter -- each only a handful of lines, deliberately
# kept per-module), bounded_communicate() is substantial, already-tested
# logic (threaded reading, a byte cap, and a timeout-kill-latency fix
# from an independent security review) that this provider needs
# unmodified. Duplicating it would mean carrying a second copy of that
# same bug surface forward. `src/` is already a shared root every module
# here imports from -- cli.py itself already does
# `from sandbox_score.sandbox_score import MAX_INPUT_RANGE_SIZE` -- so
# this import follows an existing, established pattern rather than
# introducing a new one.
from sandbox_score._io_limits import DEFAULT_MAX_OUTPUT_BYTES, bounded_communicate


class ProviderError(Exception):
    """Raised when a provider fails to produce a response."""


@runtime_checkable
class AttackerProvider(Protocol):
    def run(self, source_dir: str, prompt: str) -> str:
        """Explores source_dir (read-only) and returns the raw final text answer."""
        ...


# Env vars the `claude` CLI subprocess is allowed to inherit; everything
# else is stripped. Wider than _compile_env()/_jadx_env() by necessity:
# unlike kotlinc/jadx, this subprocess has a genuine, documented network
# need (it calls the Anthropic API), so a blank-plus-two-vars override
# isn't an option here -- this is a real allowlist.
#
# An independent security review demonstrated this host's own real
# credentials -- AWS_SECRET_ACCESS_KEY, AWS_ACCESS_KEY_ID, GH_TOKEN,
# GITHUB_TOKEN, CLOUDSDK_AUTH_ACCESS_TOKEN, none of which the `claude`
# CLI has any legitimate need for -- are inherited today via the same
# "no env= override at all" pattern already fixed once for jadx and once
# for kotlinc. This is the broadest instance of that same bug class: it
# leaks on every ordinary successful run, not just a crash/error path.
_ALLOWED_ENV_VARS = frozenset(
    {
        "PATH",
        "HOME",  # needed so `claude` finds the user's own `claude login` state
        # Anthropic API auth/routing, for a user who authenticates this
        # way instead of (or in addition to) a prior `claude login`.
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        # Standard proxy configuration. Both casings are passed through
        # since different tools/libraries honor different ones.
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "NO_PROXY",
        "no_proxy",
        # Common custom-CA-bundle variables across the ecosystems a
        # Node.js CLI's underlying HTTP stack might consult. Harmless to
        # pass through ones `claude` doesn't use -- an unused variable
        # naming a CA file path is not a credential.
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "REQUESTS_CA_BUNDLE",
        # Directory-path hints, not secrets -- same class of bug as the
        # jadx/kotlinc env builders in the sibling packages, found by a
        # live Windows run: a JVM (and, plausibly, this Node-based CLI's
        # own temp-file handling) needs TEMP/TMP to find a writable temp
        # directory on Windows, where there's no fixed fallback the way
        # /tmp is on Linux/Mac.
        "TEMP",
        "TMP",
        # Found live: the real `claude` CLI is built on Bun, which refuses
        # to do ANY networking on Windows without SystemRoot set --
        # "error: The %SystemRoot% environment variable is not set. Bun
        # needs this set in order for network requests to work." -- and
        # the claude-code provider is, by definition, nothing but network
        # requests to the Anthropic API. Same bug class as TEMP/TMP above:
        # an OS path (C:\Windows), not a secret. Both casings included --
        # _claude_subprocess_env()'s allowlist check is a plain, case-
        # sensitive dict-key match against the real os.environ, and
        # Windows processes have been observed setting this under either
        # casing depending on context.
        "SystemRoot",
        "SYSTEMROOT",
    }
)


def _claude_subprocess_env() -> dict:
    """Builds an allowlisted environment for the `claude` CLI subprocess.

    See _ALLOWED_ENV_VARS above. Falls back to a workable minimum if
    PATH/HOME aren't set in the real environment at all, mirroring the
    defensive-default style of _jadx_env()/_compile_env().
    """
    env = {k: v for k, v in os.environ.items() if k in _ALLOWED_ENV_VARS}
    env.setdefault("PATH", "/usr/bin:/bin")
    env.setdefault("HOME", os.environ.get("HOME", "/tmp"))
    return env


class ClaudeCodeProvider:
    """Shells out to the `claude` CLI and captures its final text output.

    NOTE: the `claude` binary is very likely not installed in CI/sandbox
    environments. That's expected -- this class is still exercised in
    tests via monkeypatching subprocess.run, never by actually invoking a
    real CLI or making a network call.
    """

    def __init__(
        self,
        binary: str = "claude",
        timeout_s: int = 600,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ):
        self.binary = binary
        self.timeout_s = timeout_s
        self.max_output_bytes = max_output_bytes

    def run(self, source_dir: str, prompt: str) -> str:
        # NOTE: the real `claude` CLI has no --cwd flag (verified against
        # the installed binary -- it errors with "unknown option '--cwd'").
        # The correct way to scope it to source_dir is the ordinary
        # subprocess working directory, same as any other CLI tool.
        #
        # --restricted + --tools "Read,Grep,Glob": this prompt only ever
        # needs read-only exploration (see the AttackerProvider contract
        # above), so the CLI is told that explicitly rather than trusting
        # it to only call read-only tools on its own initiative. Verified
        # against the real installed binary's own --help:
        # --restricted removes the code-running tools (Bash and friends)
        # and WebFetch, ignores project/local settings files (relevant
        # here because source_dir is attacker-controlled decompiled
        # output -- a planted .claude/settings.json in it must not be
        # able to grant itself more tools), starts no plugin language
        # servers, confines file tools to the working directory, and
        # refuses bypassPermissions. --tools then narrows the built-in
        # set itself down to exactly Read/Grep/Glob, so Write/Edit/
        # NotebookEdit -- not covered by --restricted's own tool
        # removal -- are excluded too, and WebFetch stays excluded since
        # it isn't named here. An independent security review identified
        # this as a large, cheap win for closing off excessive agency;
        # --restricted itself was found independently, by checking the
        # real --help text rather than trusting that recommendation's
        # narrower --disallowedTools suggestion at face value.
        #
        # (The prompt used to be passed as a trailing "--", prompt CLI
        # argument here, with "--" as defense-in-depth against it being
        # misread as a flag. That delivery mechanism was replaced -- see
        # the comment above cmd's new definition below -- so the prompt
        # no longer appears in argv at all, and the "--" concern is moot.)
        #
        # Resolve self.binary via shutil.which() first rather than handing
        # the bare name straight to Popen. Found live on Windows: `claude`
        # is installed there as an npm shim (both an extension-less
        # `claude` file and a `claude.cmd`), and `where.exe claude` finds
        # it fine -- but subprocess.Popen(["claude", ...]) without
        # shell=True still raised FileNotFoundError. Root cause: on
        # Windows, Popen (without shell=True) goes through CreateProcess,
        # whose own implicit executable search does NOT consult the
        # PATHEXT env var, so it never tries the .cmd extension -- unlike
        # an interactive shell's command resolution (or `where.exe`, or
        # Python's own shutil.which(), which explicitly checks PATHEXT),
        # none of which go through CreateProcess's search at all. This
        # silently made the one real, working provider entirely unusable
        # on Windows. shutil.which() resolves to the correct full path
        # (e.g. ...\npm\claude.cmd) up front, sidestepping CreateProcess's
        # search limitation entirely; on Linux/Mac this is a no-op change
        # (it resolves the same extension-less shim Popen already found).
        resolved_binary = shutil.which(self.binary)
        if resolved_binary is None:
            raise ProviderError(
                f"'{self.binary}' CLI not found on PATH. Install/auth the "
                "Claude Code CLI to use the claude-code provider."
            )

        # The prompt travels over stdin, not as a trailing CLI argument.
        #
        # Found live on Windows (finding #27, REASONING.md): shutil.which()
        # resolves "claude" to claude.cmd there -- an npm shim batch file,
        # not a native .exe. subprocess.Popen invoking a .bat/.cmd file is
        # documented upstream (CPython's own bug tracker) to behave as if
        # shell=True regardless of how the args are passed: Windows routes
        # it through cmd.exe, which re-parses the whole command line using
        # its OWN escaping rules -- a different dialect than the VC++/
        # CreateProcess rules Python's list2cmdline correctly implements
        # for native executables. Our prompt is long, multi-line, and full
        # of characters cmd.exe treats specially (markdown "|" field
        # separators, "<>", embedded newlines). Passed as a trailing argv
        # string, cmd.exe's reparse mangled it: the real claude CLI ran
        # successfully (no crash) but received only a fragment, and
        # responded asking what the task was instead of investigating.
        #
        # stdin sidesteps this entirely -- it's a raw byte/text stream,
        # never subject to any shell/cmd.exe command-line splitting, no
        # matter whether the resolved binary is a native .exe or a batch
        # shim. It's also the officially documented way to feed `claude
        # -p` a prompt (verified: code.claude.com/docs/en/headless --
        # "echo '...' | claude -p" with no trailing prompt argument).
        cmd = [
            resolved_binary,
            "-p",
            "--restricted",
            "--tools",
            "Read,Grep,Glob",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=source_dir,
                stdin=subprocess.PIPE,  # the prompt is written here, see above
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=_claude_subprocess_env(),
            )
        except FileNotFoundError as exc:
            # Defense in depth, not the primary path any more: covers the
            # narrow race where the binary shutil.which() just resolved is
            # removed between that check and this call.
            raise ProviderError(
                f"'{self.binary}' CLI not found on PATH. Install/auth the "
                "Claude Code CLI to use the claude-code provider."
            ) from exc

        try:
            result = bounded_communicate(
                proc, prompt, self.timeout_s, self.max_output_bytes
            )
        except Exception as exc:
            try:
                proc.kill()
            except Exception:
                pass
            raise ProviderError(
                f"error while running claude-code provider: {exc}"
            ) from exc

        if result.timed_out:
            raise ProviderError(
                f"claude-code provider timed out after {self.timeout_s}s"
            )
        if result.truncated:
            raise ProviderError(
                f"claude-code provider produced more than "
                f"{self.max_output_bytes} bytes of combined stdout/stderr "
                "and was killed; this cap protects the host process "
                "running this tool, independent of any limit the "
                "provider's own output might otherwise have"
            )

        returncode = proc.returncode if proc.returncode is not None else -1
        if returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[:2000]
            raise ProviderError(
                f"claude-code provider exited with code {returncode}: {detail}"
            )
        return result.stdout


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
