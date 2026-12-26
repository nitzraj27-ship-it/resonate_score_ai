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
