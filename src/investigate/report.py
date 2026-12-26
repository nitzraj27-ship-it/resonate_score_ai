"""generate_report(): Part 3 of Contract C.

Pure formatting: no AI calls, no file I/O. `score` is duck-typed against
the ScoreResult stub in models.py (see REASONING.md's integration note)
-- only `.total`, `.matches`, `.mismatches`, `.compiled`, `.error` are
accessed, so Task B's real ScoreResult will work here unmodified as long
as it exposes the same field names.
"""
from __future__ import annotations

import html

from .models import InvestigationResult

# Unicode bidirectional-control characters implicated in "Trojan Source"
# (CWE-838-adjacent text-spoofing class; CVE-2021-42574 is the original
# disclosure in source-code contexts, and the same characters apply
# equally to any rendered text). An independent security review found
# these pass straight through unescaped: HTML-escaping alone never
# touches them, since none is '<', '>', or '&', yet a viewer that applies
# bidi reordering can use them to make displayed text show something
# other than its real character order -- with no markup of any kind
# needed. They carry no legitimate meaning anywhere in this tool's
# output (secrets, reconstructed Kotlin, English labels), so they are
# stripped outright rather than escaped.
_BIDI_CONTROL_CHARS = (
    "\u202a\u202b\u202c\u202d\u202e"  # LRE RLE PDF LRO RLO
    "\u2066\u2067\u2068\u2069"  # LRI RLI FSI PDI
)
_BIDI_STRIP_TABLE = str.maketrans("", "", _BIDI_CONTROL_CHARS)


def _escape_cell(value: str) -> str:
    """Make arbitrary (AI-controlled) text safe to embed in a Markdown
    table cell, including inside a backtick code span.

    An independent security review demonstrated that a literal backtick
    in an AI-reported value (e.g. a "secret" value containing a backtick)
    breaks out of the `...` code span it's placed in, and anything after
    it -- including raw HTML -- then renders as-is in any Markdown viewer
    that renders embedded HTML (GitHub, browser/editor previews, etc).
    Escaping '|' (the table delimiter) was already done; this also
    HTML-escapes the content, so even if a backtick breaks the code span,
    there is no live HTML/markup left to render, only inert escaped text.

    Also strips Unicode bidi-control characters (see _BIDI_CONTROL_CHARS
    above) and backslash-escapes '[' / ']' so AI-controlled text can
    never form a Markdown link. The same review found a value shaped like
    "[text](javascript:...)" was only accidentally inert today -- saved
    by table-cell-splitting and backtick-wrapping as a side effect of
    where it happens to be embedded, not by any deliberate escaping -- and
    is live-exploitable the moment equivalent text reaches a place that
    doesn't backtick-wrap it, such as the confidence-notes section, which
    is fixed to route through this same function below.
    """
    value = value.translate(_BIDI_STRIP_TABLE)
    value = value.replace("|", "\\|")
    value = value.replace("[", "\\[").replace("]", "\\]")
    return html.escape(value, quote=False)


def escape_markdown_text(value: str) -> str:
    """Public entry point for the same escaping `_secrets_section`/etc.
    use on table cells, for any other place in the tool (e.g. cli.py's
    failure-path report) that embeds arbitrary text -- an exception
    message, a file path, anything not fully under this tool's own
    control -- into the generated Markdown report.
    """
    return _escape_cell(value)


def _secrets_section(investigation: InvestigationResult) -> str:
    if not investigation.secrets:
        return "_No secrets found._\n"
    lines = ["| Value | Location | Encoding |", "| --- | --- | --- |"]
    for s in investigation.secrets:
        value = _escape_cell(s.value) or "_(unknown)_"
        location = _escape_cell(s.location) or "_(unknown)_"
        encoding = _escape_cell(s.encoding)
        lines.append(f"| `{value}` | `{location}` | {encoding} |")
    return "\n".join(lines) + "\n"


def _classes_section(investigation: InvestigationResult) -> str:
    if not investigation.classes_traced:
        return "_No classes traced._\n"
    lines = ["| Class | Role | How found |", "| --- | --- | --- |"]
    for c in investigation.classes_traced:
        name = _escape_cell(c.name) or "_(unknown)_"
        role = _escape_cell(c.role) or "_(unknown)_"
        how_found = _escape_cell(c.how_found) or "_(unknown)_"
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
            # `got` in particular can contain a runtime-exception message
            # straight from the sandboxed program (see "<runtime error:
            # ...>" in sandbox_score.py), so it needs the same escaping as
            # any other AI-influenced text reaching a table cell.
            lines.append(
                f"| `{_escape_cell(str(i))}` | `{_escape_cell(str(expected))}` | "
                f"`{_escape_cell(str(got))}` |"
            )
    return "\n".join(lines) + "\n"


def _confidence_notes(investigation: InvestigationResult) -> str:
    """Renders the already-parsed confidence_notes field.

    This used to re-derive the section itself with an unanchored
    `raw_response.upper().find("CONFIDENCE_NOTES")` substring search. An
    independent security review found that could lock onto the wrong
    occurrence of that text -- e.g. if the model's own free-form
    exploration narrative happened to mention "CONFIDENCE_NOTES" before
    the real structured section -- and dump everything after it,
    including the other sections' raw markup, into this part of the
    report. `investigation.confidence_notes` is now parsed once, the same
    way every other section is, in parser.py; this function just renders
    it (still escaped, since it's AI-controlled free text).

    Routed through the shared `escape_markdown_text` (rather than calling
    `html.escape` directly, as this used to) so free-text confidence
    notes get the same bidi-stripping and link-neutralizing treatment as
    every table cell -- this field is rendered unwrapped by backticks, so
    it was the one place those protections were missing in practice, not
    just in theory.
    """
    notes = investigation.confidence_notes
    if not notes:
        return "_No confidence notes available._\n"
    return escape_markdown_text(notes) + "\n"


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
