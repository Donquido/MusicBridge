from typing import Literal

from pydantic import BaseModel, Field


class Artist(BaseModel):
    name: str


class Image(BaseModel):
    url: str


class Album(BaseModel):
    name: str | None = None
    images: list[Image] | None = None


class SpotifyTrack(BaseModel):
    id: str | None = None
    type: Literal["track"] | None = None
    is_local: bool = False
    album: Album | None = None
    explicit: bool | None = None
    name: str | None = None
    uri: str | None = None
    is_playable: bool | None = None
    artists: list[Artist] = Field(default_factory=list)
    duration_ms: int | None = None
    external_ids: dict[str, str] | None = None
    external_urls: dict[str, str] = Field(default_factory=dict)
    restrictions: dict[str, str] | None = None

    @property
    def isrc(self) -> str | None:
        return (self.external_ids or {}).get("isrc")

    def summary(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "uri": self.uri,
            "artists": [artist.name for artist in self.artists],
            "duration_ms": self.duration_ms,
            "external_ids_isrc": self.isrc,
            "is_playable": self.is_playable,
            "restriction": (self.restrictions or {}).get("reason"),
            "url": self.external_urls.get("spotify"),
        }


class TrackPage(BaseModel):
    items: list[SpotifyTrack]
    next: str | None = None


class SearchResult(BaseModel):
    tracks: TrackPage
