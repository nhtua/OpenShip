import uuid

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from ..auth.models import Base

# Ensure runs table is in metadata before defining Message FK
from ..runs.models import Run  # noqa: F401


class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    title = Column(String(255), default="New Conversation")
    #: Server-assigned runtime generation marker. NULL means "old conversation":
    # never backfilled by the migration and never accepted from a client, so an
    # existing row keeps its own value. The creation door writes exactly the
    # generation in ``runs/sessions/eligibility.py``; no client schema carries
    # this field, so an update can never set it.
    agent_runtime = Column(String(32), nullable=True, default="v6-native-1")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now())
    archived_at = Column(DateTime(timezone=True), nullable=True)
    next_event_sequence = Column(Integer, nullable=False, server_default="0")

    __table_args__ = (
        Index("uq_conversations_project_id", "project_id", "id", unique=True),
    )


class Message(Base):
    __tablename__ = "messages"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    role = Column(String(20), nullable=False)
    message_kind = Column(String(24), nullable=False, server_default="primary")
    content = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index(
            "ix_messages_run_id_role", "run_id", "role", unique=True,
            sqlite_where=text("run_id IS NOT NULL AND message_kind = 'primary'"),
            postgresql_where=text("run_id IS NOT NULL AND message_kind = 'primary'"),
        ),
    )
