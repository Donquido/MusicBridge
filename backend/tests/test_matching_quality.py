import json
from pathlib import Path

import httpx
import pytest

from app.matching.scorer import MatchThresholds
from quality import evaluate as quality


def test_splits_are_disjoint_and_cover_required_categories():
    required_categories = {
        "collaboration",
        "international",
        "live",
        "long_tail",
        "missing_in_spotify",
        "original",
        "popular",
        "remastered",
        "remix",
        "russian",
    }
    tuning = quality.load_cases("tuning")
    holdout = quality.load_cases("holdout")

    quality.validate_split(tuning, holdout)
    for cases in (tuning, holdout):
        assert len(cases) == 120
        assert required_categories <= {
            category for case in cases for category in case.categories
        }

    overlap = holdout[0].model_copy(
        update={"recording_group": tuning[0].recording_group}
    )
    with pytest.raises(ValueError, match="recording group"):
        quality.validate_split(tuning, [overlap, *holdout[1:]])


def test_metrics_compare_automatic_matches_to_the_labels():
    cases = quality.load_cases("holdout")
    ordinary = cases[0]
    missing = next(case for case in cases if not any(case.pages))
    wrong_version = cases[-1]

    report = quality.evaluate(
        [ordinary, missing, wrong_version], quality.FROZEN_THRESHOLDS
    )

    assert report["total"] == 3
    assert report["auto_matches"] == 2
    assert report["correct_auto_matches"] == 1
    assert report["precision"] == 0.5
    assert report["auto_match_coverage"] == pytest.approx(2 / 3)
    assert report["false_positive_count"] == 1
    assert report["false_positives"][0]["case_id"] == wrong_version.id


def test_precision_is_undefined_without_automatic_matches():
    missing = next(
        case for case in quality.load_cases("holdout") if not any(case.pages)
    )

    report = quality.evaluate([missing], quality.FROZEN_THRESHOLDS)

    assert report["precision"] is None
    assert report["auto_match_coverage"] == 0
    assert report["false_positive_count"] == 0
    assert report["precision_target_met"] is False


def test_threshold_overrides_are_only_allowed_for_tuning(capsys):
    with pytest.raises(ValueError, match="frozen thresholds"):
        quality.build_report(("holdout",), MatchThresholds(auto=97, review=70))

    with pytest.raises(SystemExit) as exc_info:
        quality.main(["--split", "all", "--auto-threshold", "97"])
    assert exc_info.value.code == 2
    assert "only allowed with --split tuning" in capsys.readouterr().err

    quality.main(["--split", "tuning", "--auto-threshold", "97"])
    report = json.loads(capsys.readouterr().out)
    assert report["parameters"]["auto_threshold"] == 97
    assert set(report["splits"]) == {"tuning"}


def test_checked_in_report_is_reproducible_without_network(monkeypatch, tmp_path):
    def reject_http(*args, **kwargs):
        pytest.fail("The quality benchmark must use only its fixed response pages")

    monkeypatch.setattr(httpx.Client, "send", reject_http)
    output = tmp_path / "report.json"
    quality.main(["--output", str(output)])

    checked_in = Path(quality.__file__).with_name("report.json")
    assert output.read_bytes() == checked_in.read_bytes()
