import pytest
from pydantic import ValidationError
from rapidfuzz import fuzz

from app.config import Settings
from app.matching.normalizer import normalize_track
from app.matching.scorer import (
    Candidate,
    MatchStatus,
    MatchThresholds,
    MatchTrack,
    classify_matches,
    score_candidate,
)


def track(
    title: str | None = "Numb",
    *,
    artists: tuple[str, ...] | None = ("Linkin Park",),
    duration: float | None = 185_000,
    album: str | None = "Meteora",
    isrc: str | None = None,
    explicit: bool | None = False,
) -> MatchTrack:
    return MatchTrack(
        normalize_track(
            title=title, artists=artists, duration=duration, explicit=explicit
        ),
        album=album,
        isrc=isrc,
    )


def test_uses_rapidfuzz_weights_and_explains_differences() -> None:
    candidate = Candidate(
        "track",
        track(
            "Num", artists=("Linkin Park", "Guest"), duration=188_000, album="Meteoro"
        ),
        True,
    )
    result = score_candidate(track(), candidate)
    scores = {criterion.name: criterion for criterion in result.criteria}
    assert [criterion.weight for criterion in result.criteria] == [35, 35, 15, 10, 5]
    assert scores["title"].score == fuzz.ratio("numb", "num")
    assert scores["artists"].score == fuzz.ratio("linkin park", "guest\x1flinkin park")
    assert scores["duration"].score == 85
    assert scores["album"].score == fuzz.ratio("meteora", "meteoro")
    assert scores["version"].score == 100
    assert result.score == pytest.approx(
        sum(criterion.score * criterion.weight / 100 for criterion in result.criteria)
    )
    assert set(result.reasons) >= {
        "title_differs",
        "artist_credits_differ",
        "duration_differs",
        "album_differs",
    }


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (0, 100),
        (1999, 100),
        (2000, 100),
        (2001, 85),
        (4999, 85),
        (5000, 85),
        (5001, 50),
        (9999, 50),
        (10000, 50),
        (10001, 0),
    ],
)
def test_duration_boundaries(delta: int, expected: int) -> None:
    candidate = Candidate("id", track(duration=185_000 + delta), True)
    assessment = score_candidate(track(), candidate)
    duration = next(
        criterion for criterion in assessment.criteria if criterion.name == "duration"
    )
    assert duration.score == expected
    assert assessment.duration_difference_ms == delta
    assert ("duration_conflict" in assessment.auto_blockers) == (delta > 10_000)


def test_missing_values_are_excluded_and_remaining_weights_are_normalized() -> None:
    source = track(duration=None, album=None, explicit=None)
    candidate = Candidate("id", track(album=None, explicit=None), True)
    assessment = score_candidate(source, candidate)
    assert assessment.score == 100
    assert [criterion.effective_weight for criterion in assessment.criteria] == [
        50,
        50,
        0,
        0,
        0,
    ]
    assert [criterion.score for criterion in assessment.criteria] == [
        100,
        100,
        None,
        None,
        None,
    ]
    result = classify_matches(source, [candidate])
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert "duration_missing" in result.reasons


@pytest.mark.parametrize(
    ("source", "reason"),
    [(track(artists=None), "artists_missing"), (track(title=None), "title_missing")],
)
def test_missing_identity_metadata_prevents_auto_selection(
    source: MatchTrack, reason: str
) -> None:
    result = classify_matches(source, [Candidate("id", track(), True)])
    assert result.candidates[0].score == 100
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert reason in result.reasons
    assert result.selected_id is None


def test_empty_metadata_has_no_comparison_score() -> None:
    empty = MatchTrack(normalize_track())
    result = classify_matches(empty, [Candidate("id", empty, True)])
    assert result.status == MatchStatus.NOT_FOUND
    assert result.candidates[0].score is None


def test_auto_threshold_includes_95_and_review_threshold_includes_70() -> None:
    source = track(album="AB")
    exact_95 = Candidate("id", track(album="AC"), True)
    result = classify_matches(source, [exact_95])
    assert result.candidates[0].score == 95
    assert result.status == MatchStatus.MATCHED
    assert result.selected_id == "id"
    assert (
        classify_matches(
            source, [exact_95], thresholds=MatchThresholds(auto=95.01)
        ).status
        == MatchStatus.REVIEW_REQUIRED
    )

    source = track("abcdefg")
    exact_70 = Candidate("id", track("axyzwvu"), True)
    result = classify_matches(source, [exact_70])
    assert result.candidates[0].score == 70
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert (
        classify_matches(
            source, [exact_70], thresholds=MatchThresholds(review=70.01)
        ).status
        == MatchStatus.NOT_FOUND
    )


