from datetime import datetime

from sqlalchemy import UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Connection(Base):
    __tablename__ = "connections"
    __table_args__ = (
        UniqueConstraint("provider", "external_user_id", name="uq_connections_account"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str]
    external_user_id: Mapped[str]
    display_name: Mapped[str | None]
    encrypted_credentials: Mapped[bytes] = mapped_column(deferred=True)
    created_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )
