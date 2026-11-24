import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from ...auth.models import Base


class ConversationSession(Base):
    __tablename__ = "conversation_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = Column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    project_id = Column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    epoch = Column(Integer, nullable=False)
    graph_version = Column(Integer, nullable=False)
    state_version = Column(Integer, nullable=False)
    accepted_head_id = Column(UUID(as_uuid=True), nullable=True)
    accepted_checkpoint_id = Column(String(255), nullable=True)
    accepted_checkpoint_digest = Column(String(64), nullable=True)
    input_frontier = Column(Integer, nullable=False, server_default="0")
    status = Column(String(24), nullable=False, server_default="active")
    owner_run_id = Column(UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL"))
    owner_fence = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    @property
    def thread_id(self):
        """The stable checkpoint thread is the session's ownable identity."""
        return self.id

    __table_args__ = (
        UniqueConstraint("conversation_id", "epoch", name="uq_conversation_session_epoch"),
        Index("ix_conversation_sessions_project_id", "project_id"),
        CheckConstraint("epoch >= 1", name="ck_conversation_sessions_epoch"),
        CheckConstraint("graph_version = 6", name="ck_conversation_sessions_graph_version"),
        CheckConstraint("state_version IN (1, 2)", name="ck_conversation_sessions_state_version"),
        CheckConstraint("input_frontier >= 0", name="ck_conversation_sessions_input_frontier"),
    )


class SessionCheckpointReceipt(Base):
    __tablename__ = "session_checkpoint_receipts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id = Column(
        UUID(as_uuid=True), ForeignKey("conversation_sessions.id", ondelete="CASCADE"), nullable=False
    )
    parent_checkpoint_id = Column(String(255), nullable=True)
    checkpoint_id = Column(String(255), nullable=False)
    write_digest = Column(String(64), nullable=False)
    checkpoint_digest = Column(String(64), nullable=False)
    accepted_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint(
            "session_id", "parent_checkpoint_id", "checkpoint_id", "write_digest",
            name="uq_session_checkpoint_receipt_identity",
        ),
        Index("ix_session_checkpoint_receipts_session", "session_id"),
    )


class SessionEntry(Base):
    """Ordered provenance/reference index; payloads remain in their owning stores."""

    __tablename__ = "session_entries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id = Column(
        UUID(as_uuid=True), ForeignKey("conversation_sessions.id", ondelete="CASCADE"), nullable=False
    )
    stable_id = Column(String(255), nullable=False)
    sequence = Column(Integer, nullable=False)
    provenance = Column(String(64), nullable=False)
    reference_type = Column(String(64), nullable=True)
    reference_id = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("session_id", "stable_id", name="uq_session_entries_stable_id"),
        UniqueConstraint("session_id", "sequence", name="uq_session_entries_sequence"),
        CheckConstraint("sequence >= 0", name="ck_session_entries_sequence"),
    )


class SessionStageRecord(Base):
    __tablename__ = "session_stage_records"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id = Column(
        UUID(as_uuid=True), ForeignKey("conversation_sessions.id", ondelete="CASCADE"), nullable=False
    )
    stage_key = Column(String(255), nullable=False)
    digest = Column(String(64), nullable=False)
    result_reference = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("session_id", "stage_key", "digest", name="uq_session_stage_key_digest"),
        Index("ix_session_stage_records_session", "session_id"),
    )
