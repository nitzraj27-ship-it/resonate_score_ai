# Standing rules for agentic work on this repo

These apply to Claude and to every subagent working on any task in this
repo — no exceptions for a change that looks small or obvious.

## reason-before-access

Before any tool call that reads, writes, edits, or runs something
against a file in this repo, say, in plain terms, before making the call:

1. **Which file(s)** are about to be touched.
2. **What** is about to be done to them, and **why**.
3. **What it could affect** in the existing flow — callers, tests, docs,
   downstream behavior, anything that depends on the current contents.

Only after that reasoning is stated does the actual access happen.

This is not a one-time note for a single fix; it is a standing rule for
the whole project's workflow, until the repo owner says otherwise.
