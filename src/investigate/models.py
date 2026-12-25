"""Data shapes for Contract C (investigate) and a local stub of Task B's
ScoreResult, used only so this package's code/tests are self-contained.

See REASONING.md -> "ScoreResult stub (integration note for Task B)".
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TracedClass:
    name: str
    role: str
    how_found: str  # e.g. "referenced from ha as mf.d", "text search"


@dataclass
class Secret:
    value: str
    location: str  # file:line
    encoding: str  # "plaintext" | "xor" | "base64" | "unknown"


@dataclass
class InvestigationResult:
    secrets: list[Secret]
    reconstructed_function: str  # Kotlin source, one function
    classes_traced: list[TracedClass]
    raw_response: str  # full agent output, for the report/debug
    # Parsed CONFIDENCE_NOTES section (added after an independent review
    # found report.py was instead doing its own unanchored substring
    # search over the whole raw_response, which could lock onto the
    # wrong occurrence of the text "CONFIDENCE_NOTES" -- e.g. if the
    # model's own free-form exploration narrative happened to mention
    # that string before the real structured sections -- and dump
    # everything after it, including the other sections' raw markup,
    # into this field. Parsing it once here, the same way every other
    # section is parsed, removes that whole class of bug. Defaulted so
    # existing positional/keyword construction elsewhere is unaffected.
    confidence_notes: str = ""


class InvestigationError(Exception):
    """Raised when provider output can't be parsed into InvestigationResult."""


@dataclass
class ScoreResult:
    """Local stand-in for Task B's ScoreResult.

    Field names match docs/02_contracts.md exactly so that generate_report
    can be written against the real shape without waiting for Task B to
    land. Do NOT treat this as the canonical definition -- Task B owns
    that. This exists only so Task C's code and tests don't block on
    Task B's module being importable.
    """

    total: int
    matches: int
    mismatches: list[tuple] = field(default_factory=list)
    compiled: bool = False
    error: str | None = None
