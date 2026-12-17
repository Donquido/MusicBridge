import argparse
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel

from app.matching.normalizer import normalize_track
from app.matching.scorer import MatchStatus, MatchThresholds, MatchTrack
from app.matching.search import (
    SearchCursor,
    SearchOutcome,
    _queries,
    search_candidates,
    search_page,
)
from app.providers.spotify import RequestBudget

Split = Literal["tuning", "holdout"]
DATA_DIRECTORY = Path(__file__).with_name("data")
FROZEN_THRESHOLDS = MatchThresholds(auto=95, review=70)
FROZEN_SEARCH_ATTEMPTS = 5
TARGET_PRECISION = 0.98


class Source(BaseModel):
    title: str
    artists: tuple[str, ...]
    duration_ms: int
    album: str
    explicit: bool
    isrc: str | None


class Case(BaseModel):
    id: str
    recording_group: str
    categories: tuple[str, ...]
    source: Source
    pages: list[list[dict[str, object]]]
    accepted_target_ids: tuple[str, ...]
    annotation: str


class FixtureReader:
    """Replay fixed Spotify result pages in request order, with no network access."""

    def __init__(self, case: Case) -> None:
        self._pages = iter(case.pages)

    def get(
        self, path: str, params: dict[str, str], *, budget: RequestBudget | None = None
    ) -> httpx.Response:
        if path != "/search" or params.get("type") != "track":
            raise ValueError(f"Unexpected fixture read {path}")
        if budget is None or budget.remaining <= 0:
            raise ValueError("Fixture searches require a remaining request budget")
        budget.remaining -= 1
        return httpx.Response(
            200, json={"tracks": {"items": next(self._pages, []), "next": None}}
        )


