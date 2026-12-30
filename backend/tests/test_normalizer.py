import pytest

from app.matching.normalizer import (
    DurationUnit,
    Version,
    normalize_duration,
    normalize_text,
    normalize_track,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (" ＬＩＮＫＩＮ\u00a0  ＰＡＲＫ ", "linkin park"),
        ("Cafe\u0301\t—\n«DON’T»", 'café - "don\'t"'),
        ("Straße‐Ａ", "strasse-a"),
        ("ТЁПЛЫЙ\u2003ВЕЧЕР", "тёплый вечер"),
        ("‘ABC’\u202f−\u202f“DEF”", "'abc' - \"def\""),
        ("\t\n ", ""),
    ],
)
def test_text_normalization_and_idempotence(text: str, expected: str) -> None:
    assert normalize_text(text) == expected
    assert normalize_text(expected) == expected


@pytest.mark.parametrize("marker", ["feat.", "ft.", "featuring", "FEAT", "Ft"])
def test_normalizes_inline_featured_artist(marker: str) -> None:
    track = normalize_track(title=f"Song {marker} Guest", artists=["Main"])
    assert track.title == "song"
    assert track.artists == ("guest", "main")
    assert track.primary_artist == "main"
    assert track.featured_artists == ("guest",)


def test_combines_explicit_guest_credits_and_keeps_artist_groups() -> None:
    artists = ["Earth, Wind & Fire", "Guest One ft. Guest Two", "Guest One"]
    title = "Song [feat. Guest One & Guest Three] — Acoustic"
    track = normalize_track(
        title=title, artists=artists, duration=180.125, duration_unit="s"
    )
    assert track.title == "song"
    assert track.artists == (
        "earth, wind & fire",
        "guest one",
        "guest three",
        "guest two",
    )
    assert track.featured_artists == ("guest one", "guest three", "guest two")
    assert track.versions == {Version.ACOUSTIC}
    assert track.duration_ms == 180125
    assert track.original.title == title
    assert track.original.artists == tuple(artists)
    assert track.original.duration == 180.125
    assert track.original.duration_unit == "s"
    artists.clear()
    assert len(track.original.artists) == 3


def test_artist_comparison_ignores_order_and_duplicate_names() -> None:
    first = normalize_track(artists=["AC/DC", "Queen", "QUEEN"])
    second = normalize_track(artists=["queen", "ac/dc"])
    assert first.artists == second.artists == ("ac/dc", "queen")
    assert first.primary_artist == "ac/dc"
    assert second.primary_artist == "queen"
    assert normalize_track(artists="Queen").artists == ("queen",)


def test_spelling_variants_are_separate_from_comparison_names() -> None:
    track = normalize_track(artists=["Beyonce\u0301", "Мотылёк", "Йога"])
    assert track.artists == ("beyoncé", "йога", "мотылёк")
    assert track.artist_search_variants == ("beyonce", "мотылек")
    assert track.original.artists == ("Beyonce\u0301", "Мотылёк", "Йога")
    assert normalize_track(artists=["Beyonce"]).artists != track.artists[:1]
    assert (
        normalize_track(artists=["Москва"]).artists
        != normalize_track(artists=["Moskva"]).artists
    )


@pytest.mark.parametrize(
    ("number", "unit", "expected"),
    [
        (180125, "ms", 180125),
        (180.125, "s", 180125),
        (1.2345, "s", 1235),
        (1234.5, "ms", 1235),
        (0.0004, "s", None),
        (0, "ms", None),
        (-1, "ms", None),
        (float("inf"), "s", None),
        (float("nan"), "ms", None),
        (True, "ms", None),
        (None, "s", None),
    ],
)
def test_duration_uses_explicit_units_and_handles_missing_data(
    number: float | None, unit: DurationUnit, expected: int | None
) -> None:
    assert normalize_duration(number, unit=unit) == expected