@pytest.mark.parametrize(
    ("base", "alternate"),
    [
        ("Numb", "Numb (Live)"),
        ("Feel Good Inc.", "Feel Good Inc. (Sped Up)"),
        ("Original Song", "Original Song (Instrumental Version)"),
        ("Original Song (2011 Remaster)", "Original Song (2020 Remaster)"),
        ("Original Song (Clean Version)", "Original Song (Explicit)"),
    ],
)
def test_version_conflict_overrides_a_high_score(base: str, alternate: str) -> None:
    candidate = Candidate("id", track(alternate), True)
    result = classify_matches(track(base), [candidate])
    assert result.candidates[0].score == 95
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert "version_conflict" in result.reasons


def test_large_duration_and_version_conflicts_still_get_reviewed() -> None:
    candidate = Candidate(
        "id", track("Numb (Live)", duration=196_000, album="XYZ"), True
    )
    result = classify_matches(
        track(), [candidate], thresholds=MatchThresholds(review=71)
    )
    assert result.candidates[0].score == 70
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert set(result.reasons) >= {"duration_conflict", "version_conflict"}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (("Linkin Park",), ("Other Artist",)),
        (("Linkin Park", "Guest"), ("Other Artist", "Guest")),
    ],
)
def test_different_main_artist_is_rejected_even_with_other_exact_fields(
    left: tuple[str, ...], right: tuple[str, ...]
) -> None:
    result = classify_matches(
        track(artists=left), [Candidate("id", track(artists=right), True)]
    )
    assert result.status == MatchStatus.NOT_FOUND
    assert "different_artist" in result.candidates[0].reasons
    assert not result.candidates[0].plausible


def test_artist_reordering_is_exact_and_spelling_variants_require_review() -> None:
    reordered = classify_matches(
        track(artists=("Main", "Guest")),
        [Candidate("id", track(artists=("Guest", "Main")), True)],
    )
    assert reordered.status == MatchStatus.MATCHED
    variant = classify_matches(
        track(artists=("Beyoncé",)),
        [Candidate("id", track(artists=("Beyonce",)), True)],
    )
    assert variant.status == MatchStatus.REVIEW_REQUIRED
    assert "artist_identity_uncertain" in variant.reasons


def test_isrc_confirms_equivalent_compilation_but_conflicting_isrc_blocks_selection() -> (
    None
):
    source = track(isrc="USAAA0600001")
    equivalent = Candidate(
        "compilation", track(album="XYZ", isrc="ISRC US-AAA-06-00001"), True
    )
    result = classify_matches(source, [equivalent])
    assert result.status == MatchStatus.MATCHED
    assert result.selected_id == "compilation"
    scoring = result.candidates[0]
    album = next(
        criterion for criterion in scoring.criteria if criterion.name == "album"
    )
    assert (album.score, album.effective_weight) == (0, 0)
    assert "album_ignored_for_equivalent_isrc" in scoring.reasons

    conflict = Candidate("other", track(isrc="USAAA0600002"), True)
    result = classify_matches(source, [conflict])
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert "isrc_conflict" in result.reasons


def test_invalid_isrc_does_not_override_album_difference() -> None:
    result = classify_matches(
        track(isrc="N/A"), [Candidate("id", track(isrc="N/A", album="XYZ"), True)]
    )
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert result.candidates[0].score == 90
    assert "same_isrc" not in result.candidates[0].reasons


@pytest.mark.parametrize(
    ("first_album", "second_album", "status"),
    [
        ("abcde", "abcde", MatchStatus.REVIEW_REQUIRED),
        ("abcde", "abcdf", MatchStatus.REVIEW_REQUIRED),
        ("abcd", "abce", MatchStatus.MATCHED),
    ],
)
def test_exact_ties_and_two_point_gap_are_ambiguous(
    first_album: str, second_album: str, status: MatchStatus
) -> None:
    source = track(album=first_album)
    candidates = [
        Candidate("first", track(album=first_album), True),
        Candidate("second", track(album=second_album), True),
    ]
    result = classify_matches(source, list(reversed(candidates)))
    assert result.status == status
    assert [entry.candidate.id for entry in result.candidates] == ["first", "second"]
    if status == MatchStatus.REVIEW_REQUIRED:
        assert "ambiguous_candidates" in result.reasons
        assert result.selected_id is None
    else:
        assert result.selected_id == "first"