def load_cases(split: Split) -> list[Case]:
    path = DATA_DIRECTORY / f"{split}.jsonl"
    cases = [
        Case.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError(f"{split} must contain distinct case IDs")
    for case in cases:
        candidates = {track.get("id") for page in case.pages for track in page}
        if not set(case.accepted_target_ids).issubset(candidates):
            raise ValueError(
                f"Case {case.id} labels a candidate that is absent from its fixture"
            )
    return cases


def validate_split(tuning: Sequence[Case], holdout: Sequence[Case]) -> None:
    if not 200 <= len(tuning) + len(holdout) <= 300:
        raise ValueError("The benchmark must contain 200–300 cases across both splits")
    if {case.id for case in tuning} & {case.id for case in holdout}:
        raise ValueError("Case IDs must not cross splits")
    if {case.recording_group for case in tuning} & {
        case.recording_group for case in holdout
    }:
        raise ValueError("Versions of the same recording group must stay in one split")


def _source(raw: Source) -> MatchTrack:
    return MatchTrack(
        normalize_track(
            title=raw.title,
            artists=raw.artists,
            duration=raw.duration_ms,
            explicit=raw.explicit,
        ),
        album=raw.album,
        isrc=raw.isrc,
    )


def _two_pass(
    cases: Sequence[Case], thresholds: MatchThresholds
) -> tuple[list[SearchOutcome], int]:
    # Finish every primary lookup before replaying extended pages.
    rows = []
    primary = 0
    for case in cases:
        source = _source(case.source)
        reader = FixtureReader(case)
        budget = RequestBudget(FROZEN_SEARCH_ATTEMPTS)
        queries = _queries(source)
        cursor = SearchCursor.start(queries)
        result = search_page(reader, source, queries, cursor, budget, thresholds)
        primary += FROZEN_SEARCH_ATTEMPTS - budget.remaining
        rows.append((reader, source, queries, cursor, budget, result))
    outcomes = []
    for reader, source, queries, cursor, budget, result in rows:
        while cursor.pages and budget.remaining:
            result = search_page(reader, source, queries, cursor, budget, thresholds)
        outcomes.append(
            SearchOutcome(
                result, cursor.tracks, FROZEN_SEARCH_ATTEMPTS - budget.remaining
            )
        )
    return outcomes, primary


def evaluate(
    cases: Sequence[Case], thresholds: MatchThresholds, *, two_pass: bool = False
) -> dict[str, object]:
    if two_pass:
        outcomes, primary = _two_pass(cases, thresholds)
    else:
        outcomes = [
            search_candidates(
                FixtureReader(case),
                _source(case.source),
                max_attempts=FROZEN_SEARCH_ATTEMPTS,
                thresholds=thresholds,
            )
            for case in cases
        ]
    statuses = Counter({status.value: 0 for status in MatchStatus})
    categories = Counter(category for case in cases for category in case.categories)
    correct = 0
    search_requests = 0
    distribution: Counter[int] = Counter()
    false_positives = []
    for case, outcome in zip(cases, outcomes, strict=True):
        raw = case.source
        result = outcome.match
        statuses[result.status.value] += 1
        search_requests += outcome.attempts
        distribution[outcome.attempts] += 1
        if result.status == MatchStatus.MATCHED:
            if result.selected_id in case.accepted_target_ids:
                correct += 1
            else:
                false_positives.append(
                    {
                        "case_id": case.id,
                        "title": raw.title,
                        "selected_id": result.selected_id,
                        "accepted_target_ids": list(case.accepted_target_ids),
                        "annotation": case.annotation,
                    }
                )

    automatic = statuses[MatchStatus.MATCHED.value]
    precision = correct / automatic if automatic else None
    return {
        **(
            {
                "first_pass_requests": primary,
                "second_pass_requests": search_requests - primary,
            }
            if two_pass
            else {}
        ),
        "total": len(cases),
        "correct_auto_matches": correct,
        "auto_matches": automatic,
        "false_positive_count": len(false_positives),
        "precision": precision,
        "auto_match_coverage": automatic / len(cases) if cases else None,
        "precision_target_met": precision is not None and precision >= TARGET_PRECISION,
        "status_counts": dict(statuses),
        "review_share": statuses[MatchStatus.REVIEW_REQUIRED.value] / len(cases)
        if cases
        else None,
        "category_counts": dict(categories),
        "search_requests": search_requests,
        "attempt_distribution": dict(distribution),
        "requests_per_track": round(search_requests / len(cases), 2) if cases else None,
        "false_positives": false_positives,
    }


def build_report(
    splits: Sequence[Split], thresholds: MatchThresholds = FROZEN_THRESHOLDS
) -> dict[str, object]:
    if "holdout" in splits and thresholds != FROZEN_THRESHOLDS:
        raise ValueError("The holdout split requires frozen thresholds")
    cases = {split: load_cases(split) for split in splits}
    if "tuning" in cases and "holdout" in cases:
        validate_split(cases["tuning"], cases["holdout"])
    return {
        "dataset": "offline_controlled",
        "parameters": {
            "auto_threshold": thresholds.auto,
            "review_threshold": thresholds.review,
            "max_search_attempts": FROZEN_SEARCH_ATTEMPTS,
            "precision_target": TARGET_PRECISION,
        },
        "two_pass": {
            split: evaluate(rows, thresholds, two_pass=True)
            for split, rows in cases.items()
        },
        "splits": {split: evaluate(rows, thresholds) for split, rows in cases.items()},
    }


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate matching on fixed, offline responses."
    )
    parser.add_argument("--split", choices=("tuning", "holdout", "all"), default="all")
    parser.add_argument("--auto-threshold", type=float)
    parser.add_argument("--review-threshold", type=float)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    has_override = args.auto_threshold is not None or args.review_threshold is not None
    if has_override and args.split != "tuning":
        parser.error("Threshold overrides are only allowed with --split tuning")
    try:
        thresholds = MatchThresholds(
            auto=FROZEN_THRESHOLDS.auto
            if args.auto_threshold is None
            else args.auto_threshold,
            review=FROZEN_THRESHOLDS.review
            if args.review_threshold is None
            else args.review_threshold,
        )
    except ValueError as exc:
        parser.error(str(exc))
    splits = ("tuning", "holdout") if args.split == "all" else (args.split,)
    report = json.dumps(
        build_report(splits, thresholds), ensure_ascii=False, indent=2, sort_keys=True
    )
    if args.output:
        args.output.write_text(report + "\n", encoding="utf-8")
    else:
        print(report)


if __name__ == "__main__":
    main()
