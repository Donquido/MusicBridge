import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Literal

DurationUnit = Literal["ms", "s"]

_PUNCTUATION = str.maketrans(
    {
        **dict.fromkeys("‐‑‒–—―−", "-"),
        **dict.fromkeys("‘’‚‛ʼ", "'"),
        **dict.fromkeys("“”„‟«»", '"'),
    }
)
_FEATURE_CREDIT = r"(?:featuring|feat|ft)(?:\.\s*|\s+)"
_FEATURE_START = re.compile(rf"^{_FEATURE_CREDIT}(?P<artists>.+)$")
_FEATURE_SEPARATOR = re.compile(rf"\s+{_FEATURE_CREDIT}(?=\S)")
_FEATURE_ARTIST_SEPARATOR = re.compile(r"\s*[,;]\s*|\s+&\s+")
# Producer credits and soundtrack or cover notes describe a release, not a recording.
_PRODUCER_CREDIT = re.compile(
    r"(?:^|\s+|\s*[,;]\s*)(?:prod(?:\.\s*|\s+)(?:by\s+)?|produced\s+by\s+)(?P<names>.+)$"
)
_PRODUCER_SEPARATOR = re.compile(r"\s*[,;]\s*|\s+(?:&|x|х|and|и)\s+")
_SOUNDTRACK_NOTE = re.compile(
    r'^из\s+(?:к/ф|м/ф|фильма|мультфильма|сериала|мультсериала|игры)\b|^from\s+"|'
    r"\bsoundtrack\b|евровидени|\beurovision\b"
)
_COVER_NOTE = re.compile(r"\S\s+cover$")
_BRACKET_SUFFIX = re.compile(r"\s*(?:\((?P<round>[^()]*)\)|\[(?P<square>[^\[\]]*)\])$")


class Version(StrEnum):
    LIVE = "live"
    REMIX = "remix"
    REMASTERED = "remastered"
    ACOUSTIC = "acoustic"
    INSTRUMENTAL = "instrumental"
    RADIO_EDIT = "radio_edit"
    EXTENDED_MIX = "extended_mix"
    SPED_UP = "sped_up"
    SLOWED = "slowed"
    HARDSTYLE = "hardstyle"
    DEMO = "demo"
    COVER = "cover"
    CLEAN = "clean"
    EXPLICIT = "explicit"


# Match edition labels, especially where a version word is also an ordinary title.
_VERSION_SEPARATOR = re.compile(r"\s*[,;]\s*|\s+[+/&]\s+")
_VERSION_PATTERNS = {
    Version.LIVE: r"^(?:\d{4}\s+)?live(?:$|\s+(?:at|from|in|on|version|recording|session|acoustic|\d{4})\b)|\b(?:acoustic live|live recording|live version|концертная версия)$",
    Version.REMIX: r"\b(?:remix|ремикс)(?:$|\s+(?:by|version|edit|\d{4})\b)",
    Version.REMASTERED: r"\b(?:remaster(?:ed)?|ремастер)\b",
    Version.ACOUSTIC: r"\b(?:acoustic|акустическая версия)(?:$|\s+(?:version|mix|live|session|recording)\b)",
    Version.INSTRUMENTAL: r"\b(?:instrumental|инструментальная версия)(?:$|\s+(?:version|mix|edit)\b)",
    Version.RADIO_EDIT: r"\b(?:radio\s+(?:edit|version|mix)|радиоверсия)\b",
    Version.EXTENDED_MIX: r"\bextended\s+(?:mix|edit|version)\b",
    Version.SPED_UP: r"\b(?:sped|speed(?:ed)?)\s*[- ]\s*up\b",
    Version.SLOWED: r"^slowed(?:$|\s+(?:down|version|mix|(?:and\s+)?reverb)\b)",
    Version.HARDSTYLE: r"\bhardstyle(?:$|\s+(?:remix|version|edit|mix)\b)",
    Version.DEMO: r"\b(?:demo|демо)(?:$|\s+(?:version|recording|mix|\d{4})\b)",
    Version.COVER: r"^(?:cover|кавер)(?:$|\s+(?:of|version|by)\b)",
    Version.CLEAN: r"^clean(?:$|\s+(?:version|edit|mix)\b)",
    Version.EXPLICIT: r"^explicit(?:$|\s+(?:version|edit|mix)\b)",
}
_VERSION_LABELS = {
    flag: re.compile(pattern) for flag, pattern in _VERSION_PATTERNS.items()
}


@dataclass(frozen=True)
class OriginalTrack:
    title: str | None
    artists: tuple[str, ...] | None
    duration: float | None
    duration_unit: DurationUnit
    version: str | None
    explicit: bool | None


@dataclass(frozen=True)
class NormalizedTrack:
    original: OriginalTrack
    title: str | None
    artists: tuple[str, ...]
    primary_artist: str | None
    featured_artists: tuple[str, ...]
    artist_search_variants: tuple[str, ...]
    duration_ms: int | None
    versions: frozenset[Version]
    version_labels: tuple[str, ...]
    producers: tuple[str, ...]


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).translate(_PUNCTUATION).casefold()
    return " ".join(unicodedata.normalize("NFKC", value).split())


