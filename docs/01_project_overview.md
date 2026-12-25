# resonate_score_ai — Project Overview

## What this tool is

Given a developer's own signed Android APK, the tool:

1. Decompiles it (jadx, `--no-replace-consts`) and strips known library noise.
2. Sends an AI agent to explore the cleaned code with no files named for it,
   and asks it to find secrets and reconstruct business logic.
3. Verifies the agent's answer by compiling and running it against the real
   logic, over a wide input range, in an isolated sandbox.
4. Produces a Markdown report: what was found, how completely, which classes
   had to be traced to get there, and how confident the agent claimed to be.

It does **not** claim to measure whether a protection (R8, obfuscation,
encoding) works. Spike evidence below shows why that claim didn't hold up.

## Why the project changed direction

The original idea was a **clone-resistance tester**: build an app with and
without a protection, see whether an AI recovered less from the protected
build, and report the difference.

Across four spike rounds, every protection tried was fully defeated, by
every AI tried, including when the AI had to find the relevant files itself
rather than being pointed to them. See `03_spike_log.md` for the full
evidence. With no round ever showing a reduced score, there was nothing left
for a "resistance" tool to measure a difference against.

The tool was reshaped into an **exposure report**: instead of asking "did
this protection work?", it answers "what can an AI actually pull out of this
build, and what should move server-side?" — a claim the evidence directly
supports.

## Roles

- **Tech lead (Nithin):** owns scope, architecture, and approves every PR.
- **Mentor (Claude, this chat):** writes task briefs, reviews agent output,
  flags anything that deviates from contract, scope, or basic security
  practice before the tech lead has to find it.
- **Task agents:** one per contract branch, each builds, self-reviews
  against a checklist, tests, and opens a PR. Never merges its own work.

## Branches

| Branch | Contents |
| --- | --- |
| `contract_1_v0.1` | Task A — decompile + filter |
| `contract_2_v.01` | Task B — sandboxed scorer (compiles/runs untrusted Kotlin) |
| `contract_3_v0.1` | Task C — AI investigation + report generation |
| `contract_4_v0.1` | This `/docs` folder only — no code |
| `alpha-v1` | Integration branch. All PRs land here, never `main`, until approved. |
