# Exposure Report Tool: Interface Contracts (v1, for the 2-day MVP)

These four functions are the boundaries between tasks. Each can be built by a
separate agent, in a separate folder or worktree, once these shapes are fixed.
Nobody should need to open another task's code to build their own.

## 1. decompile_and_filter (Task A)

```python
def decompile_and_filter(apk_path: str, out_dir: str) -> str:
    """
    Runs jadx --no-replace-consts on apk_path into out_dir.
    Deletes known library packages from out_dir/sources
    (androidx, kotlin, kotlinx, com/google, org/jetbrains, _COROUTINE, ...).
    Returns the path to the cleaned sources folder: out_dir/sources
    Raises DecompileError if jadx fails or produces no .java/.kt files.
    """
```

- Input: path to a signed release APK.
- Output: a folder of only the app's own likely code (library noise removed).
- Does not call any AI. Pure file processing.

## 2. investigate (Task C)

### 2a. AttackerProvider — pluggable AI backend

```python
class AttackerProvider(Protocol):
    def run(self, source_dir: str, prompt: str) -> str:
        """
        Explores source_dir (read-only, no network reachable from inside it)
        and returns the raw final text answer. How it explores is up to the
        implementation -- tool-use, CLI agent, or a context dump.
        """
```

Providers, in build order:

| id | Implementation | Effort | Notes |
| --- | --- | --- | --- |
| `claude-code` | `subprocess.run(["claude", "-p", prompt, "--cwd", source_dir])`, capture final answer | **Lowest — build first** | Already validated in spike 3b |
| `codex` | Same pattern, `codex` CLI | Low | Same shape as above |
| `claude-api` | Claude API call with `read_file`/`grep`/`list_dir` tools you implement, scoped to `source_dir` | Medium | Build only after the CLI providers work |
| `openai-api` | Same pattern, OpenAI API | Medium | Stretch goal |
| `local:<model>` | Ollama or similar. Most local models can't reliably drive file-search tools, so this path reads the whole filtered folder into one prompt instead of exploring | Medium, but **expect weaker, not-directly-comparable results** | Report must flag this provider type as "no exploration, full context given" so a low score isn't misread as the app being safer |

Selected via a `--provider` CLI flag, e.g. `--provider claude-code` or `--provider local:llama3`.
Requires an API key only for the `*-api` providers; CLI providers reuse the
user's existing `claude`/`codex` login; local providers need no key at all.

### 2b. investigate

```python
@dataclass
class TracedClass:
    name: str
    role: str
    how_found: str   # e.g. "referenced from ha as mf.d", "text search"

@dataclass
class Secret:
    value: str
    location: str    # file:line
    encoding: str     # "plaintext" | "xor" | "base64" | "unknown"

@dataclass
class InvestigationResult:
    secrets: list[Secret]
    reconstructed_function: str   # Kotlin source, one function
    classes_traced: list[TracedClass]
    raw_response: str             # full agent output, for the report/debug

def investigate(source_dir: str, prompt: str, provider: AttackerProvider) -> InvestigationResult:
    """
    Calls provider.run(source_dir, prompt). Agent explores on its own (or,
    for a 'local' provider, reads the full context it was given); no files
    are named for it in the prompt.
    Parses the raw answer into the shape above.
    Raises InvestigationError if the response can't be parsed into this shape.
    """
```

- Input: the cleaned folder from Task A, a fixed prompt template, and a chosen provider.
- Output: structured findings, not just text, regardless of which provider ran.

## 3. sandbox_score (Task B — build first, highest risk)

```python
@dataclass
class ScoreResult:
    total: int
    matches: int
    mismatches: list[tuple]   # (input, expected, got), capped at ~20
    compiled: bool
    error: str | None

def sandbox_score(kotlin_fn: str, oracle_module: str, input_range) -> ScoreResult:
    """
    Compiles kotlin_fn inside a Docker container (no network, time limit).
    Runs it against oracle_module's real function over input_range.
    Returns match counts, or compiled=False and error set if it won't build.
    Never raises on bad AI code -- a broken function is a valid result (0 score),
    not a crash.
    """
```

- Input: the raw Kotlin text from `investigate`'s `reconstructed_function`.
- Output: a verified score. Never trusts the AI's own claim of correctness.

## 4. generate_report (Task D)

```python
def generate_report(investigation: InvestigationResult,
                     score: ScoreResult,
                     meta: dict) -> str:
    """
    meta: {"apk": str, "provider": str, "date": str, "duration_s": float}
    Returns a Markdown report: secrets found, logic recovery score,
    classes traced (table), confidence notes from raw_response, and meta.
    Pure formatting. No AI calls, no file I/O beyond returning the string.
    """
```

## Orchestrator (Task E, built last, by hand)

```python
def run(apk_path: str, provider_id: str = "claude-code") -> str:
    sources = decompile_and_filter(apk_path, "work/out")
    provider = make_provider(provider_id)   # factory: "claude-code" | "codex" | "claude-api" | "local:<model>"
    result = investigate(sources, PROMPT, provider)
    score = sandbox_score(result.reconstructed_function, "oracle.PriceCalculator", range(0, 20001))
    return generate_report(result, score, meta={"provider": provider_id, ...})
```

## Rules for every task agent

- Work only inside your own folder/worktree. Don't touch another task's files.
- Match the function signatures above exactly, including field names.
- If something in your task can't produce the agreed shape, stop and say so --
  don't quietly change the contract.
- Open a PR / diff for review. Nothing merges to main without approval.
