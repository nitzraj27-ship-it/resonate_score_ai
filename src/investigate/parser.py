"""Parses a provider's raw free-form text answer into InvestigationResult.

See REASONING.md -> "Parsing strategy" for the full design rationale.
"""
from __future__ import annotations

import re

from .models import InvestigationError, InvestigationResult, Secret, TracedClass

_SECTION_NAMES = ["SECRETS", "RECONSTRUCTED_FUNCTION", "CLASSES_TRACED", "CONFIDENCE_NOTES"]

# Matches a header line like "## SECRETS", "# Secrets", "SECRETS:", tolerant
# of leading '#'s, case, and trailing colon/whitespace. Also tolerates:
# up to 6 '#'s (the real ATX max, not just 0-3), an optional leading '>'
# (blockquote-prefixed heading), an optional trailing run of '#'s (closed
# ATX heading, e.g. "## SECRETS ##"), and a trailing '.' as an alternative
# to ':'. An independent review swept plausible model-formatting variants
# and found several of these (a 4th-level heading, a blockquote prefix, a
# closed heading, trailing-period-instead-of-colon) were previously
# invisible as headers -- the section silently vanished into unparsed
# prose with no error, which for RECONSTRUCTED_FUNCTION/SECRETS means a
# genuine finding disappears from the report entirely. Deliberately NOT
# widened to tolerate bullet/numbered-list-wrapped headers (e.g. "- ##
# SECRETS" or "1. SECRETS") -- that was considered and rejected as too
# permissive, risking false-positive header detection inside ordinary
# prose that happens to start a line with a list marker.
_HEADER_RE = re.compile(
    r"^[ \t]*>?[ \t]*#{0,6}[ \t]*(" + "|".join(_SECTION_NAMES) + r")[ \t]*#{0,6}[ \t]*[:.]?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

_NONE_FOUND_RE = re.compile(r"^\s*(none found|n/a|none|nothing found)\.?\s*$", re.IGNORECASE)

# How much of a response that failed to parse to echo back in the raised
# error, so a "no headers found" failure is actually debuggable instead of
# a dead end. Matches the convention already used for jadx's stdout/stderr
# in decompile_filter/core.py's _MAX_ERROR_OUTPUT_CHARS.
_MAX_UNPARSEABLE_RESPONSE_CHARS = 4000

# Greedy (.*), not lazy (.*?): matches to the LAST closing fence in the
# section, not the first. An independent security review found the
# original lazy version silently truncated the reconstructed function the
# moment its body legitimately contained any triple-backtick of its own
# (e.g. a Kotlin raw string documenting a markdown code sample) -- the
# lazy match stopped at that inner fence, producing a broken code
# fragment with no error, which then looked like "the AI failed to
# reconstruct the logic" in the report when the real cause was this
# parsing bug. Greedy matching to the last fence handles the common case
# correctly, since the model is instructed to close the block with a
# single final fence.
_CODE_FENCE_RE = re.compile(r"```(?:kotlin)?\s*\n(.*)```", re.DOTALL | re.IGNORECASE)

# Strips a leading fence marker from a fallback (unclosed-fence) section
# body, so it doesn't still look like the start of a code fence once
# report.py wraps it in its own ```kotlin ... ``` block.
_LEADING_FENCE_MARKER_RE = re.compile(r"^```[a-zA-Z]*[ \t]*\n?")


def _split_sections(text: str) -> dict:
    """Returns {SECTION_NAME: [body_text, ...]} -- a list per section,
    because a confused/malformed response can repeat the same header more
    than once, and every occurrence is preserved here. An earlier version
    returned a single body per name (last occurrence silently overwriting
    any earlier one); an independent security review found this could
    make a genuinely-found secret vanish without a trace if the model's
    response repeated "## SECRETS" later (e.g. second-guessing itself).
    Callers decide how to recombine multiple occurrences per section (see
    _merge_list_section / _merge_scalar_section below). Sections not
    present in the text are simply absent from the dict.
    """
    matches = list(_HEADER_RE.finditer(text))
    sections: dict[str, list[str]] = {}
    for i, m in enumerate(matches):
        name = m.group(1).upper()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sections.setdefault(name, []).append(text[start:end].strip())
    return sections


def _merge_list_section(bodies: list[str]) -> str:
    """For list-shaped sections (SECRETS, CLASSES_TRACED): concatenate
    every substantive occurrence instead of keeping only the last, so a
    bullet reported in one occurrence isn't silently lost if a later
    occurrence of the same header says "None found" or lists something
    else. If every occurrence is empty/"None found", returns the last one
    (so downstream code sees a normal "nothing found" case, not an
    arbitrary earlier duplicate).
    """
    if not bodies:
        return ""
    substantive = [b for b in bodies if not _is_empty(b)]
    if not substantive:
        return bodies[-1]
    return "\n".join(substantive)


def _merge_scalar_section(bodies: list[str]) -> str:
    """For singular sections (RECONSTRUCTED_FUNCTION, CONFIDENCE_NOTES):
    concatenating doesn't make sense (e.g. two code blocks), so this
    prefers the LAST substantive occurrence, falling back to the first
    occurrence if every one of them is empty/"None found".

    Last, not first: an independent review found that preferring the
    first occurrence lets an earlier "decoy" section -- text in the AI's
    own narrative crafted (by adversarial app content under investigation,
    exactly this project's own threat model) to resemble this section's
    header -- silently beat the model's real, final, properly-labeled
    answer, even when the model correctly identified the decoy as fake and
    went on to produce the genuine answer afterward, exactly as the prompt
    instructs. The model is always told to give its authoritative answer
    last, so the last occurrence is both the most recent and the most
    trustworthy one, not the first.
    """
    if not bodies:
        return ""
    for b in reversed(bodies):
        if not _is_empty(b):
            return b
    return bodies[0]


def _is_empty(section_text: str) -> bool:
    if not section_text.strip():
        return True
    lines = [l for l in section_text.splitlines() if l.strip()]
    return len(lines) == 1 and bool(_NONE_FOUND_RE.match(lines[0]))


def _parse_kv_bullets(section_text: str, keys: tuple[str, ...]) -> list[dict]:
    """Parses lines of the form '- key: val | key2: val2 | ...' tolerant of
    missing keys, extra whitespace, and different orderings.
    """
    if _is_empty(section_text):
        return []
    # Split only on a '|' that's followed by one of the recognized keys and
    # a ':' -- not on every bare '|'. An independent review found a secret
    # value legitimately containing '|' (e.g. a pipe-delimited byte-list
    # key like "51|4a|2c|19", an equally plausible model formatting choice
    # since the prompt never specifies the sub-delimiter) used to be
    # silently truncated at the first '|': the unconditional split produced
    # fragments with no ':' in them, which were then silently dropped
    # (nothing to the user said "value" was cut short), corrupting the one
    # thing this tool's whole job is to report faithfully. The lookahead
    # below only treats '|' as a field separator when what follows it
    # actually looks like the start of the next key, so a '|' inside a
    # value is left alone.
    _split_re = re.compile(
        r"\|(?=\s*(?:" + "|".join(re.escape(k) for k in keys) + r")\s*:)"
    )
    results = []
    for raw_line in section_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^[-*]\s*", "", line)
        if not line:
            continue
        parts = [p.strip() for p in _split_re.split(line)]
        entry = {k: "" for k in keys}
        for part in parts:
            if ":" not in part:
                continue
            k, _, v = part.partition(":")
            k = k.strip().lower()
            v = v.strip()
            if k in entry:
                entry[k] = v
        # Skip lines that matched none of the expected keys at all (likely
        # prose, not a data bullet).
        if any(entry.values()):
            results.append(entry)
    return results


_VALID_ENCODINGS = {"plaintext", "xor", "base64", "unknown"}


def _normalize_encoding(value: str) -> str:
    v = value.strip().lower()
    return v if v in _VALID_ENCODINGS else "unknown"


def _parse_secrets(section_text: str) -> list[Secret]:
    entries = _parse_kv_bullets(section_text, ("value", "location", "encoding"))
    return [
        Secret(
            value=e["value"],
            location=e["location"] or "unknown",
            encoding=_normalize_encoding(e["encoding"]) if e["encoding"] else "unknown",
        )
        for e in entries
    ]


def _parse_classes(section_text: str) -> list[TracedClass]:
    entries = _parse_kv_bullets(section_text, ("name", "role", "how_found"))
    return [
        TracedClass(
            name=e["name"] or "unknown",
            role=e["role"],
            how_found=e["how_found"],
        )
        for e in entries
    ]


def _parse_function(section_text: str) -> str:
    if _is_empty(section_text):
        return ""
    fence_match = _CODE_FENCE_RE.search(section_text)
    if fence_match:
        return fence_match.group(1).strip()
    # No complete fenced block -- fall back to the raw section text,
    # since some models may not wrap it in a code fence despite
    # instructions, or the response may have been cut off (e.g. a
    # max-tokens boundary) before the closing fence. Strip a leading
    # fence marker if one is present, so the fallback doesn't still look
    # like the start of a fence once report.py wraps it in its own.
    text = section_text.strip()
    text = _LEADING_FENCE_MARKER_RE.sub("", text, count=1)
    return text.strip()


def parse_investigation_response(raw_response: str) -> InvestigationResult:
    """Parses raw provider text into InvestigationResult.

    Raises InvestigationError only when none of the expected section
    headers can be found anywhere in the text -- i.e. there is no
    structure at all to parse. Missing individual fields / "nothing
    found" sections are handled gracefully and do not raise.
    """
    if not raw_response or not raw_response.strip():
        raise InvestigationError("Empty response from provider; nothing to parse.")

    sections = _split_sections(raw_response)
    if not sections:
        # Found live: this error previously gave zero insight into what
        # was actually received, making a real parse failure a dead end to
        # debug -- the raw response went nowhere once this raised. Not a
        # new leak: this is the AI's own exploration of the user's already
        # -own decompiled source, not a host secret, and surfacing it is
        # exactly the kind of transparency this tool's "honest exposure
        # report" principle calls for.
        snippet = raw_response[:_MAX_UNPARSEABLE_RESPONSE_CHARS]
        raise InvestigationError(
            "Could not find any expected section headers "
            f"({', '.join(_SECTION_NAMES)}) in provider response; "
            "response may be malformed or the provider may have failed.\n"
            f"--- first {len(snippet)} chars of the raw response ---\n{snippet}"
        )

    secrets_text = _merge_list_section(sections.get("SECRETS", []))
    function_text = _merge_scalar_section(sections.get("RECONSTRUCTED_FUNCTION", []))
    classes_text = _merge_list_section(sections.get("CLASSES_TRACED", []))
    confidence_text = _merge_scalar_section(sections.get("CONFIDENCE_NOTES", []))

    secrets = _parse_secrets(secrets_text)
    reconstructed_function = _parse_function(function_text)
    classes_traced = _parse_classes(classes_text)
    confidence_notes = "" if _is_empty(confidence_text) else confidence_text.strip()

    return InvestigationResult(
        secrets=secrets,
        reconstructed_function=reconstructed_function,
        classes_traced=classes_traced,
        raw_response=raw_response,
        confidence_notes=confidence_notes,
    )
