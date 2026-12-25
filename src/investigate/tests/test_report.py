from investigate.models import InvestigationResult, ScoreResult, Secret, TracedClass
from investigate.report import generate_report


def _sample_investigation(raw_response="## CONFIDENCE_NOTES\nSeems solid.\n"):
    return InvestigationResult(
        secrets=[Secret(value="51,4a,2c,19", location="Mf.kt:42", encoding="xor")],
        reconstructed_function="fun calculatePrice(): Double = 1.0",
        classes_traced=[TracedClass(name="Ha", role="entry point", how_found="text search")],
        raw_response=raw_response,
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
