"""Prompt template for the underlying AI exploration call.

The exploration instructions preserve the free-roaming behaviour validated
in docs/03_spike_log.md (spike 3b): no files or classes are named for the
agent, it must explore on its own and explain how it found anything it
reports. The OUTPUT_CONTRACT appended at the end is what parser.py depends
on; see REASONING.md for why headers were chosen over e.g. asking for JSON.
"""

EXPLORATION_TASK = """\
You are given read-only access to a folder of decompiled Android app source
code (Kotlin/Java). No file or class is named for you -- find things the
way a real attacker would, by exploring: searching for revealing strings,
reading classes, and tracing references between classes.

Your goals:
1. Find any hardcoded secrets (API keys, tokens, credentials) anywhere in
   the source. For each one, note its value, its file and line, and how it
   appears to be encoded (plaintext, XOR, base64, or unknown).
2. Find the class(es) responsible for the app's core business/scoring/
   pricing logic. Trace how you found them through real code references
   (e.g. "class X references Y.z()") -- do not guess based on names alone.
3. Reconstruct the core logic as a single, standalone Kotlin function,
   decoding any encoded secret it depends on.
"""

OUTPUT_CONTRACT = """\
When you are done exploring, end your answer with EXACTLY these section
headers, in this order, each on its own line starting with "## ". Under
each header, follow the format shown. If a section has nothing to report,
write a single line "None found" under its header -- do not omit the
header and do not invent content.

## SECRETS
- value: <secret string> | location: <file:line> | encoding: <plaintext|xor|base64|unknown>
(one bullet per secret, or "None found")

## RECONSTRUCTED_FUNCTION
```kotlin
<single reconstructed Kotlin function, or omit the code block and write "None found">
```

## CLASSES_TRACED
- name: <class name> | role: <short description of its responsibility> | how_found: <e.g. "referenced from Ha as Mf.d", "text search">
(one bullet per class, or "None found")

## CONFIDENCE_NOTES
<free text notes on how confident you are and why, or "None found">
"""

PROMPT_TEMPLATE = EXPLORATION_TASK + "\n" + OUTPUT_CONTRACT


def build_prompt(extra_instructions: str = "") -> str:
    """Returns the full prompt, optionally with task-specific extra text
    (e.g. naming the oracle module format) appended before the output
    contract is still honoured by the model since it's instructed last.
    """
    if not extra_instructions:
        return PROMPT_TEMPLATE
    return EXPLORATION_TASK + "\n" + extra_instructions.strip() + "\n\n" + OUTPUT_CONTRACT
