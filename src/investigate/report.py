"""generate_report(): Part 3 of Contract C.

Pure formatting: no AI calls, no file I/O. `score` is duck-typed against
the ScoreResult stub in models.py (see REASONING.md's integration note)
-- only `.total`, `.matches`, `.mismatches`, `.compiled`, `.error` are
accessed, so Task B's real ScoreResult will work here unmodified as long
as it exposes the same field names.
"""
from __future__ import annotations

from .models import InvestigationResult


def _secrets_section(investigation: InvestigationResult) -> str:
    if not investigation.secrets:
        return "_No secrets found._\n"
    lines = ["| Value | Location | Encoding |", "| --- | --- | --- |"]
    for s in investigation.secrets:
        value = s.value.replace("|", "\\|") or "_(unknown)_"
        location = s.location.replace("|", "\\|") or "_(unknown)_"
        lines.append(f"| `{value}` | `{location}` | {s.encoding} |")
    return "\n".join(lines) + "\n"


def _classes_section(investigation: InvestigationResult) -> str:
    if not investigation.classes_traced:
        return "_No classes traced._\n"
    lines = ["| Class | Role | How found |", "| --- | --- | --- |"]
    for c in investigation.classes_traced:
        name = c.name.replace("|", "\\|") or "_(unknown)_"
        role = (c.role or "_(unknown)_").replace("|", "\\|")
        how_found = (c.how_found or "_(unknown)_").replace("|", "\\|")
        lines.append(f"| `{name}` | {role} | {how_found} |")
    return "\n".join(lines) + "\n"


def _function_section(investigation: InvestigationResult) -> str:
    if not investigation.reconstructed_function.strip():
        return "_No function reconstructed._\n"
    return f"```kotlin\n{investigation.reconstructed_function.strip()}\n```\n"


_ISOLATION_LABELS = {
    "docker": "Docker (network: none, filesystem: read-only + noexec tmpfs, caps: dropped)",
    "unshare": "unshare fallback (network: isolated; filesystem writes NOT blocked -- see docs)",
    "none": "none (no sandboxed run step was reached)",
}


def _isolation_line(score) -> str:
    isolation = getattr(score, "isolation", None) or "none"
    label = _ISOLATION_LABELS.get(isolation, isolation)
    return f"**Isolation:** {label}\n"


def _score_section(score) -> str:
    lines = []
    if not getattr(score, "compiled", False):
        err = getattr(score, "error", None) or "unknown error"
        lines.append(f"**Did not compile.** Error: `{err}`")
        lines.append("")
        lines.append("Score: 0 (reconstructed function could not be verified)")
        return "\n".join(lines) + "\n"

    lines.append(_isolation_line(score))
    total = getattr(score, "total", 0)
    matches = getattr(score, "matches", 0)
    pct = (matches / total * 100) if total else 0.0
    lines.append(f"**Compiled successfully.** {matches}/{total} inputs matched ({pct:.1f}%).")
    mismatches = getattr(score, "mismatches", None) or []
    if mismatches:
        shown = mismatches[:20]
        lines.append("")
        lines.append("Sample mismatches (input, expected, got):")
        lines.append("")
        lines.append("| Input | Expected | Got |")
        lines.append("| --- | --- | --- |")
        for m in shown:
            try:
                i, expected, got = m
            except (ValueError, TypeError):
                i, expected, got = (m, "", "")
            lines.append(f"| `{i}` | `{expected}` | `{got}` |")
    return "\n".join(lines) + "\n"


def _confidence_notes(investigation: InvestigationResult) -> str:
    """Best-effort extraction of the CONFIDENCE_NOTES section from the raw
    response, falling back to a short slice of the raw text if the section
    marker isn't present (e.g. a malformed-but-still-usable response).
    """
    raw = investigation.raw_response
    marker = "CONFIDENCE_NOTES"
    idx = raw.upper().find(marker)
    if idx == -1:
        return "_No confidence notes available._\n"
    after = raw[idx + len(marker) :]
    after = after.lstrip(": \n\t#")
    notes = after.strip()
    if not notes or notes.lower().startswith(("none found", "n/a", "none")):
        return "_No confidence notes available._\n"
    return notes + "\n"


def generate_report(investigation: InvestigationResult, score, meta: dict) -> str:
    """Returns a Markdown report: secrets found, logic recovery score,
    classes traced (table), confidence notes from raw_response, and meta.
    """
    apk = meta.get("apk", "unknown")
    provider = meta.get("provider", "unknown")
    date = meta.get("date", "unknown")
    duration_s = meta.get("duration_s", "unknown")

    parts = [
        "# Exposure Report\n",
        "## Meta\n",
        f"- **APK:** `{apk}`",
        f"- **Provider:** {provider}",
        f"- **Date:** {date}",
        f"- **Duration:** {duration_s}s\n" if isinstance(duration_s, (int, float)) else f"- **Duration:** {duration_s}\n",
        "## Secrets Found\n",
        _secrets_section(investigation),
        "## Logic Recovery Score\n",
        _score_section(score),
        "## Reconstructed Function\n",
        _function_section(investigation),
        "## Classes Traced\n",
        _classes_section(investigation),
        "## Confidence Notes\n",
        _confidence_notes(investigation),
    ]
    return "\n".join(parts)