@pytest.mark.parametrize(
    ("suffix", "version", "label"),
    [
        (" (Live at Wembley, 1985)", Version.LIVE, "live at wembley, 1985"),
        (" (Live 1985)", Version.LIVE, "live 1985"),
        (" [DJ A Remix]", Version.REMIX, "dj a remix"),
        (" – 2011 Remaster", Version.REMASTERED, "2011 remaster"),
        (" (Acoustic Version)", Version.ACOUSTIC, "acoustic version"),
        (" [Instrumental]", Version.INSTRUMENTAL, "instrumental"),
        (" (Radio Edit)", Version.RADIO_EDIT, "radio edit"),
        (" — Extended Mix", Version.EXTENDED_MIX, "extended mix"),
        (" (Sped-Up)", Version.SPED_UP, "sped-up"),
        (" (Slowed + Reverb)", Version.SLOWED, "slowed + reverb"),
        (" (Slowed and Reverb)", Version.SLOWED, "slowed and reverb"),
        (" (Demo 1999)", Version.DEMO, "demo 1999"),
        (" (Cover by Guest)", Version.COVER, "cover by guest"),
        (" [Clean Version]", Version.CLEAN, "clean version"),
        (" – Explicit", Version.EXPLICIT, "explicit"),
    ],
)
def test_detects_each_version_without_losing_its_label(
    suffix: str, version: Version, label: str
) -> None:
    track = normalize_track(title="Numb" + suffix)
    assert track.title == "numb"
    assert track.versions == {version}
    assert track.version_labels == (label,)
    assert track.original.title == "Numb" + suffix


def test_combined_versions_and_featured_artist_are_preserved() -> None:
    track = normalize_track(
        title="Song [Live, Acoustic] (feat. Guest) — Clean",
        version="2011 Remastered",
        explicit=True,
    )
    assert track.title == "song"
    assert track.versions == {
        Version.LIVE,
        Version.ACOUSTIC,
        Version.CLEAN,
        Version.REMASTERED,
        Version.EXPLICIT,
    }
    assert track.version_labels == ("live, acoustic", "clean", "2011 remastered")
    assert track.featured_artists == ("guest",)
    assert track.original.explicit is True
    assert track.original.version == "2011 Remastered"


@pytest.mark.parametrize(
    "title",
    [
        "Live Forever",
        "Cover Me",
        "Acoustic Dreams",
        "Song (Keep It Clean)",
        "Song — Live Your Life",
        "Song feat.",
    ],
)
def test_ordinary_title_words_are_retained(title: str) -> None:
    track = normalize_track(title=title)
    assert track.title == normalize_text(title)
    assert track.versions == set()
    assert not track.version_labels


def test_preserves_unclassified_version_and_does_not_infer_clean_from_false() -> None:
    track = normalize_track(
        title="Pause", version=" Anniversary Edition ", explicit=False
    )
    assert track.title == "pause"
    assert track.versions == set()
    assert track.version_labels == ("anniversary edition",)
    assert track.original.version == " Anniversary Edition "
    assert track.original.explicit is False


def test_missing_metadata_remains_missing() -> None:
    track = normalize_track()
    assert track.title is None
    assert track.artists == ()
    assert track.primary_artist is None
    assert track.duration_ms is None
    assert track.versions == set()
    assert track.original.title is None
    assert track.original.artists is None
    assert track.original.explicit is None


@pytest.mark.parametrize(
    "version",
    [
        "feat. Guest",
        "Prod. by Someone",
        "PROD SOMEONE",
        "из фильма «Пример»",
        "из сериала «Пример». Сезон 2",
        'From "Example 2" Soundtrack',
        "Страна на «Евровидении-2021»",
        "Some Band cover",
    ],
)
def test_release_notes_in_the_version_field_are_not_a_version(version: str) -> None:
    track = normalize_track(title="Song", artists=["Main", "Guest"], version=version)
    assert track.version_labels == ()
    assert track.versions == set()


def test_keeps_the_real_version_next_to_credits() -> None:
    track = normalize_track(
        title="Song", artists=["Main"], version="Radio Edit; feat. Guest"
    )
    assert track.version_labels == ("radio edit",)
    assert track.versions == {Version.RADIO_EDIT}
    assert track.artists == ("guest", "main")


@pytest.mark.parametrize(
    "title",
    [
        "Song - Prod. Someone",
        "Song (prod. by Someone)",
        "Song (feat. Guest) - Prod. Someone",
        "Song [prod. by Someone]",
        'Song - From "Example" Soundtrack',
    ],
)
def test_strips_credits_and_soundtrack_notes_from_titles(title: str) -> None:
    assert normalize_track(title=title, artists=["Main"]).title == "song"


@pytest.mark.parametrize(
    "title", ["Product (Production)", "Song - From Me", "Prod", "Из фильма"]
)
def test_keeps_ordinary_title_words(title: str) -> None:
    assert normalize_track(title=title).title == title.casefold()


def test_reads_hardstyle_from_both_places() -> None:
    title = normalize_track(title="Song - Hardstyle")
    field = normalize_track(title="Song", version="Hardstyle")
    assert title.title == field.title == "song"
    assert title.version_labels == field.version_labels == ("hardstyle",)
    assert title.versions == {Version.HARDSTYLE}
