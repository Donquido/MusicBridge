import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from rapidfuzz import fuzz

from app.matching.normalizer import NormalizedTrack, Version, normalize_text

_ARTIST_VARIANT_MINIMUM = 80
_AMBIGUITY_GAP = 2
_MAX_DURATION_DIFFERENCE_MS = 10_000
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")
_RECORDING_CONFLICTS = {
    "artist_credits_differ",
    "artist_identity_uncertain",
    "duration_conflict",
    "isrc_conflict",
    "explicit_conflict",
    "source_isrc_conflict",
    "version_conflict",
}


class MatchStatus(StrEnum):
    MATCHED = "MATCHED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    NOT_FOUND = "NOT_FOUND"
    UNAVAILABLE = "UNAVAILABLE"
    ERROR = "ERROR"


@dataclass(frozen=True)
class MatchThresholds:
    auto: float = 95
    review: float = 70

    def __post_init__(self) -> None:
        if not 0 <= self.review <= self.auto <= 100:
            raise ValueError("Match thresholds must satisfy 0 <= review <= auto <= 100")


@dataclass(frozen=True)
class MatchTrack:
    normalized: NormalizedTrack
    album: str | None = None
    isrc: str | None = None
    conflicts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Candidate:
    id: str
    track: MatchTrack
    available: bool | None = None


@dataclass(frozen=True)
class CriterionScore:
    name: str
    score: float | None
    weight: int
    effective_weight: float


@dataclass(frozen=True)
class CandidateAssessment:
    candidate: Candidate
    score: float | None
    criteria: tuple[CriterionScore, ...]
    reasons: tuple[str, ...]
    auto_blockers: tuple[str, ...]
    plausible: bool
    duration_difference_ms: int | None


@dataclass(frozen=True)
class MatchResult:
    status: MatchStatus
    candidates: tuple[CandidateAssessment, ...] = ()
    selected_id: str | None = None
    reasons: tuple[str, ...] = ()
    lookup_error: str | None = None


def _text_score(left: str | None, right: str | None) -> float | None:
    return fuzz.ratio(left, right) if left and right else None


def _artist_conflict(left: NormalizedTrack, right: NormalizedTrack) -> str | None:
    if not left.artists or not right.artists:
        return "artists_missing"
    if left.artists == right.artists:
        return None
    if left.primary_artist and left.primary_artist == right.primary_artist:
        return "artist_credits_differ"
    left_variants = set(left.artists).union(left.artist_search_variants)
    right_variants = set(right.artists).union(right.artist_search_variants)
    primary_score = _text_score(left.primary_artist, right.primary_artist)
    if primary_score is None:
        uncertain = bool(left_variants & right_variants)
    else:
        uncertain = (
            left.primary_artist in right_variants
            or right.primary_artist in left_variants
            or primary_score >= _ARTIST_VARIANT_MINIMUM
        )
    if uncertain:
        return "artist_identity_uncertain"
    return "different_artist"


def _duration_difference(left: NormalizedTrack, right: NormalizedTrack) -> int | None:
    if left.duration_ms is None or right.duration_ms is None:
        return None
    return abs(left.duration_ms - right.duration_ms)


def _duration_score(difference: int | None) -> int | None:
    if difference is None:
        return None
    if difference <= 2_000:
        return 100
    if difference <= 5_000:
        return 85
    if difference <= _MAX_DURATION_DIFFERENCE_MS:
        return 50
    return 0


def _version_score(left: NormalizedTrack, right: NormalizedTrack) -> int | None:
    labels = set(left.version_labels)
    other_labels = set(right.version_labels)
    explicit_known = (
        left.original.explicit is not None and right.original.explicit is not None
    )
    differing_flags = left.versions ^ right.versions
    other_producers = set(right.producers)
    if (
        differing_flags - {Version.EXPLICIT}
        or labels != other_labels
        # A missing credit proves nothing, two unrelated ones do.
        or (
            left.producers
            and other_producers
            and not other_producers.intersection(left.producers)
        )
        or (explicit_known and left.original.explicit != right.original.explicit)
    ):
        return 0
    if differing_flags:
        return None
    return 100 if left.versions or labels or explicit_known else None


def canonical_isrc(value: str | None) -> str | None:
    raw = re.sub(r"^ISRC\s+", "", (value or "").strip().upper())
    code = "".join(raw.replace("-", "").split())
    return code if _ISRC.fullmatch(code) else None


def _same_isrc(left: MatchTrack, right: MatchTrack) -> bool:
    left_code = canonical_isrc(left.isrc)
    return left_code is not None and left_code == canonical_isrc(right.isrc)


def _criteria(
    entries: tuple[tuple[str, float | None, int], ...],
    *,
    ignore_album: bool,
) -> tuple[float | None, tuple[CriterionScore, ...]]:
    effective = [
        weight if score is not None and not (name == "album" and ignore_album) else 0
        for name, score, weight in entries
    ]
    total_weight = sum(effective)
    details = tuple(
        CriterionScore(
            name, score, weight, 100 * applied / total_weight if total_weight else 0
        )
        for (name, score, weight), applied in zip(entries, effective, strict=True)
    )
    if not total_weight:
        return None, details
    return sum(
        score * applied
        for (_, score, _), applied in zip(entries, effective, strict=True)
        if score is not None
    ) / total_weight, details


