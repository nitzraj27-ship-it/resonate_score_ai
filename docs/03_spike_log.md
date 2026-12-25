# Spike Log — Evidence for the Pivot

All rounds used a Kotlin sample app (`org.stock.testapplication`) with a
planted fake key and a price-calculation formula known only to the tester.
Full decompiled code was never trusted by eye — every AI answer was scored
by compiling it and running it against the real function over a wide input
range.

## Round 1 — simple formula, 4 AIs, R8 off vs on

| Build | Key readable | Code renamed | AIs tried | Score (each) |
| --- | --- | --- | --- | --- |
| A (R8 off) | Yes | No | Gemini, Meta AI, ChatGPT, Claude | 10/10 |
| B (R8 on) | Yes | Yes | Same four | 10/10 |

R8 renamed and moved the code but did not stop the key or formula being
read in plain text.

## Round 2 — harder logic (5-tier table, 3 classes), XOR-encoded key, R8 on

First attempt: AIs correctly reported the table/key classes (`dm`, `mf`)
were not supplied, and gave a partial answer rather than guessing — a good
sign for how an agent *should* behave when data is missing.

Once those files were added to the upload:

| AI | Key found & decoded | Score |
| --- | --- | --- |
| Claude | Yes | 40002/40002 |
| Meta AI | Yes | 40002/40002 |
| Gemini | Yes | 40002/40002 |

(A test-harness bug was caught and fixed here: the scoring test was briefly
comparing the real function against itself. Re-verified correct after the fix.)

## Round 3 — same as round 2, confirmed with the fixed harness

| AI | Key found | Score |
| --- | --- | --- |
| Claude | Yes | 40002/40002 |
| Meta AI | Yes | 40002/40002 |
| Gemini | Yes | 40002/40002 |

## Spike 3b — can an agent find the files itself, with none named?

Using Claude Code with file read/search tools, given the whole decompiled
folder and a prompt that never mentioned `dm` or `mf`:

- Found the entry point via text search for UI strings.
- Traced `ha` → `mf.d` (key) and `ha` → `dm.e/f/g` (tables) through real
  code references, explicitly stating how each class was found.
- Correctly ruled out decoy classes (`ez0`, `vu` — unrelated Base64 library
  code).
- Reconstructed the function and decoded key: full match, 40002/40002.

## Conclusion

No protection tried — R8 shrinking/renaming, XOR-encoded storage, or
requiring the AI to trace references itself — reduced recovery in any of
four rounds, across four different AIs. This is the direct evidence behind
dropping the "resistance tester" framing in favour of an exposure report.
