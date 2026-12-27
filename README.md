# resonate_score_ai

Given a developer's own signed Android APK, reconstructs what an attacker
could recover from it with no hints, then verifies the reconstruction
against the real logic in an isolated sandbox. See
`docs/01_project_overview.md` for the full picture, `docs/02_contracts.md`
for the pipeline's internal contracts, and `docs/06_bugfix_round1_REASONING.md`
for the live bug-fix log this note is part of.

## How providers are handled (for future use)

The CLI's `--provider` flag selects an `AttackerProvider` implementation
(`src/investigate/providers.py`), all sharing one interface:
`run(source_dir: str, prompt: str) -> str`. As of this writing:

- **`claude-code`** is the only fully implemented provider. It shells out
  to the real `claude` CLI.
- **`codex`**, **`claude-api`**, and **`local:<model>`** are interface
  -only stubs (`raise NotImplementedError`) -- extension points, not yet
  built out. This is deliberate and DEFERRED pending the repo owner's
  signal; see `docs/06_bugfix_round1_REASONING.md`'s "What's still
  deliberately NOT fixed" section.

### How `ClaudeCodeProvider` delivers its prompt, and why

`ClaudeCodeProvider` resolves `claude` via `shutil.which()`, which on
Windows resolves to `claude.cmd` -- an npm shim batch file, not a native
`.exe`. `subprocess.Popen` on Windows invoking a `.bat`/`.cmd` file,
even as an argument list with no `shell=True`, is documented upstream (in
CPython's own bug tracker) to behave as if `shell=True` regardless: the
call is silently routed through `cmd.exe`, which re-parses the full
command line using its own escaping rules -- not the rules Python's own
`list2cmdline` assumes for native executables. A long, multi-line prompt
string (markdown headers, `|` characters, angle brackets, embedded
newlines) passed as a trailing CLI argument is exactly the shape of
input that parsing mismatch mangles.

This was found live on Windows: the real `claude` CLI ran successfully
(no crash, no error) but returned a confused "your message doesn't
include a task" response instead of the expected structured answer --
the prompt text had been corrupted somewhere between Python and the
agent, not by anything wrong with the prompt itself. See finding #27 in
`docs/06_bugfix_round1_REASONING.md` for the full diagnosis.

**Fixed:** the prompt is no longer passed as a CLI argument at all -- it
travels over stdin, which is a raw byte/text stream never subject to
shell/cmd.exe command-line splitting, regardless of whether the resolved
binary is a native executable or a batch shim. This also matches the
officially documented way to feed `claude -p` a prompt (`code.claude.com
/docs/en/headless`: `echo "..." | claude -p`, no trailing argument).

**Takeaway for whoever builds out the next CLI-shelling provider**: don't
assume CLI-argument prompt delivery is safe just because it works on
Linux/Mac. Prefer stdin from the start when the target CLI supports it --
if `CodexProvider` eventually shells out to a CLI that also resolves to a
Windows batch/shell shim, the same class of bug can recur. Providers
that call an API directly (e.g. `ClaudeApiProvider`, once built out)
aren't exposed to this at all -- there's no subprocess or argv involved.
