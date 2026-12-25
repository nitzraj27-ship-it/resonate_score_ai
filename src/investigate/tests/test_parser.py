import pytest

from investigate.models import InvestigationError
from investigate.parser import parse_investigation_response

from .conftest import load_fixture


def test_happy_path_parses_fully():
    raw = load_fixture("happy_path.txt")
    result = parse_investigation_response(raw)

    assert len(result.secrets) == 2
    assert result.secrets[0].value == "51,4a,2c,19"
    assert result.secrets[0].location == "Mf.kt:42"
    assert result.secrets[0].encoding == "xor"
    assert result.secrets[1].encoding == "base64"

    assert "fun calculatePrice" in result.reconstructed_function
    assert "decodeXorKey" in result.reconstructed_function

    names = {c.name for c in result.classes_traced}
    assert names == {"Ha", "Mf", "Dm"}
    ha = next(c for c in result.classes_traced if c.name == "Ha")
    assert "MainActivity" in ha.how_found

    assert result.raw_response == raw


def test_nothing_found_parses_gracefully():
    raw = load_fixture("nothing_found.txt")
    result = parse_investigation_response(raw)

    assert result.secrets == []
    assert result.reconstructed_function == ""
    assert result.classes_traced == []
    assert result.raw_response == raw


def test_partial_response_fills_in_what_it_can():
    raw = load_fixture("partial.txt")
    result = parse_investigation_response(raw)

    assert len(result.secrets) == 1
    secret = result.secrets[0]
    assert secret.value == "51,4a,2c,19"
    # location wasn't given -- parser should not crash, should default
    assert secret.location == "unknown"
    assert secret.encoding == "xor"

    assert result.reconstructed_function == ""

    assert len(result.classes_traced) == 2
    ha = next(c for c in result.classes_traced if c.name == "Ha")
    assert ha.how_found == 'text search for "price"'
    mf = next(c for c in result.classes_traced if c.name == "Mf")
    assert mf.role == "likely holds the key"


def test_malformed_response_raises_investigation_error():
    raw = load_fixture("malformed.txt")
    with pytest.raises(InvestigationError):
        parse_investigation_response(raw)


def test_empty_response_raises_investigation_error():
    with pytest.raises(InvestigationError):
        parse_investigation_response("")
    with pytest.raises(InvestigationError):
        parse_investigation_response("   \n  ")


def test_unrecognized_encoding_normalizes_to_unknown():
    raw = """
## SECRETS
- value: abcd | location: X.kt:1 | encoding: rot13

## RECONSTRUCTED_FUNCTION
None found

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
None found
"""
    result = parse_investigation_response(raw)
    assert result.secrets[0].encoding == "unknown"


def test_function_without_code_fence_falls_back_to_raw_text():
    raw = """
## SECRETS
None found

## RECONSTRUCTED_FUNCTION
fun foo(): Int = 42

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
None found
"""
    result = parse_investigation_response(raw)
    assert "fun foo(): Int = 42" in result.reconstructed_function


def test_header_variants_are_tolerated():
    raw = """
SECRETS:
- value: x | location: y | encoding: base64

# RECONSTRUCTED_FUNCTION
```kotlin
fun bar() {}
```

CLASSES_TRACED:
None found

CONFIDENCE_NOTES:
Some notes.
"""
    result = parse_investigation_response(raw)
    assert result.secrets[0].value == "x"
    assert "fun bar" in result.reconstructed_function
    assert result.classes_traced == []
