from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = 'users'

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    display_name: Mapped[str] = mapped_column(String(80))
    password_hash: Mapped[str] = mapped_column(Text)


class AccountSession(Base):
    __tablename__ = 'account_sessions'

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Chat(Base):
    __tablename__ = 'chats'
    __table_args__ = (Index('ix_chats_owner_updated', 'owner_id', 'updated_at'),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    title: Mapped[str] = mapped_column(String(80))
    revision: Mapped[int] = mapped_column(server_default='0')
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Sticky minimal Route Tier reached by the chat (ADR-0004 п. 1); None before the first turn.
    route_tier: Mapped[str | None] = mapped_column(String(16))
    # In-Flight Lease (ADR-0001 п. 2): the send/escalate operation currently generating.
    in_flight_operation_id: Mapped[UUID | None]
    in_flight_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatTurn(Base):
    __tablename__ = 'chat_turns'
    __table_args__ = (UniqueConstraint('chat_id', 'position', name='uq_chat_turn_position'),)

    chat_id: Mapped[UUID] = mapped_column(
        ForeignKey('chats.id', ondelete='CASCADE'), primary_key=True
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int]
    user_content: Mapped[str] = mapped_column(Text)
    assistant_content: Mapped[str] = mapped_column(Text)


class TurnAttempt(Base):
    """Append-only provider call log (ADR-0004 п. 3-4); FK on chats so failed first turns stay."""

    __tablename__ = 'turn_attempts'
    __table_args__ = (
        UniqueConstraint('chat_id', 'turn_id', 'attempt_no', name='uq_turn_attempt_no'),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey('chats.id', ondelete='CASCADE'))
    owner_id: Mapped[UUID] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    turn_id: Mapped[UUID]
    # Client attempt_id of an escalation (idempotency key); None for auto attempts.
    operation_id: Mapped[UUID | None]
    attempt_no: Mapped[int]
    trigger: Mapped[str] = mapped_column(String(16))
    arm: Mapped[str] = mapped_column(String(16))
    policy_version: Mapped[str] = mapped_column(String(16))
    reasons: Mapped[str] = mapped_column(Text)
    decided_tier: Mapped[str] = mapped_column(String(16))
    served_tier: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(Text)
    fallback_from: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    latency_ms: Mapped[int]
    prompt_tokens: Mapped[int | None]
    completion_tokens: Mapped[int | None]
    cached_tokens: Mapped[int | None]
    cost_rub: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
