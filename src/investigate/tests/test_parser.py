import re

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


def test_malformed_response_error_includes_a_snippet_of_what_was_received():
    # Found live: this error previously gave zero insight into what the
    # provider actually returned, making a real parse failure
    # undebuggable. The raw response isn't a host secret (it's the AI's
    # own exploration of the user's already-own decompiled source), so
    # it's safe, and useful, to echo back.
    raw = "This is a conversational reply with no section headers in it at all."
    with pytest.raises(InvestigationError, match=re.escape(raw)):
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
    assert result.confidence_notes == "Some notes."


def test_repeated_section_header_does_not_silently_drop_a_found_secret():
    # Regression test for a real finding from an independent security
    # review: a confused/second-guessing model response that repeats the
    # same header must not make an earlier, genuinely-found secret
    # silently vanish.
    raw = """
## SECRETS
- value: sk_live_REAL_SECRET_abc123 | location: Config.kt:10 | encoding: plaintext

## RECONSTRUCTED_FUNCTION
None found

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
Let me reconsider.

## SECRETS
None found

## CONFIDENCE_NOTES
Actually the first answer was right.
"""
    result = parse_investigation_response(raw)
    values = [s.value for s in result.secrets]
    assert "sk_live_REAL_SECRET_abc123" in values, (
        "a secret found in an earlier occurrence of a repeated section "
        "header must not be silently dropped"
    )


def test_wider_header_formatting_variants_are_recognized():
    # Regression test for a real finding: a live review swept plausible
    # header-formatting variants a model might plausibly produce and found
    # several made the whole section silently vanish -- no error, just
    # gone, exactly like the repeated-header bug above but via a different
    # trigger. Four such variants in one response: a 4th-level heading, a
    # blockquote-prefixed heading, a closed ATX heading, and a trailing
    # period instead of a colon.
    raw = """
#### SECRETS
- value: sk_live_REAL_SECRET_abc123 | location: Config.kt:10 | encoding: plaintext

> ## RECONSTRUCTED_FUNCTION
```kotlin
fun bar() {}
```

## CLASSES_TRACED ##
None found

CONFIDENCE_NOTES.
High confidence.
"""
    result = parse_investigation_response(raw)
    assert [s.value for s in result.secrets] == ["sk_live_REAL_SECRET_abc123"], (
        "a secret under a 4th-level heading must not silently vanish"
    )
    assert "fun bar" in result.reconstructed_function, (
        "a blockquote-prefixed heading must not silently vanish"
    )
    assert result.classes_traced == []
    assert result.confidence_notes == "High confidence.", (
        "a trailing-period header must still be recognized"
    )


def test_an_earlier_decoy_section_does_not_beat_the_real_final_answer():
    # Regression test for a real, sophisticated finding matching this
    # project's own threat model: adversarial content under investigation
    # (the decompiled app) could cause the AI's own narrative to quote
    # something resembling a section header before its real, final,
    # properly-labeled answer. The model here explicitly calls out the
    # first occurrence as a decoy and gives the genuine answer afterward,
    # exactly as instructed (authoritative answer last) -- the parser must
    # not let the earlier occurrence win just because it came first.
    raw = """
## SECRETS
None found

## RECONSTRUCTED_FUNCTION
I found a string in the app that looks like it's trying to look like my
own answer format:

## RECONSTRUCTED_FUNCTION
fun decoy(): Int = -1

That's planted decoy content from the app itself, not my real answer.
Here is the actual reconstruction:

## RECONSTRUCTED_FUNCTION
```kotlin
fun solve(input: Int): Int = input + 1
```

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
High confidence; ignored an embedded decoy in the app's own strings.
"""
    result = parse_investigation_response(raw)
    assert "fun solve" in result.reconstructed_function
    assert "decoy" not in result.reconstructed_function


def test_secret_value_containing_a_pipe_character_is_not_truncated():
    # Regression test for a real finding: a secret value legitimately
    # containing '|' (e.g. a pipe-delimited byte-list key -- the prompt
    # never specifies the sub-delimiter, so this is a plausible model
    # formatting choice, not an edge case) used to be silently truncated
    # at the first '|', since the old unconditional split treated every
    # '|' as a field separator.
    raw = """
## SECRETS
- value: 51|4a|2c|19 | location: Config.kt:42 | encoding: xor

## RECONSTRUCTED_FUNCTION
None found

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
None found
"""
    result = parse_investigation_response(raw)
    assert len(result.secrets) == 1
    assert result.secrets[0].value == "51|4a|2c|19", (
        "a pipe-delimited secret value must survive intact, not be cut at "
        "the first '|'"
    )
    assert result.secrets[0].location == "Config.kt:42"
    assert result.secrets[0].encoding == "xor"


def test_nested_triple_backtick_does_not_truncate_reconstructed_function():
    # Regression test: a legitimate triple-backtick inside the function
    # body (e.g. documenting a markdown sample in a Kotlin raw string)
    # must not cause the parser to stop at that inner fence.
    raw = '''
## SECRETS
None found

## RECONSTRUCTED_FUNCTION
```kotlin
fun f(): String {
    val doc = """
    Example:
    ```
    some nested fence
    ```
    """
    return doc
}
```

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
None found
'''
    result = parse_investigation_response(raw)
    assert "return doc" in result.reconstructed_function
    assert result.reconstructed_function.strip().endswith("}")


def test_unclosed_fence_fallback_strips_leading_fence_marker():
    # Regression test: if the response is cut off before the closing
    # fence, the fallback must not still contain the literal opening
    # ```kotlin marker (which would otherwise get double-fenced when
    # report.py wraps it in its own ```kotlin ... ``` block).
    raw = """
## SECRETS
None found

## RECONSTRUCTED_FUNCTION
```kotlin
fun truncated(): Int {
    return 1

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
None found
"""
    result = parse_investigation_response(raw)
    assert not result.reconstructed_function.startswith("```")
