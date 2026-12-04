from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.credentials import decrypt_credentials, encrypt_credentials
from app.database.models import Connection


def create_connection(
    session: Session,
    *,
    provider: str,
    external_user_id: str,
    credentials: bytes,
    display_name: str | None = None,
) -> Connection:
    connection = Connection(
        provider=provider,
        external_user_id=external_user_id,
        display_name=display_name,
        encrypted_credentials=encrypt_credentials(credentials),
    )
    session.add(connection)
    return connection


def get_connection(
    session: Session, provider: str, external_user_id: str
) -> Connection | None:
    return session.scalars(
        select(Connection).filter_by(
            provider=provider, external_user_id=external_user_id
        )
    ).one_or_none()


def read_credentials(connection: Connection) -> bytes:
    return decrypt_credentials(connection.encrypted_credentials)
