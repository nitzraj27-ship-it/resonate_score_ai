"""Parses a provider's raw free-form text answer into InvestigationResult.

See REASONING.md -> "Parsing strategy" for the full design rationale.
"""
from __future__ import annotations

import re

from .models import InvestigationError, InvestigationResult, Secret, TracedClass

_SECTION_NAMES = ["SECRETS", "RECONSTRUCTED_FUNCTION", "CLASSES_TRACED", "CONFIDENCE_NOTES"]

# Matches a header line like "## SECRETS", "# Secrets", "SECRETS:", tolerant
# of leading '#'s, case, and trailing colon/whitespace.
_HEADER_RE = re.compile(
    r"^[ \t]*#{0,3}[ \t]*(" + "|".join(_SECTION_NAMES) + r")[ \t]*:?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

_NONE_FOUND_RE = re.compile(r"^\s*(none found|n/a|none|nothing found)\.?\s*$", re.IGNORECASE)

_CODE_FENCE_RE = re.compile(r"```(?:kotlin)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _split_sections(text: str) -> dict:
    """Returns {SECTION_NAME: section_body_text} for whichever headers were
    found. Sections not present in the text are simply absent from the
    dict (callers treat missing == "nothing found").
    """
    matches = list(_HEADER_RE.finditer(text))
    sections: dict[str, str] = {}
    for i, m in enumerate(matches):
        name = m.group(1).upper()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sections[name] = text[start:end].strip()
    return sections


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
    results = []
    for raw_line in section_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^[-*]\s*", "", line)
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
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
    # No fenced block -- fall back to the raw section text, since some
    # models may not wrap it in a code fence despite instructions.
    return section_text.strip()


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
        raise InvestigationError(
            "Could not find any expected section headers "
            f"({', '.join(_SECTION_NAMES)}) in provider response; "
            "response may be malformed or the provider may have failed."
        )

    secrets = _parse_secrets(sections.get("SECRETS", ""))
    reconstructed_function = _parse_function(sections.get("RECONSTRUCTED_FUNCTION", ""))
    classes_traced = _parse_classes(sections.get("CLASSES_TRACED", ""))

    return InvestigationResult(
        secrets=secrets,
        reconstructed_function=reconstructed_function,
        classes_traced=classes_traced,
        raw_response=raw_response,
    )