def test_identical_isrc_and_consistent_versions_make_two_candidates_one_recording() -> (
    None
):
    source = track()
    candidates = [
        Candidate("a", track(isrc="USAAA0600001"), True),
        Candidate("b", track(isrc="USAAA0600001"), True),
    ]
    result = classify_matches(source, candidates)
    assert result.status == MatchStatus.MATCHED
    assert result.selected_id == "a"

    incompatible = [
        Candidate("a", track("Numb (Live)", isrc="USAAA0600001"), True),
        Candidate("b", track("Numb (Acoustic)", isrc="USAAA0600001"), True),
    ]
    result = classify_matches(source, incompatible)
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert "ambiguous_candidates" in result.reasons


def test_search_failure_is_distinct_from_no_results() -> None:
    assert classify_matches(track(), []).status == MatchStatus.NOT_FOUND
    failed = classify_matches(track(), [], lookup_error="spotify_timeout")
    assert failed.status == MatchStatus.ERROR
    assert failed.lookup_error == "spotify_timeout"


def test_unavailable_matches_and_unknown_availability_are_distinct() -> None:
    unavailable = Candidate("blocked", track(), False)
    assert classify_matches(track(), [unavailable]).status == MatchStatus.UNAVAILABLE
    result = classify_matches(track(), [Candidate("unknown", track())])
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert "availability_unknown" in result.reasons


def test_does_not_auto_substitute_a_distinct_recording_for_a_better_unavailable_one() -> (
    None
):
    source = track(album="abcde")
    result = classify_matches(
        source,
        [
            Candidate("blocked", track(album="abcde"), False),
            Candidate("available", track(album="abcxy"), True),
        ],
    )
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert "higher_scoring_unavailable_candidate" in result.reasons


def test_thresholds_are_loaded_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("MATCH_AUTO_THRESHOLD", "98")
    monkeypatch.setenv("MATCH_REVIEW_THRESHOLD", "80")
    assert Settings().match_thresholds == MatchThresholds(auto=98, review=80)
    monkeypatch.setenv("MATCH_REVIEW_THRESHOLD", "99")
    with pytest.raises(ValidationError, match="MATCH_REVIEW_THRESHOLD"):
        Settings()


def test_unknown_explicit_flag_excludes_version_weight_and_prevents_auto_selection() -> (
    None
):
    result = classify_matches(
        track(explicit=True), [Candidate("id", track(explicit=None), True)]
    )
    version = next(
        criterion
        for criterion in result.candidates[0].criteria
        if criterion.name == "version"
    )
    assert version.score is None and version.effective_weight == 0
    assert result.status == MatchStatus.REVIEW_REQUIRED
    assert "explicit_unknown" in result.reasons


@pytest.mark.parametrize(
    ("source_version", "title", "conflict"),
    [
        ("Prod. by Alpha", "Song", False),
        (None, "Song - Prod. Alpha", False),
        ("prod. Alpha & Beta", "Song (prod. by Beta, Alpha)", False),
        ("Prod. by Alpha", "Song - Prod. Gamma", True),
        ("feat. Guest", "Song (feat. Guest)", False),
        ("из фильма «Пример»", "Song", False),
        ("Hardstyle", "Song - Hardstyle", False),
        ("Hardstyle", "Song", True),
        ("Live", "Song", True),
    ],
)
def test_credits_do_not_conflict_but_versions_do(
    source_version: str | None, title: str, conflict: bool
) -> None:
    def track(name: str, version: str | None = None) -> MatchTrack:
        return MatchTrack(
            normalize_track(
                title=name,
                artists=["Main", "Guest"],
                duration=180_000,
                version=version,
            )
        )

    assessment = score_candidate(
        track("Song", source_version), Candidate("id", track(title), True)
    )
    assert ("version_conflict" in assessment.auto_blockers) is conflict
