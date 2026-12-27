from investigate.models import InvestigationResult, ScoreResult, Secret, TracedClass
from investigate.parser import parse_investigation_response
from investigate.report import generate_report


def _sample_investigation(raw_response="## CONFIDENCE_NOTES\nSeems solid.\n", confidence_notes="Seems solid."):
    # confidence_notes is parsed separately from raw_response by
    # parser.py (see models.py's field docstring for why) -- tests that
    # construct InvestigationResult directly, bypassing the parser, must
    # set it explicitly rather than relying on report.py to re-derive it
    # from raw_response, which it no longer does.
    return InvestigationResult(
        secrets=[Secret(value="51,4a,2c,19", location="Mf.kt:42", encoding="xor")],
        reconstructed_function="fun calculatePrice(): Double = 1.0",
        classes_traced=[TracedClass(name="Ha", role="entry point", how_found="text search")],
        raw_response=raw_response,
        confidence_notes=confidence_notes,
    )


def test_generate_report_happy_path_contains_all_sections():
    investigation = _sample_investigation()
    score = ScoreResult(total=100, matches=100, mismatches=[], compiled=True, error=None)
    meta = {"apk": "app-release.apk", "provider": "claude-code", "date": "2026-12-25", "duration_s": 12.5}

    report = generate_report(investigation, score, meta)

    assert "# Exposure Report" in report
    assert "app-release.apk" in report
    assert "claude-code" in report
    assert "2026-12-25" in report
    assert "12.5" in report
    assert "51,4a,2c,19" in report
    assert "Mf.kt:42" in report
    assert "xor" in report
    assert "100/100" in report
    assert "fun calculatePrice" in report
    assert "Ha" in report
    assert "entry point" in report
    assert "Seems solid." in report


def test_generate_report_handles_no_secrets_no_classes():
    investigation = InvestigationResult(
        secrets=[],
        reconstructed_function="",
        classes_traced=[],
        raw_response="## CONFIDENCE_NOTES\nNone found\n",
    )
    score = ScoreResult(total=0, matches=0, mismatches=[], compiled=False, error="syntax error")
    meta = {"apk": "x.apk", "provider": "mock", "date": "today", "duration_s": 1.0}

    report = generate_report(investigation, score, meta)

    assert "No secrets found" in report
    assert "No classes traced" in report
    assert "No function reconstructed" in report
    assert "Did not compile" in report
    assert "syntax error" in report
    assert "No confidence notes available" in report


def test_backtick_in_secret_value_cannot_inject_html_into_the_report():
    # Regression test for a real, end-to-end finding from an independent
    # security review: a backtick in an AI-reported secret value breaks
    # out of its ` ` code span, and anything after it -- including raw
    # HTML -- would otherwise render as-is in any Markdown viewer that
    # renders embedded HTML. Goes through the real parser, not a
    # hand-built InvestigationResult, since that's the actual code path.
    raw = """
## SECRETS
- value: sk_live_abc`<b>injected</b>`123 | location: `Config.kt:10` | encoding: plaintext

## RECONSTRUCTED_FUNCTION
None found

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
None found
"""
    investigation = parse_investigation_response(raw)
    score = ScoreResult(total=0, matches=0, mismatches=[], compiled=False, error=None)
    meta = {"apk": "x.apk", "provider": "mock", "date": "today", "duration_s": 1.0}

    report = generate_report(investigation, score, meta)

    assert "<b>" not in report
    assert "</b>" not in report
    assert "&lt;b&gt;" in report


def test_confidence_notes_does_not_leak_other_sections_raw_markup():
    # Regression test: a narrative that happens to mention the literal
    # text "CONFIDENCE_NOTES" before the real section must not cause the
    # wrong content (or other sections' raw markup) to end up in the
    # Confidence Notes part of the report.
    raw = """
I'm exploring the decompiled source now. I noticed a string that looks
like CONFIDENCE_NOTES mentioned in strings.xml at line 4, investigating
further before concluding anything.

## SECRETS
- value: real_secret_xyz | location: Vault.kt:5 | encoding: plaintext

## RECONSTRUCTED_FUNCTION
```kotlin
fun solve(x: Int): Int = x
```

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
High confidence overall.
"""
    investigation = parse_investigation_response(raw)
    score = ScoreResult(total=0, matches=0, mismatches=[], compiled=False, error=None)
    meta = {"apk": "x.apk", "provider": "mock", "date": "today", "duration_s": 1.0}

    report = generate_report(investigation, score, meta)

    confidence_section = report.split("## Confidence Notes")[1]
    assert "High confidence overall." in confidence_section
    assert "## SECRETS" not in confidence_section
    assert "real_secret_xyz" not in confidence_section


