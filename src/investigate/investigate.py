"""investigate(): Part 2 of Contract C."""
from __future__ import annotations

from .models import InvestigationError, InvestigationResult
from .parser import parse_investigation_response
from .providers import AttackerProvider, ProviderError


def investigate(source_dir: str, prompt: str, provider: AttackerProvider) -> InvestigationResult:
    """Calls provider.run(source_dir, prompt). Parses the raw text answer
    into the structured InvestigationResult shape. Raises
    InvestigationError if the response can't be parsed into this shape.
    """
    try:
        raw_response = provider.run(source_dir, prompt)
    except ProviderError as exc:
        raise InvestigationError(f"Provider failed to run: {exc}") from exc

    return parse_investigation_response(raw_response)