def normalize_duration(
    duration: float | None, *, unit: DurationUnit = "ms"
) -> int | None:
    """Return rounded milliseconds, or None for a missing or invalid duration."""
    if unit not in {"ms", "s"}:
        raise ValueError("Duration unit must be 'ms' or 's'")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        return None
    value = Decimal(str(duration))
    if not value.is_finite() or value <= 0:
        return None
    if unit == "s":
        value *= 1000
    return int(value.to_integral_value(rounding=ROUND_HALF_UP)) or None


def _credit(value: str) -> tuple[str, list[str]]:
    leading_credit = _FEATURE_START.fullmatch(value)
    if leading_credit:
        return "", _FEATURE_ARTIST_SEPARATOR.split(leading_credit["artists"])
    parts = _FEATURE_SEPARATOR.split(value)
    return parts[0], [
        artist
        for group in parts[1:]
        for artist in _FEATURE_ARTIST_SEPARATOR.split(group)
    ]


def _version_flags(label: str) -> set[Version]:
    parts = _VERSION_SEPARATOR.split(label)
    return {
        flag
        for flag, pattern in _VERSION_LABELS.items()
        if any(pattern.search(part) for part in parts)
    }


def _label_parts(label: str) -> tuple[str, list[str], list[str]]:
    """Split a suffix or a version field into version text, guests and producers."""
    producers: list[str] = []
    if credit := _PRODUCER_CREDIT.search(label):
        producers = _PRODUCER_SEPARATOR.split(credit["names"])
        label = label[: credit.start()]
    version, guests = _credit(label.strip())
    if _SOUNDTRACK_NOTE.search(version) and not _version_flags(version):
        version = ""
    return version, guests, producers


def _title_parts(title: str) -> tuple[str, list[str], list[str], list[str]]:
    featured: list[str] = []
    labels: list[str] = []
    producers: list[str] = []
    while title:
        suffix = _BRACKET_SUFFIX.search(title)
        if suffix:
            base = title[: suffix.start()].strip()
            label = (suffix["round"] or suffix["square"] or "").strip()
        else:
            base, separator, label = title.rpartition(" - ")
            if not separator:
                break
        if not base:
            break

        version_label, guests, made_by = _label_parts(label)
        flags = _version_flags(version_label)
        credit_or_note = bool(label) and not version_label
        if not (flags or credit_or_note):
            break
        if flags:
            labels.append(version_label)
        featured.extend(guests)
        producers.extend(made_by)
        title = base

    title, guests = _credit(title)
    featured.extend(guests)
    return title.strip(), featured, list(reversed(labels)), producers


def _artist_search_variant(artist: str) -> str:
    # Search may lose accent distinctions. Keep the comparison name above intact.
    result = []
    latin = False
    for char in unicodedata.normalize("NFD", artist.replace("ё", "е")):
        if unicodedata.combining(char):
            if not latin:
                result.append(char)
            continue
        latin = unicodedata.name(char, "").startswith("LATIN ")
        result.append(char)
    return unicodedata.normalize("NFC", "".join(result))


def normalize_track(
    *,
    title: str | None = None,
    artists: Sequence[str] | None = None,
    duration: float | None = None,
    duration_unit: DurationUnit = "ms",
    version: str | None = None,
    explicit: bool | None = None,
) -> NormalizedTrack:
    """Prepare comparison fields while retaining the original metadata."""
    source_artists = (
        (artists,)
        if isinstance(artists, str)
        else tuple(artists)
        if artists is not None
        else None
    )
    original = OriginalTrack(
        title, source_artists, duration, duration_unit, version, explicit
    )
    title, featured, labels, producers = _title_parts(normalize_text(title or ""))
    # The version field may hold several notes, such as "Radio Edit; feat. X".
    version_notes = []
    for part in normalize_text(version or "").split(";"):
        note, guests, made_by = _label_parts(part.strip())
        featured.extend(guests)
        producers.extend(made_by)
        if note and not _COVER_NOTE.search(note):
            version_notes.append(note)
    main_credits = []
    for artist in original.artists or ():
        main, guests = _credit(normalize_text(artist))
        if main:
            main_credits.append(main)
        featured.extend(guests)

    comparison_artists = tuple(
        sorted(set(main_credits).union(artist for artist in featured if artist))
    )
    variants = {_artist_search_variant(artist) for artist in comparison_artists}
    if version_notes:
        labels.append("; ".join(version_notes))
    versions = set().union(*(_version_flags(label) for label in labels))
    if explicit is True:
        versions.add(Version.EXPLICIT)

    return NormalizedTrack(
        original=original,
        title=title or None,
        artists=comparison_artists,
        primary_artist=main_credits[0] if main_credits else None,
        featured_artists=tuple(sorted({artist for artist in featured if artist})),
        artist_search_variants=tuple(sorted(variants.difference(comparison_artists))),
        duration_ms=normalize_duration(duration, unit=duration_unit),
        versions=frozenset(versions),
        version_labels=tuple(dict.fromkeys(labels)),
        producers=tuple(sorted({name for name in producers if name})),
    )