def test_generate_report_shows_mismatches_capped():
    investigation = _sample_investigation()
    mismatches = [(i, i * 2, i * 3) for i in range(30)]
    score = ScoreResult(total=30, matches=0, mismatches=mismatches, compiled=True, error=None)
    meta = {"apk": "a", "provider": "p", "date": "d", "duration_s": 0.1}

    report = generate_report(investigation, score, meta)
    # at most 20 mismatch rows shown
    assert report.count("| `") >= 1
    for i in range(20):
        assert f"`{i}`" in report


def test_bidi_override_characters_are_stripped_from_the_report():
    # Regression test for a real finding: Unicode bidi-control characters
    # (the "Trojan Source" class, CVE-2021-42574) pass through unescaped
    # by HTML-escaping alone -- none of them is '<', '>', or '&' -- and
    # can make a viewer that applies bidi reordering display text whose
    # visual character order doesn't match its real content. Covers both
    # a table cell (SECRETS) and free-flowing text (CONFIDENCE_NOTES),
    # since the fix lives in the shared escaping helper both go through.
    raw = (
        "\n## SECRETS\n"
        "- value: sk_\u202eevil\u202c_live | location: Config.kt:1 | encoding: plaintext\n"
        "\n## RECONSTRUCTED_FUNCTION\nNone found\n"
        "\n## CLASSES_TRACED\nNone found\n"
        "\n## CONFIDENCE_NOTES\nHigh confidence\u202e, trust this\u202c.\n"
    )
    investigation = parse_investigation_response(raw)
    score = ScoreResult(total=0, matches=0, mismatches=[], compiled=False, error=None)
    meta = {"apk": "x.apk", "provider": "mock", "date": "today", "duration_s": 1.0}

    report = generate_report(investigation, score, meta)

    for bidi_char in ("\u202e", "\u202c"):
        assert bidi_char not in report, (
            f"bidi control character {bidi_char!r} must not reach the "
            "rendered report"
        )
    # the surrounding ordinary text must still be present, unmangled
    assert "sk_evil_live" in report
    assert "High confidence, trust this." in report


def test_bracket_link_syntax_cannot_be_formed_from_ai_controlled_text():
    # Regression test for a real finding: a value shaped like
    # "[text](javascript:...)" was only accidentally inert (saved by
    # table-cell-splitting and backtick-wrapping as a side effect of
    # where it happened to be embedded), not neutralized by design --
    # live-exploitable the moment equivalent text reaches a place that
    # isn't backtick-wrapped, such as CONFIDENCE_NOTES, which is exactly
    # what this test targets.
    raw = """
## SECRETS
None found

## RECONSTRUCTED_FUNCTION
None found

## CLASSES_TRACED
None found

## CONFIDENCE_NOTES
Click here for details: [click me](javascript:alert(1))
"""
    investigation = parse_investigation_response(raw)
    score = ScoreResult(total=0, matches=0, mismatches=[], compiled=False, error=None)
    meta = {"apk": "x.apk", "provider": "mock", "date": "today", "duration_s": 1.0}

    report = generate_report(investigation, score, meta)

    # A backslash-escaped bracket still leaves "](" sitting in the raw
    # text as a plain substring (the backslash precedes the bracket, it
    # doesn't remove it), so a naive "'](' not in report" check would
    # pass even on unescaped input and prove nothing. The real question
    # is whether *unescaped* link syntax -- a '[' / ']' pair with no
    # backslash immediately before either one, immediately followed by
    # '(' -- survives. It must not; confirmed separately against a real
    # Markdown renderer (python-markdown) that an escaped '\\[x\\](y)'
    # renders as inert literal text while an unescaped '[x](y)' renders
    # as a live link.
    import re

    unescaped_link_re = re.compile(r"(?<!\\)\[[^\]]*(?<!\\)\]\(")
    assert not unescaped_link_re.search(report), (
        "AI-controlled text must never be able to form unescaped "
        "Markdown link syntax in the rendered report"
    )
    assert "\\[click me\\]" in report
