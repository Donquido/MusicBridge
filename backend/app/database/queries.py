from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Connection, Match, PlaylistItem, Track


def get_connection(
    session: Session, provider: str, external_user_id: str
) -> Connection | None:
    return session.scalars(
        select(Connection).filter_by(
            provider=provider, external_user_id=external_user_id
        )
    ).one_or_none()


def get_track(session: Session, provider: str, source_id: str) -> Track | None:
    return session.scalars(
        select(Track).filter_by(provider=provider, source_id=source_id)
    ).one_or_none()


def get_match(session: Session, migration_id: int, track_id: int) -> Match | None:
    return session.scalars(
        select(Match).filter_by(migration_id=migration_id, track_id=track_id)
    ).one_or_none()


def list_playlist_items(
    session: Session, playlist_id: int, *, offset: int = 0, limit: int = 100
) -> Sequence[PlaylistItem]:
    return session.scalars(
        select(PlaylistItem)
        .where(PlaylistItem.playlist_id == playlist_id)
        .order_by(PlaylistItem.position)
        .offset(offset)
        .limit(limit)
    ).all()
