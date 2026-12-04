from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.database.credentials import encrypt_credentials
from app.database.models import Connection
from app.database.queries import create_connection, get_connection, read_credentials
from app.providers import yandex

router = APIRouter(prefix="/api/connections", tags=["connections"])


class YandexToken(BaseModel):
    token: SecretStr

    @field_validator("token")
    @classmethod
    def validate_token(cls, value: SecretStr) -> SecretStr:
        token = value.get_secret_value().strip()
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("An OAuth token is required")
        return SecretStr(token)


class ConnectionInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    provider: str
    external_user_id: str
    display_name: str | None


def _active_connection(session: Session, connection_id: int) -> Connection:
    connection = session.get(Connection, connection_id)
    if (
        connection is None
        or connection.provider != yandex.PROVIDER
        or not connection.encrypted_credentials
    ):
        raise ApiError(404, "connection_not_found")
    return connection


@router.get("")
def list_connections(request: Request) -> list[ConnectionInfo]:
    with Session(request.app.state.database_engine) as session:
        connections = session.scalars(
            select(Connection)
            .where(
                Connection.provider == yandex.PROVIDER,
                Connection.encrypted_credentials != b"",
            )
            .order_by(Connection.id)
        )
        return [ConnectionInfo.model_validate(connection) for connection in connections]


@router.post("/yandex")
def connect_yandex(body: YandexToken, request: Request) -> ConnectionInfo:
    token = body.token.get_secret_value()
    account = yandex.get_account(token)
    try:
        with Session(request.app.state.database_engine) as session, session.begin():
            connection = get_connection(
                session, yandex.PROVIDER, account.external_user_id
            )
            if connection is None:
                connection = create_connection(
                    session,
                    provider=yandex.PROVIDER,
                    external_user_id=account.external_user_id,
                    credentials=token.encode(),
                    display_name=account.display_name,
                )
                session.flush()
            else:
                if connection.encrypted_credentials:
                    read_credentials(connection)
                connection.encrypted_credentials = encrypt_credentials(token.encode())
                connection.display_name = account.display_name
            return ConnectionInfo.model_validate(connection)
    except IntegrityError:
        raise ApiError(409, "connection_conflict") from None


@router.get("/{connection_id}/collections")
def list_collections(connection_id: int, request: Request) -> list[yandex.Collection]:
    with Session(request.app.state.database_engine) as session:
        connection = _active_connection(session, connection_id)
        token = read_credentials(connection).decode()
        external_user_id = connection.external_user_id
    return yandex.get_collections(token, external_user_id)


@router.delete("/{connection_id}", status_code=204)
def disconnect(connection_id: int, request: Request) -> Response:
    with Session(request.app.state.database_engine) as session, session.begin():
        connection = _active_connection(session, connection_id)
        # Clear the token while keeping old migration foreign keys valid.
        connection.encrypted_credentials = b""
    return Response(status_code=204)
