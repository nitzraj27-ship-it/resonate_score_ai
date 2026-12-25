import pytest

from investigate.investigate import investigate
from investigate.models import InvestigationError
from investigate.providers import MockProvider, ProviderError

from .conftest import load_fixture


def test_investigate_happy_path():
    raw = load_fixture("happy_path.txt")
    provider = MockProvider(response=raw)
    result = investigate("/some/source/dir", "find secrets", provider)

    assert len(result.secrets) == 2
    assert len(result.classes_traced) == 3
    assert "fun calculatePrice" in result.reconstructed_function
    # Provider was actually called with the given args.
    assert provider.calls == [("/some/source/dir", "find secrets")]


def test_investigate_nothing_found_does_not_raise():
    raw = load_fixture("nothing_found.txt")
    provider = MockProvider(response=raw)
    result = investigate("/dir", "prompt", provider)
    assert result.secrets == []
    assert result.classes_traced == []
    assert result.reconstructed_function == ""


def test_investigate_malformed_raises_investigation_error():
    raw = load_fixture("malformed.txt")
    provider = MockProvider(response=raw)
    with pytest.raises(InvestigationError):
        investigate("/dir", "prompt", provider)


def test_investigate_wraps_provider_error():
    provider = MockProvider(to_raise=ProviderError("CLI not installed"))
    with pytest.raises(InvestigationError):
        investigate("/dir", "prompt", provider)