def score_candidate(
    source: MatchTrack,
    candidate: Candidate,
    thresholds: MatchThresholds = MatchThresholds(),
) -> CandidateAssessment:
    """Compare one candidate and record the evidence behind the heuristic score."""
    left, right = source.normalized, candidate.track.normalized
    title_score = _text_score(left.title, right.title)
    artist_score = _text_score("\x1f".join(left.artists), "\x1f".join(right.artists))
    artist_conflict = _artist_conflict(left, right)
    difference = _duration_difference(left, right)
    version_score = _version_score(left, right)
    left_code, right_code = (
        canonical_isrc(source.isrc),
        canonical_isrc(candidate.track.isrc),
    )
    same_isrc = left_code is not None and left_code == right_code

    blockers = list(source.conflicts)
    if any(
        (Version.CLEAN in track.versions and Version.EXPLICIT in track.versions)
        or (track.original.explicit is False and Version.EXPLICIT in track.versions)
        for track in (left, right)
    ):
        blockers.append("explicit_conflict")
    if title_score is None:
        blockers.append("title_missing")
    elif title_score < 100:
        blockers.append("title_differs")
    if artist_conflict:
        blockers.append(artist_conflict)
    if difference is None:
        blockers.append("duration_missing")
    elif difference > _MAX_DURATION_DIFFERENCE_MS:
        blockers.append("duration_conflict")
    if version_score == 0:
        blockers.append("version_conflict")
    elif version_score is None and Version.EXPLICIT in (left.versions | right.versions):
        blockers.append("explicit_unknown")
    if left_code and right_code and not same_isrc:
        blockers.append("isrc_conflict")

    album_score = _text_score(
        normalize_text(source.album or ""), normalize_text(candidate.track.album or "")
    )
    ignore_album = (
        same_isrc and not blockers and album_score is not None and album_score < 100
    )
    score, details = _criteria(
        (
            ("title", title_score, 35),
            ("artists", artist_score, 35),
            ("duration", _duration_score(difference), 15),
            ("album", album_score, 10),
            ("version", version_score, 5),
        ),
        ignore_album=ignore_album,
    )

    reasons = list(blockers)
    if difference is not None and 2_000 < difference <= _MAX_DURATION_DIFFERENCE_MS:
        reasons.append("duration_differs")
    if album_score is None:
        reasons.append("album_missing")
    elif album_score < 100:
        reasons.append(
            "album_ignored_for_equivalent_isrc" if ignore_album else "album_differs"
        )
    if version_score is None:
        reasons.append("version_missing")
    if same_isrc:
        reasons.append("same_isrc")
    if candidate.available is not True:
        reason = (
            "unavailable" if candidate.available is False else "availability_unknown"
        )
        reasons.append(reason)
        blockers.append(reason)

    # A conflict in an otherwise recognizable recording remains reviewable even
    # when duration or version penalties take the numeric score below the threshold.
    recognizable_conflict = (
        title_score == 100
        and artist_conflict != "artists_missing"
        and bool(_RECORDING_CONFLICTS.intersection(blockers))
    )
    sufficient_score = (
        score is not None
        and score >= thresholds.review
        and (title_score is not None or artist_score is not None)
    )
    plausible = artist_conflict != "different_artist" and (
        sufficient_score or same_isrc or recognizable_conflict
    )
    return CandidateAssessment(
        candidate,
        score,
        details,
        tuple(reasons),
        tuple(blockers),
        plausible,
        difference,
    )


def _same_recording(left: Candidate, right: Candidate) -> bool:
    if left.id == right.id:
        return True
    if not _same_isrc(left.track, right.track):
        return False
    source, target = left.track.normalized, right.track.normalized
    duration = _duration_difference(source, target)
    return (
        source.title is not None
        and source.title == target.title
        and _artist_conflict(source, target) is None
        and duration is not None
        and duration <= _MAX_DURATION_DIFFERENCE_MS
        and _version_score(source, target) != 0
    )


def classify_matches(
    source: MatchTrack,
    candidates: Sequence[Candidate],
    *,
    thresholds: MatchThresholds = MatchThresholds(),
    lookup_error: str | None = None,
) -> MatchResult:
    """Rank candidates from a successful lookup, or propagate its failure."""
    if lookup_error is not None:
        return MatchResult(MatchStatus.ERROR, lookup_error=lookup_error)

    ranked = tuple(
        sorted(
            (
                score_candidate(source, candidate, thresholds)
                for candidate in candidates
            ),
            key=lambda item: (
                -(item.score if item.score is not None else -1),
                item.candidate.available is not True,
                item.candidate.id,
            ),
        )
    )
    plausible = [item for item in ranked if item.plausible]
    if not plausible:
        return MatchResult(MatchStatus.NOT_FOUND, ranked)
    available = [item for item in plausible if item.candidate.available is not False]
    if not available:
        return MatchResult(MatchStatus.UNAVAILABLE, ranked, reasons=("unavailable",))

    best = available[0]
    best_score = best.score if best.score is not None else 0
    reasons = list(best.auto_blockers)
    if best.score is None or best_score < thresholds.auto:
        reasons.append("below_auto_threshold")
    for item in plausible:
        if (
            item is best
            or item.score is None
            or _same_recording(best.candidate, item.candidate)
        ):
            continue
        if abs(best_score - item.score) <= _AMBIGUITY_GAP:
            reasons.append("ambiguous_candidates")
        elif item.candidate.available is False and item.score > best_score:
            reasons.append("higher_scoring_unavailable_candidate")
    if reasons:
        return MatchResult(
            MatchStatus.REVIEW_REQUIRED, ranked, reasons=tuple(dict.fromkeys(reasons))
        )
    return MatchResult(MatchStatus.MATCHED, ranked, selected_id=best.candidate.id)
