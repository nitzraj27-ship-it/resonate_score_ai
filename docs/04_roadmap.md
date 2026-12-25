# Roadmap — 2-Day MVP

## Scope

| In | Out (later) |
| --- | --- |
| APK only | AAB / bundletool conversion |
| `claude-code` / `codex` CLI providers first | `claude-api`, `openai-api`, `local:<model>` as stretch |
| One run per report | Multi-run consistency scoring |
| Markdown report | HTML, Gradle plugin, CI integration |
| Reuse existing sample app | New test apps |

## Day 1

- Task A (decompile + filter) and Task B (sandboxed scorer) start in
  parallel — neither depends on the other.
- Task B is the one genuinely untested piece (compiling/running arbitrary
  AI-written Kotlin safely, no network, time-limited) and is treated as
  its own small spike within the task.

## Day 2

- Task C (investigation + `claude-code` provider + report) starts once
  Task A's real output exists to test against.
- Integration: a single CLI command chains A → C → B → report.
- End-to-end run against the real sample app, fix breaks, minimal README.

## Process per task

1. Agent writes `REASONING.md`: approach and trade-offs, before code.
2. Self-review against `02_contracts.md` and a short security checklist
   (no network from the sandbox, no shell injection from AI-generated
   code, scope matches the contract exactly).
3. One rewrite attempt allowed if self-review fails.
4. Run the contract's own tests.
5. Only then open a PR into `alpha-v1`. If blocked, write `ISSUE.md`
   instead of forcing a broken PR through.
6. Mentor (Claude) reads `REASONING.md`, diff, and test output, and flags
   anything that deviates from contract or scope before the tech lead
   reviews.
7. Tech lead approves or requests changes. Nothing merges without that
   approval. `alpha-v1` merges to `main` only after all contract PRs are
   approved.
