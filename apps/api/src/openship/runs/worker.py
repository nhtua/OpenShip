# ruff: noqa: BLE001, S110
# Worker supervision is deliberately broad: a run whose heartbeat, cleanup, or
# reconciliation failed must not stop the worker from serving the next one,
# and each site records what it could not do.
"""Worker entry point for processing queued chat turns.

Claims jobs with lease-based ownership, executes the LangGraph chat turn
through the configuration the run pinned, and finalizes the run with fence-
based optimistic concurrency control.
"""

import asyncio
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import create_engine, func, or_
from sqlalchemy.orm import sessionmaker

from ..artifacts.filesystem import ArtifactStorageError
from ..artifacts.maintenance import configured_store
from ..capabilities.contracts import (
    AuthorizationContext,
    PublishedToolResult,
    ToolInvocationContext,
    decode_execution_config,
)
from ..chat.models import Conversation, Message
from ..config import settings
from ..connectors.blockers import park_connector_wait
from ..connectors.readiness import preflight_connector_references
from ..execution.availability import (
    refresh_tool_availability,
)
from ..execution.gateway import ToolGateway
from ..providers.attempts import DatabaseAttemptRecorder
from ..providers.control import InvocationControl
from ..providers.credentials import credential_value
from ..providers.errors import ProviderError
from ..providers.runner import authorize_current_profile
from ..runs.schemas import _model_projection
from ..runs.service import bind_run_model_config
from ..sandboxes.profiles import startup_catalog
from ..workspace.factory import build_workspace_store
from ..workspace.store import WorkspaceStoreError
from .dispatch import UnsupportedGraphVersion, resolve_graph
from .graph import ModelResult
from .models import ACTIVE_RUN_STATUSES, ProviderAttempt, Run, RunJob
from .queue import (
    begin_execution_window,
    claim_next,
    finalize,
    mark_provider_started,
    reconcile_expired,
    renew,
)
from .sessions.reconcile import DispatchReconciliation
from .titles import (
    TITLE_PROMPT_SUFFIX,
    clean_title,
    extract_title_from_response,
    fallback_title,
    remove_title_from_response,
)

logger = logging.getLogger("worker")

#: Built in __init__ when the caller did not say which checkpointer to use.
_INSTALLATION = object()

#: The run status a normalized provider failure shows.
_OUTCOME = {"budget_exceeded": "timed_out", "cancelled": "cancelled"}

#: The usage record a run keeps: provider counts, plus what old consumers read.
USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
    "reasoning_tokens",
)
USAGE_SCHEMA_VERSION = 1


def _run_outcome(error_code: str) -> str:
    """The run status a normalized provider failure shows."""
    return _OUTCOME.get(error_code, "failed")


def _conversation_history(
    db,
    *,
    conversation,
    user_msg,
    run,
    admitted_context_ids: tuple,
):
    """The prior messages this run may read, in durable order.

    A pinned snapshot admits only its recorded context, except for replies
    bound to this run's clarification: those arrived after the pin and are
    still the turn the run must answer.
    """
    from .inbox.models import ConversationInboxEntry

    not_admitted = db.query(ConversationInboxEntry.message_id).filter(
        ConversationInboxEntry.conversation_id == conversation.id,
        ConversationInboxEntry.status.in_(("awaiting", "queued", "failed")),
    )
    history_query = db.query(Message).filter(
        Message.conversation_id == conversation.id,
        Message.id != user_msg.id,
        ~Message.id.in_(not_admitted),
    )
    if admitted_context_ids:
        if user_msg.id not in admitted_context_ids:
            raise ProviderError("configuration_error")
        clarification_reply_ids = db.query(Message.id).filter(
            Message.run_id == run.id,
            Message.message_kind == "clarification_reply",
        )
        history_query = history_query.filter(
            or_(
                Message.id.in_(admitted_context_ids),
                Message.id.in_(clarification_reply_ids),
            )
        )
    elif run.graph_version == 5:
        # Historical v5 runs did not always pin message IDs. Never let
        # messages submitted after that run become its context on replay.
        history_query = history_query.filter(Message.created_at < user_msg.created_at)
    return history_query.order_by(Message.created_at.asc(), Message.id.asc()).all()


def _chat_system_prompt(
    *, is_first: bool, preferred_search_kind: str | None = None
) -> str:
    if preferred_search_kind in {"brave", "tavily"}:
        preferred_name = "Brave" if preferred_search_kind == "brave" else "Tavily"
        search_guidance = (
            f"For automatic searches, use {preferred_name} Search first because it is the project's "
            "default. If that search returns an error, retry with another available search provider. "
            "Do not repeat an equivalent successful search through another provider unless the user "
            "asks to compare providers. Explicit manual connector selections take precedence."
        )
    else:
        search_guidance = (
            "When equivalent search tools from different providers are available, choose one provider "
            "and use its results. If the chosen provider returns an error, retry with another available "
            "search provider. Do not repeat an equivalent successful search through another provider "
            "unless the user asks to compare providers."
        )
    system_content = (
        "You are OpenShip, an AI DevOps co-pilot. Help users with infrastructure, deployment, "
        "and operations tasks. Be concise and practical. "
        f"{search_guidance}"
    )
    if is_first:
        system_content += TITLE_PROMPT_SUFFIX
    return system_content


def _terminal_model(job, run) -> dict | None:
    """The safe provider summary a terminal event carries.

    A terminal event has to be readable on its own: a conversation whose
    events were pruned by retention still has to say which profile a run was
    pinned to and which model answered. The run's own record is what says
    that, so the summary is projected from it and from the attempts it made -
    never from the events that may already be gone.
    """
    attempts = job.query(ProviderAttempt).filter(ProviderAttempt.run_id == run.id).all()
    summary = _model_projection(run.model_configuration, attempts)
    return summary.model_dump(mode="json") if summary is not None else None


def _usage_record(usage) -> dict | None:
    """A run's own usage as JSON text, schema-versioned, never an invention.

    ``estimated`` is kept for old consumers and means the provider's totals
    are incomplete, not that any value was estimated here.
    """
    if usage is None:
        return None
    record = {name: usage.get(name) for name in USAGE_FIELDS}
    record["schema_version"] = USAGE_SCHEMA_VERSION
    reported = [
        name
        for name in ("input_tokens", "output_tokens", "total_tokens")
        if record[name] is not None
    ]
    record["estimated"] = len(reported) < 3
    return record


class Supervision:
    """The stop signal one job's model turn obeys, and why it was set."""

    def __init__(self):
        self._stop = threading.Event()
        self._lease_lost = threading.Event()
        self._wakeup = threading.Condition()
        self._wake_pending = False

    def stop(self) -> bool:
        return self._stop.is_set()

    def lease_lost(self) -> bool:
        return self._lease_lost.is_set()

    def wake(self) -> None:
        """Request an immediate authoritative ownership check."""
        with self._wakeup:
            self._wake_pending = True
            self._wakeup.notify_all()

    def wait_for_wakeup(self, timeout: float) -> bool:
        """Wait for a control hint without losing a concurrent wake signal."""
        with self._wakeup:
            if not self._wake_pending and not self.stop():
                self._wakeup.wait(timeout)
            signaled = self._wake_pending
            self._wake_pending = False
            return signaled

    def interrupt(self) -> None:
        self._stop.set()
        self.wake()

    def deny_lease(self) -> None:
        """A denied heartbeat or failed ownership check stops the turn."""
        self._stop.set()
        self._lease_lost.set()
        self.wake()


class Worker:
    """A chat turn worker that claims and executes queued jobs."""

    def __init__(
        self,
        worker_id: str | None = None,
        session_factory=None,
        checkpointer=_INSTALLATION,
        refresh_availability_during_run: bool = True,
    ):
        if worker_id is None:
            worker_id = f"worker-{uuid.uuid4().hex[:8]}"
        self.worker_id = worker_id
        self.running = True
        self._closed = False
        #: The worker's reading of this run's dispatch ledger, set once per job.
        self.v6_dispatch_reconciliation = None
        self._checkpointer_injected = checkpointer is not _INSTALLATION
        self.refresh_availability_during_run = refresh_availability_during_run
        # Load the mounted snapshot once per process, and only when enabled
        # mapping or deployment selection actually needs it.
        self.profile_catalog = startup_catalog(settings_obj=settings)

        # Set up database connection
        self.engine = create_engine(settings.database_url)
        self.Session = session_factory or sessionmaker(bind=self.engine)

        # Set up checkpointer
        self.checkpointer = None
        self._checkpointer_ctx = None
        if checkpointer is not _INSTALLATION:
            self.checkpointer = checkpointer
        else:
            try:
                from langgraph.checkpoint.postgres import PostgresSaver
                from psycopg.conninfo import make_conninfo

                # from_conn_string takes only the connection string: the pool
                # keyword arguments this installation once passed are not part
                # of the saver's API, and passing them left every worker
                # without a checkpointer at all.
                # psycopg accepts a PostgreSQL URI, not SQLAlchemy's
                # postgresql+psycopg / postgresql+psycopg2 driver scheme.
                # Build libpq connection info from parsed fields so query
                # options and credentials keep their original encoding.
                checkpoint_url = settings.database_url
                if self.engine.dialect.name == "postgresql":
                    connection_fields = self.engine.url.translate_connect_args(
                        username="user", database="dbname"
                    )
                    connection_fields.update(self.engine.url.query)
                    checkpoint_url = make_conninfo(**connection_fields)
                context = PostgresSaver.from_conn_string(checkpoint_url)
                self.checkpointer = context.__enter__()
                self._checkpointer_ctx = context
                # The saver's tables are what make a thread resumable; without
                # this the graph silently has nowhere to write a checkpoint.
                if self.engine.dialect.name == "postgresql":
                    import psycopg

                    # Saver setup runs DDL outside our SQLAlchemy transaction.
                    # Serialize independent slots/processes on a separate
                    # autocommit connection; closing it also releases the lock
                    # if setup raises. Each saver keeps its own connection.
                    with psycopg.connect(
                        checkpoint_url,
                        autocommit=True,
                        connect_timeout=5,
                        application_name="openship-checkpointer-setup",
                    ) as setup_guard:
                        # A blocking lock statement would leave a transaction
                        # open while waiting. Saver's concurrent-index DDL can
                        # itself wait for that transaction, deadlocking startup.
                        # Try in short autocommit statements on this slot thread.
                        deadline = time.monotonic() + 30
                        while not setup_guard.execute(
                            "SELECT pg_try_advisory_lock(5716001871110882128)"
                        ).fetchone()[0]:
                            if time.monotonic() >= deadline:
                                raise RuntimeError("checkpointer setup lock timed out")
                            time.sleep(0.05)
                        self.checkpointer.setup()
                else:
                    self.checkpointer.setup()
                logger.info("Checkpointer initialized")
            except Exception as e:
                logger.warning(f"Failed to initialize checkpointer: {e}")
                context, self._checkpointer_ctx = self._checkpointer_ctx, None
                if context is not None:
                    try:
                        context.__exit__(None, None, None)
                    except Exception:
                        logger.warning(
                            "Failed to close checkpointer after setup failure"
                        )
                self.checkpointer = None

        logger.info(f"Worker {self.worker_id} initialized")

    def _v6_saver_context(self, session, claim):
        """Use a guarded saver in production; explicit injected savers are fixtures."""
        from contextlib import nullcontext

        if self._checkpointer_injected:
            if self.checkpointer is None:
                raise ProviderError("configuration_error")
            return nullcontext(self.checkpointer)
        if self.checkpointer is None:
            raise ProviderError(
                "configuration_error",
                safe_message="Conversation v6 requires its guarded durable checkpointer.",
            )

        @contextmanager
        def guarded():
            import psycopg
            from psycopg.conninfo import make_conninfo

            from .sessions.checkpointer import GuardedPostgresSaver
            from .sessions.ownership import SessionOwner

            fields = self.engine.url.translate_connect_args(username="user", database="dbname")
            fields.update(self.engine.url.query)
            fields.setdefault("connect_timeout", "5")
            fields.setdefault("application_name", "openship-conversation-v6")
            connection = None
            try:
                connection = psycopg.connect(
                    make_conninfo(**fields),
                    autocommit=True,
                )
                saver = GuardedPostgresSaver(
                    connection,
                    owner=SessionOwner(session.id, session.epoch, claim.run_id, claim.fence),
                )
            except Exception:
                if connection is not None:
                    connection.close()
                raise ProviderError(
                    "configuration_error",
                    safe_message="The guarded conversation checkpointer could not be opened.",
                ) from None
            try:
                yield saver
            except psycopg.Error:
                raise ProviderError(
                    "configuration_error",
                    safe_message="The guarded conversation checkpointer operation failed.",
                ) from None
            finally:
                connection.close()

        return guarded()

    def _v6_runtime_factory(
        self,
        *,
        claim,
        run,
        conversation,
        execution,
        model_config,
        deadline,
        supervision,
        recorder,
    ):

        from ..providers.runner import run_model_turn
        from .budget import RunBudget
        from .sessions.ownership import SessionOwner
        from .sessions.runtime import SessionRuntime

        def create():
            from .sessions.models import ConversationSession
            from .tasks.models import TaskRunBinding
            from .tasks.v6_state import task_for_run

            with self.Session() as db:
                session = db.get(ConversationSession, run.session_id)
                if (
                    session is None
                    or session.owner_run_id != run.id
                    or session.owner_fence != claim.fence
                    or session.epoch != execution.session_epoch
                ):
                    raise ProviderError("lease_lost")
                episode_run_ids: tuple[uuid.UUID, ...] = ()
                task = task_for_run(db, run.id)
                if task is not None:
                    binding_run_ids = (
                        row[0]
                        for row in db.query(TaskRunBinding.run_id)
                        .filter(TaskRunBinding.task_id == task.id)
                        .all()
                    )
                    episode_run_ids = tuple(
                        sorted({task.run_id, *binding_run_ids}, key=str)
                    )

            control = InvocationControl(
                deadline=deadline,
                clock=time.monotonic,
                stop=supervision.stop,
            )

            # The v6 task path dispatches plan steps through the same gateway
            # and tool-invocation authority the v5 agent lane uses; the
            # conversation graph owns which call it asks for.
            tool_context = self._tool_context(claim, run, conversation, execution)
            gateway = ToolGateway(self.Session)

            budget = RunBudget(self.Session, claim, model_config.limits, execution)

            def model_turn(request):
                # One run-wide ordinal across stages, read from the durable
                # attempts so a resumed worker continues the count. The pinned
                # primary-only config keeps a stage from straying to a fallback
                # the node never reasoned about.
                with self.Session() as db:
                    last = (
                        db.query(func.max(ProviderAttempt.model_turn_ordinal))
                        .filter(ProviderAttempt.run_id == run.id)
                        .scalar()
                    )
                recorder.last_attempt_id = None
                result = asyncio.run(
                    run_model_turn(
                        request,
                        model_config.model_copy(update={"fallbacks": ()}),
                        control,
                        recorder,
                        authorize_profile=authorize_current_profile,
                        budget=budget,
                        model_turn_ordinal=0 if last is None else last + 1,
                    )
                )
                clients.last_attempt_id = recorder.last_attempt_id
                return result

            class Clients:
                last_attempt_id = None
                # Every v6 model stage is one bounded budgeted turn; the node,
                # not the client, decides what a turn means.
                interpret = staticmethod(model_turn)
                draft_plan = staticmethod(model_turn)
                step_turn = staticmethod(model_turn)
                assess_next = staticmethod(model_turn)
                diagnose_failure = staticmethod(model_turn)
                synthesize_answer = staticmethod(model_turn)
                answer = staticmethod(model_turn)

                @staticmethod
                def validate_decision(request_id, decision):
                    # The wait node resumes an episode only through a committed
                    # decision: the resume value must name this exact wait's
                    # request, and that request's durable row must no longer be
                    # open, so a fresh or forged resume never re-enters the graph.
                    # The row belongs to the run that PARKED the wait; the run
                    # resuming it is the recorded successor, so the lineage the
                    # door accepts is the decision's own run or the run its
                    # ``resuming_run_id`` authorizes -- never another lineage's.
                    from .tasks.models import TaskDecisionRecord

                    if decision is None or str(decision) != str(request_id):
                        return False
                    with self.Session() as db:
                        rows = (
                            db.query(TaskDecisionRecord)
                            .filter(
                                (TaskDecisionRecord.run_id == run.id)
                                | (TaskDecisionRecord.resuming_run_id == run.id)
                            )
                            .all()
                        )
                    return any(
                        row.state != "open"
                        and str(row.request_id) == str(request_id)
                        for row in rows
                    )

                @staticmethod
                def publish(response):
                    from .transcript import commit_public_response
                    with self.Session() as db:
                        entry = commit_public_response(
                            db,
                            session_id=run.session_id,
                            conversation_id=run.conversation_id,
                            run_id=run.id,
                            response=response,
                            input_frontier=execution.input_frontier,
                        )
                        db.commit()
                        return entry

                @staticmethod
                def dispatch(
                    *,
                    logical_call_id,
                    ref,
                    arguments,
                    inputs,
                    task_step_context=None,
                ):
                    # The one effect door for a plan step: the maintained
                    # gateway under this run's live fence. The node owns which
                    # call it asks for; nothing here admits a capability the
                    # pinned snapshot lacks.
                    published = asyncio.run(
                        gateway.execute_tool(
                            claim=claim,
                            context=tool_context,
                            logical_call_id=logical_call_id,
                            ref=ref,
                            arguments=arguments,
                            inputs=inputs,
                            task_step_context=task_step_context,
                            control=control,
                        )
                    )
                    return published.model_dump(mode="json")

            clients = Clients()
            return SessionRuntime(
                owner=SessionOwner(session.id, session.epoch, claim.run_id, claim.fence),
                claim=claim,
                execution=execution,
                model_config=model_config,
                session_factory=self.Session,
                clients=clients,
                run_id=run.id,
                episode_run_ids=episode_run_ids,
            )

        return create

    @staticmethod
    def _v6_checkpoint_disposition(snapshot) -> str:
        """Separate a pending human interrupt from unfinished graph recovery."""
        if any(getattr(task, "interrupts", ()) for task in getattr(snapshot, "tasks", ())):
            return "interrupt"
        if getattr(snapshot, "next", ()):
            return "recover"
        return "new_input"

    @staticmethod
    def _begin_v6_execution_window(
        db, claim, *, run_timeout_seconds: float, graph_thread_id: str
    ):
        deadline_seconds = max(1.0, min(3600.0, run_timeout_seconds))
        return begin_execution_window(
            db,
            claim,
            deadline_seconds=deadline_seconds,
            graph_thread_id=graph_thread_id,
        )

    @staticmethod
    def _v6_committed_operation_ids(graph_state) -> set[uuid.UUID]:
        """The operation identities the durable graph state already references."""
        committed: set[uuid.UUID] = set()
        for entry in (graph_state or {}).get("entries") or ():
            provenance = entry.get("provenance") or {}
            raw = provenance.get("operation_id")
            if raw is None:
                continue
            try:
                committed.add(uuid.UUID(str(raw)))
            except (ValueError, TypeError, AttributeError):
                logger.warning(
                    "[worker] A committed conversation entry names an unreadable operation"
                )
        return committed

    def _reconcile_v6_unsettled_dispatch(self, job, *, run_id, graph_state) -> DispatchReconciliation:
        """One reading of this run's dispatch ledger, as an honest disposition.

        The operations are the ones the ledger holds for this run, mapped through
        the reconciliation's own vocabulary; the committed identities are the
        ones the durable graph state already references. A dispatch neither
        committed nor settled is uncertain, and nothing here writes, charges or
        dispatches: the charged attempt keeps its one settlement and Task 15
        owns any recovery choice.
        """
        from ..execution.models import ToolOperation
        from .sessions.reconcile import (
            DispatchRecord,
            operation_dispatch_status,
            reconcile_pending_dispatch,
        )

        dispatches = []
        for operation in job.query(ToolOperation).filter_by(run_id=run_id).all():
            status = operation_dispatch_status(operation.status)
            if status is None:
                continue
            dispatches.append(
                DispatchRecord(operation_id=operation.id, status=status)
            )
        outcome = reconcile_pending_dispatch(
            tuple(dispatches),
            committed_operation_ids=self._v6_committed_operation_ids(graph_state),
        )
        if outcome.uncertain:
            logger.warning(
                "[%s] Run %s keeps %s dispatch(es) unsettled: uncertain, never repeated or repaired",
                self.worker_id,
                run_id,
                len(outcome.uncertain),
            )
        return outcome

    @staticmethod
    def _v6_published_entry_id(graph_state, response: str) -> uuid.UUID:
        """Resolve the explicit publication identity, with a narrow old-state fallback."""
        raw_id = graph_state.get("published_entry_id")
        entries = graph_state.get("entries") or ()
        if raw_id:
            try:
                entry_id = uuid.UUID(str(raw_id))
            except (ValueError, TypeError, AttributeError) as invalid:
                raise ProviderError("invalid_response", safe_message="The published answer identity is invalid.", cause=invalid) from invalid
            if any(
                str(entry.get("id")) == str(entry_id)
                and (entry.get("message") or {}).get("role") == "assistant"
                for entry in entries
            ):
                return entry_id
            raise ProviderError("invalid_response", safe_message="The published answer identity is missing from conversation state.")
        assistant_entries = [
            entry for entry in entries
            if (entry.get("message") or {}).get("role") == "assistant"
        ]
        if len(assistant_entries) == 1:
            try:
                return uuid.UUID(str(assistant_entries[0]["id"]))
            except (KeyError, ValueError, TypeError, AttributeError) as invalid:
                raise ProviderError("invalid_response", safe_message="The published answer identity is invalid.", cause=invalid) from invalid
        raise ProviderError(
            "invalid_response",
            safe_message="The worker could not identify exactly one published assistant entry.",
        )

    def _v6_wait_commit_matches(self, run_id, claimed_fence: int) -> bool:
        """Recognize a task wait committed just before its final checkpoint write.

        The task wait and its decision are durable before LangGraph flushes the
        enclosing conversation node's checkpoint. That final saver write is
        correctly rejected by the fenced saver because parking has advanced
        the run fence. In that narrow case the task ledger is sufficient to
        resume from durable state; it is not permission to keep writing with
        the released claim.
        """
        from .sessions.models import ConversationSession
        from .tasks.models import TaskDecisionRecord, TaskRecord, TaskRunBinding

        with self.Session() as db:
            run = db.get(Run, run_id)
            if (
                run is None
                or run.graph_version != 6
                or run.status not in {"waiting_plan", "waiting_input", "waiting_config"}
                or run.fence != claimed_fence + 1
                or run.ended_at is not None
            ):
                return False
            job = db.query(RunJob).filter_by(run_id=run_id).one_or_none()
            session = db.get(ConversationSession, run.session_id)
            if (
                job is None
                or job.fence != run.fence
                or job.owner_id is not None
                or job.lease_until is not None
                or session is None
                or session.owner_run_id != run.id
                or session.owner_fence != claimed_fence
            ):
                return False
            binding = db.query(TaskRunBinding).filter_by(run_id=run.id).one_or_none()
            task = (
                db.query(TaskRecord)
                .filter_by(id=binding.task_id, graph_version=6)
                .one_or_none()
                if binding is not None
                else None
            )
            if task is None or task.status != "waiting":
                return False
            decision = (
                db.query(TaskDecisionRecord)
                .filter(
                    TaskDecisionRecord.task_id == task.id,
                    TaskDecisionRecord.run_id == run.id,
                    TaskDecisionRecord.state == "open",
                    TaskDecisionRecord.plan_revision == task.current_revision,
                )
                .one_or_none()
            )
            if decision is None:
                return False
            if decision.kind == "recovery":
                from .tasks.contracts import TaskRecoveryReport

                try:
                    recovery_report = TaskRecoveryReport.model_validate_json(
                        json.dumps(json.loads(decision.request_json)["recovery_report"])
                    )
                except (KeyError, TypeError, ValueError):
                    return False
                return (
                    recovery_report.plan_revision == task.current_revision
                    and recovery_report.plan_digest == task.digest
                    and decision.expected_digest == recovery_report.digest
                )
            return decision.expected_digest == task.digest

    def _park_v6_interrupt(
        self, db, *, claim, run, session, conversation=None, new_title: str | None = None
    ) -> None:
        """Durably park the interrupted episode and release its session writer."""
        from sqlalchemy import func

        from .models import RunJob
        from .sessions.admission import release_session_owner
        from .sessions.ownership import SessionOwner

        job = (
            db.query(RunJob)
            .filter(RunJob.run_id == run.id)
            .filter(
                RunJob.lease_until
                > (
                    func.clock_timestamp()
                    if db.get_bind().dialect.name == "postgresql"
                    else datetime.now(UTC)
                )
            )
            .with_for_update()
            .one_or_none()
        )
        if (
            run.status != "running"
            or run.fence != claim.fence
            or job is None
            or job.fence != claim.fence
            or job.owner_id != claim.worker_id
            or session.owner_run_id != run.id
            or session.owner_fence != claim.fence
        ):
            raise ProviderError("lease_lost")
        owner = SessionOwner(session.id, session.epoch, run.id, claim.fence)
        release_session_owner(db, owner=owner, disposition="waiting")
        from .tasks.decisions import _WAIT_STATUS
        from .tasks.models import TaskDecisionRecord
        from .tasks.v6_state import task_for_run

        open_decision = (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=run.id, state="open")
            .one_or_none()
        )
        # The exact waiting vocabulary mirrors the open decision's kind so the
        # parked run's status and its decision agree (delivery re-recognizes the
        # wait by pairing them): plan -> waiting_plan, configuration ->
        # waiting_config, and input/continuation/repair waits -> waiting_input.
        run.status = (
            _WAIT_STATUS.get(open_decision.kind, "waiting_input")
            if open_decision
            else "waiting_input"
        )
        run.error_code = None
        run.ended_at = None
        run.fence = claim.fence + 1
        # The maintained park doors move the task's status and fence with the
        # run's, so the parked wait stays answerable (the clarification door
        # refuses a reply whose task fence lags the run) and delivery
        # re-recognizes the park by pairing task and run fences.
        task = task_for_run(db, run.id)
        if task is not None:
            task.status = "waiting"
            task.fence = run.fence
            task.updated_at = datetime.now(UTC)
        job.fence = run.fence
        job.owner_id = None
        job.lease_until = None
        job.available_at = datetime.now(UTC)
        if conversation is not None and new_title:
            from ..events.service import append_event

            conversation.title = new_title
            append_event(
                db=db,
                conversation_id=conversation.id,
                run_id=run.id,
                event_type="title_updated",
                payload={
                    "conversation_id": str(conversation.id),
                    "title": new_title,
                },
                actor_id=None,
            )
        db.commit()

    def _release_v6_session_writer(self, db, *, claim, run) -> None:
        """Idle the session a terminal v6 turn leaves behind: no writer stays.

        The release owns the canonical project -> conversation -> session -> run ->
        job lock order and refuses a token whose owner or fence moved, so a
        takeover or a fence bump makes this a no-op instead of a stolen release.
        """
        from .sessions.admission import SessionAdmissionError, release_session_owner
        from .sessions.models import ConversationSession
        from .sessions.ownership import SessionOwner

        if (
            run is None
            or run.graph_version != 6
            or run.session_id is None
            or run.status != "running"
        ):
            return
        session = db.get(ConversationSession, run.session_id)
        if session is None or session.owner_run_id != run.id or session.owner_fence != claim.fence:
            return
        try:
            release_session_owner(
                db,
                owner=SessionOwner(session.id, session.epoch, run.id, claim.fence),
                disposition="idle",
            )
        except SessionAdmissionError as stale:
            logger.warning(
                f"[{self.worker_id}] session writer release refused for run {run.id}: {stale}"
            )

    def _import_v6_manual_outcomes(self, db, *, claim, run) -> None:
        """Join the manual outcomes this conversation already committed.

        A maintained manual door lands a model-free tool run in this
        conversation while a native writer holds the session; its committed
        operations are this turn's evidence, so the maintained import door
        serializes each one once, under the live owner, before this turn asks
        its model. A run whose session this claim does not own stays untouched.
        """
        from .sessions.admission import SessionAdmissionError, import_manual_outcome
        from .sessions.models import ConversationSession

        if (
            run is None
            or run.graph_version != 6
            or run.session_id is None
            or run.status != "running"
        ):
            return
        session = db.get(ConversationSession, run.session_id)
        if session is None or session.owner_run_id != run.id or session.owner_fence != claim.fence:
            return
        outcome_runs = (
            db.query(Run)
            .filter(
                Run.conversation_id == run.conversation_id,
                Run.kind == "tool",
                Run.graph_version.in_((1, 2, 3)),
                Run.status.in_(("completed", "failed")),
                Run.id != run.id,
            )
            .order_by(Run.created_at)
            .all()
        )
        for outcome_run in outcome_runs:
            try:
                import_manual_outcome(
                    db,
                    session_id=run.session_id,
                    claim=claim,
                    outcome_id=outcome_run.id,
                )
            except SessionAdmissionError as refused:
                logger.warning(
                    f"[{self.worker_id}] manual outcome {outcome_run.id} import refused: {refused}"
                )

    def close(self):
        """Release this resource's checkpointer and engine exactly once."""
        if self._closed:
            return
        self._closed = True
        self.running = False
        context, self._checkpointer_ctx = self._checkpointer_ctx, None
        try:
            if context is not None:
                context.__exit__(None, None, None)
        finally:
            self.checkpointer = None
            self.engine.dispose()

    def _supervise_in_thread(self, supervision, run_id, fence):
        # Session creation, use and closure all belong to this thread.
        try:
            with self.Session() as db:
                self._supervise(supervision, db, run_id, fence)
        except Exception:
            supervision.deny_lease()
            logger.warning("Worker supervisor session failed")

    def _supervise(self, supervision, db, run_id, fence):
        """Watch the run while its turn runs, and keep its lease alive.

        Two concerns, one loop, because they are not the same kind of work.
        The frequent one is a **read**: the run's own fence and status are
        what a cancellation the owner asked changes, and reading them on a
        short interval is what interrupts a blocked provider read inside the
        bounded window this repo guarantees. The rare one is a **write** -
        renewing the lease so a long turn is not reclaimed by another worker.
        A write on the short interval would race the worker's own open
        transaction, which is exactly what a short turn on SQLite does, so the
        two intervals are kept apart. The legacy polling worker also refreshes
        readiness here during long turns. The NATS consumer disables that refresh
        because its independent RecoverySupervisor owns the schedule.
        """
        poll = getattr(settings, "worker_cancellation_poll_seconds", 0.5)
        renew_every = getattr(settings, "worker_heartbeat_interval", 10)

        now = time.monotonic()
        next_renewal = now + renew_every
        next_availability_refresh = (
            now + 10 if self.refresh_availability_during_run else None
        )
        while not supervision.stop():
            try:
                if self._ownership_lost(db, run_id, fence):
                    logger.warning(
                        f"[{self.worker_id}] Ownership moved for run {run_id} (fence={fence})"
                    )
                    supervision.deny_lease()
                    return
            except Exception as e:
                logger.warning(
                    f"[{self.worker_id}] Supervisor error for run {run_id}: {e}"
                )
                supervision.deny_lease()
                return

            now = time.monotonic()
            if (
                next_availability_refresh is not None
                and now >= next_availability_refresh
            ):
                try:
                    self._refresh_tool_availability(db)
                except Exception:
                    db.rollback()
                    logger.warning("Runtime tool availability refresh failed")
                next_availability_refresh = time.monotonic() + 10

            if now >= next_renewal:
                try:
                    if not renew(db, run_id, fence):
                        logger.warning(
                            f"[{self.worker_id}] Heartbeat failed for run {run_id} (fence={fence})"
                        )
                        supervision.deny_lease()
                        return
                except Exception:
                    db.rollback()
                    logger.warning("Worker heartbeat failed")
                    supervision.deny_lease()
                    return
                next_renewal = time.monotonic() + renew_every

            if not supervision.stop():
                now = time.monotonic()
                timeout = min(
                    poll,
                    max(0.0, next_renewal - now),
                )
                if next_availability_refresh is not None:
                    timeout = min(
                        timeout,
                        max(0.0, next_availability_refresh - now),
                    )
                supervision.wait_for_wakeup(timeout)

    def _ownership_lost(self, db, run_id, fence) -> bool:
        """Whether this worker is still the owner of the run it is working on.

        A read of both halves of the invariant the queue keeps: a claim moves
        the run's fence and its job's together, and so does a cancellation the
        owner asked. Either half having moved means this worker no longer holds
        the turn, so its read must stop.
        """
        run = db.query(Run).filter(Run.id == run_id).populate_existing().first()
        if run is None or run.fence != fence:
            return True
        if run.status != "running":
            return True
        job = (
            db.query(RunJob).filter(RunJob.run_id == run_id).populate_existing().first()
        )
        if (
            job is None
            or job.fence != fence
            or job.owner_id != self.worker_id
            or job.lease_until is None
        ):
            return True
        lease_until = (
            job.lease_until.replace(tzinfo=UTC)
            if job.lease_until.tzinfo is None
            else job.lease_until.astimezone(UTC)
        )
        return lease_until <= datetime.now(UTC)

    def _refresh_tool_availability(self, db) -> None:
        refresh_tool_availability(db, self.worker_id)

    def _tool_context(self, claim, run, conversation, execution):
        try:
            store = configured_store()
            store.verify()
        except ArtifactStorageError as exc:
            logger.warning("Conversation artifact storage is unavailable: %s", exc)
            store = None
        try:
            workspace_store = build_workspace_store()
            workspace_store.verify()
        except WorkspaceStoreError as exc:
            logger.warning("Conversation workspace storage is unavailable: %s", exc)
            workspace_store = None
        return ToolInvocationContext(
            authorization=AuthorizationContext(
                principal_id=conversation.user_id,
                project_id=run.project_id,
                conversation_id=conversation.id,
                action="execute_tool",
                target_id=str(run.id),
            ),
            execution=execution,
            credential_resolver=credential_value,
            artifact_store=store,
            session_factory=self.Session,
            workspace_store=workspace_store,
        )

    def _finalize_tool_run(
        self,
        db,
        run,
        conversation,
        claim,
        *,
        outcome: str,
        error_code: str | None = None,
        safe_message: str | None = None,
        operation_id: uuid.UUID | None = None,
    ) -> bool:
        from ..events.service import append_event
        from ..providers.errors import SAFE_MESSAGES

        # Tool publication and cancellation use conversation → run lock order.
        locked_conversation = (
            db.query(Conversation)
            .filter(Conversation.id == conversation.id)
            .with_for_update()
            .first()
        )
        if locked_conversation is None:
            db.rollback()
            return False
        finalized = finalize(
            db=db,
            run_id=run.id,
            fence=claim.fence,
            result={
                "status": outcome,
                "error_code": error_code,
            },
            commit=False,
        )
        if not finalized:
            db.rollback()
            return False
        if outcome == "success":
            event_type = "run.succeeded"
            payload = {
                "kind": "tool",
                "operation_id": str(operation_id) if operation_id else None,
            }
        else:
            event_type = "run.failed"
            payload = {
                "kind": "tool",
                "error_code": error_code,
                "error": safe_message
                or SAFE_MESSAGES.get(
                    error_code, "The tool execution could not be completed safely."
                ),
                "model": None,
            }
        append_event(
            db,
            conversation_id=conversation.id,
            run_id=run.id,
            event_type=event_type,
            payload=payload,
        )
        db.flush()
        db.commit()
        return True

    def _process_tool_job(
        self,
        claim,
        job,
        supervision,
        run,
        conversation,
        graph_factory,
    ) -> bool:
        try:
            execution = decode_execution_config(run.execution_configuration or "")
        except Exception:
            return self._finalize_tool_run(
                job,
                run,
                conversation,
                claim,
                outcome="failed",
                error_code="configuration_error",
            )
        if (
            execution.graph_kind != "tool"
            or execution.graph_version != run.graph_version
        ):
            return self._finalize_tool_run(
                job,
                run,
                conversation,
                claim,
                outcome="failed",
                error_code="configuration_error",
            )

        # The pinned execution selects the fixed journey graph for analysis runs.
        graph_factory = resolve_graph(
            run.kind,
            run.graph_version,
            execution=execution,
        )

        thread_id = f"{run.id}-{claim.checkpoint_ns}"
        window = begin_execution_window(
            job,
            claim,
            deadline_seconds=execution.loop_limits.deadline_seconds,
            graph_thread_id=thread_id,
        )
        if window is None:
            supervision.deny_lease()
            return False
        _started_at, deadline_at = window
        remaining = max(0.0, (deadline_at - datetime.now(UTC)).total_seconds())
        deadline = time.monotonic() + remaining
        if remaining <= 0:
            return self._finalize_tool_run(
                job,
                run,
                conversation,
                claim,
                outcome="timed_out",
                error_code="budget_exceeded",
            )

        readiness_failure = preflight_connector_references(
            session_factory=self.Session,
            project_id=run.project_id,
            references=tuple(getattr(execution, "connector_refs", ())),
        )
        if readiness_failure is not None:
            parked = park_connector_wait(
                job,
                claim=claim,
                run_id=run.id,
                conversation_id=conversation.id,
                project_id=run.project_id,
                execution=execution,
                failure=readiness_failure,
            )
            if not parked:
                supervision.deny_lease()
            return parked

        def invocation_factory(state):
            if state.get("run_id") != str(run.id):
                raise ProviderError("lease_lost")
            context = self._tool_context(claim, run, conversation, execution)
            control = InvocationControl(
                deadline=deadline,
                clock=time.monotonic,
                stop=supervision.stop,
            )
            if run.model_configuration:
                from types import SimpleNamespace

                from ..providers.attempts import DatabaseAttemptRecorder

                return SimpleNamespace(
                    claim=claim,
                    context=context,
                    control=control,
                    recorder=DatabaseAttemptRecorder(
                        self.Session, run.id, claim.fence, commit_each=True
                    ),
                    authorize_profile=authorize_current_profile,
                )
            return claim, context, control

        graph = graph_factory(
            self.checkpointer,
            gateway_factory=lambda: ToolGateway(self.Session),
            invocation_factory=invocation_factory,
        )
        state = {
            "run_id": str(run.id),
            "tool_command_json": run.tool_command_json or "",
            "execution_configuration": run.execution_configuration or "",
            "model_configuration": run.model_configuration or "",
        }
        if run.analysis_state_json:
            state.update(json.loads(run.analysis_state_json))
        supervisor_thread = threading.Thread(
            target=self._supervise_in_thread,
            args=(supervision, run.id, claim.fence),
            daemon=True,
        )
        supervisor_thread.start()
        result = None
        graph_failure_code = None
        graph_failure_message = None
        try:
            if self._ownership_lost(job, run.id, claim.fence):
                supervision.deny_lease()
                return False
            graph_state = graph.invoke(
                state,
                config={"configurable": {"thread_id": thread_id}},
            )
            result = PublishedToolResult.model_validate_json(
                json.dumps(graph_state["tool_result"])
            )
        except ProviderError as refused:
            graph_failure_code = refused.code
            graph_failure_message = refused.safe_message
        except Exception:
            logger.warning("Tool graph execution failed before a terminal result")
            graph_failure_code = "execution_interrupted"
            graph_failure_message = "The tool execution was interrupted and will not be repeated automatically."
        finally:
            supervision.interrupt()
            if supervisor_thread.is_alive():
                supervisor_thread.join()

        if supervision.lease_lost():
            return False
        if graph_failure_code is not None:
            if graph_failure_code == "lease_lost":
                return False
            if graph_failure_code == "budget_exceeded":
                outcome = "timed_out"
            elif graph_failure_code == "cancelled":
                outcome = "cancelled"
            else:
                outcome = "failed"
            return self._finalize_tool_run(
                job,
                run,
                conversation,
                claim,
                outcome=outcome,
                error_code=graph_failure_code,
                safe_message=graph_failure_message,
            )

        assert result is not None
        if result.status == "succeeded":
            return self._finalize_tool_run(
                job,
                run,
                conversation,
                claim,
                outcome="success",
                operation_id=result.operation_id,
            )
        if result.status == "cancelled":
            outcome = "cancelled"
        elif result.error and result.error.code == "budget_exceeded":
            outcome = "timed_out"
        else:
            outcome = "failed"
        error_code = result.error.code if result.error else "execution_interrupted"
        if time.monotonic() >= deadline and error_code == "capacity_timeout":
            outcome, error_code = "timed_out", "budget_exceeded"
        return self._finalize_tool_run(
            job,
            run,
            conversation,
            claim,
            outcome=outcome,
            error_code=error_code,
            safe_message=result.error.message if result.error else None,
            operation_id=result.operation_id,
        )

    def _is_first_message(self, db, conversation, user_msg):
        """Check if this is the first message in the conversation."""
        from .inbox.models import ConversationInboxEntry

        pending = db.query(ConversationInboxEntry.message_id).filter(
            ConversationInboxEntry.conversation_id == conversation.id,
            ConversationInboxEntry.disposition == "queued",
            ConversationInboxEntry.status.in_(("queued", "failed")),
        )
        existing = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation.id,
                Message.id != user_msg.id,
                ~Message.id.in_(pending),
            )
            .count()
        )
        return existing == 0

    def _generate_title(self, user_content):
        """Generate a conversation title from the first user message (fallback)."""
        return fallback_title(user_content)

    def _extract_title_from_response(self, response):
        """Extract a standalone, at-most-50-character title line."""
        return extract_title_from_response(response)

    def _remove_title_from_response(self, response):
        """Remove complete standalone title lines from the visible answer."""
        return remove_title_from_response(response)

    def process_job(self, claim, *, supervision: Supervision | None = None):
        """Process a single claimed job: supervise one model turn, then publish it."""
        run_id = claim.run_id
        fence = claim.fence
        logger.info(f"[{self.worker_id}] Processing run {run_id} (fence={fence})")

        # One session per thread: the worker's own work stays in one transaction,
        # and the supervisor thread gets a session of its own.
        job = None
        supervision = supervision if supervision is not None else Supervision()
        supervisor_thread = None

        try:
            job = self.Session()
            from ..events.service import append_event

            run = job.query(Run).filter(Run.id == run_id).first()
            if not run:
                logger.warning(f"Run {run_id} not found")
                return False

            if run.status in {"waiting_plan", "waiting_input", "waiting_config"}:
                return False

            conv = (
                job.query(Conversation)
                .filter(Conversation.id == run.conversation_id)
                .first()
            )
            if not conv:
                logger.warning(f"Conversation {run.conversation_id} not found")
                return False

            # A v5 chat run resolves only against its own pinned ExecutionConfigV5
            # snapshot: the same records the task switcher reads decide which graph
            # this worker may run, and a missing or legacy snapshot blocks instead
            # of falling back to older routing. Older graphs keep their snapshot-free
            # resolution, so the pinned decode is only read for a v5 root.
            pinned_execution = None
            if run.kind == "chat" and run.graph_version in (5, 6):
                try:
                    pinned_execution = decode_execution_config(
                        run.execution_configuration or ""
                    )
                except Exception:
                    pinned_execution = None
            try:
                if pinned_execution is not None:
                    graph_factory = resolve_graph(
                        run.kind, run.graph_version, pinned_execution
                    )
                else:
                    graph_factory = resolve_graph(run.kind, run.graph_version)
            except UnsupportedGraphVersion:
                safe_message = (
                    "This run uses a graph version this runtime does not support."
                )
                finalized = finalize(
                    db=job,
                    run_id=run_id,
                    fence=fence,
                    result={
                        "status": "failed",
                        "error_code": "unsupported_graph_version",
                        "output": safe_message,
                    },
                    commit=False,
                )
                if finalized:
                    append_event(
                        db=job,
                        conversation_id=conv.id,
                        run_id=run_id,
                        event_type="run.failed",
                        payload={
                            "error_code": "unsupported_graph_version",
                            "error": safe_message,
                            "model": None,
                        },
                        actor_id=None,
                    )
                    job.commit()
                return bool(finalized)

            if run.kind == "tool":
                return self._process_tool_job(
                    claim,
                    job,
                    supervision,
                    run,
                    conv,
                    graph_factory,
                )

            # Auto-titling belongs to the run's own first primary message; a v6
            # successor or resumed run has none, so it never re-titles.
            is_first = False
            user_msg = None
            if run.graph_version != 6:
                user_msg = (
                    job.query(Message)
                    .filter(
                        Message.run_id == run_id,
                        Message.role == "user",
                        Message.message_kind == "primary",
                    )
                    .first()
                )
            if not user_msg and not (
                run.graph_version == 6
                and run.status in {"queued", "running", "waiting_plan", "waiting_input", "waiting_config"}
            ):
                # A v6 successor or resumed waiting run carries no fresh primary
                # message of its own -- its episode continues through the
                # checkpoint, not a new input -- so it stays admissible without
                # one. The claim door already moved a claimed run out of ``queued``
                # to ``running``, so a successor or resumed run is admitted under
                # its live status too. Every other run, and every graph below v6,
                # still needs its primary message.
                logger.warning(f"No user message for run {run_id}")
                return False

            # A run from before profiles records nothing; it gets one snapshot now,
            # under the fence this worker holds, marked as bound at execution.
            agent_execution = None
            try:
                snapshot = bind_run_model_config(job, run, fence)
                # V5 and v6 run only against their exact pinned snapshots.
                if run.kind == "chat" and run.graph_version in (2, 3, 4, 5, 6):
                    try:
                        agent_execution = decode_execution_config(
                            run.execution_configuration or ""
                        )
                    except Exception as invalid:
                        raise ProviderError(
                            "configuration_error",
                            safe_message="The pinned tool settings cannot be read by this runtime.",
                            cause=invalid,
                        ) from invalid
                    if (
                        agent_execution.graph_kind != "chat"
                        or agent_execution.graph_version != run.graph_version
                    ):
                        raise ProviderError("configuration_error")
                    if run.graph_version == 6:
                        from ..runs.tasks.v6_contracts import ExecutionConfigV6

                        if not isinstance(agent_execution, ExecutionConfigV6):
                            raise ProviderError("configuration_error")
            except ProviderError as refused:
                logger.warning(
                    f"[{self.worker_id}] Run {run_id} cannot be run: {refused.code}"
                )
                self._release_v6_session_writer(job, claim=claim, run=run)
                finalized = finalize(
                    db=job,
                    run_id=run_id,
                    fence=fence,
                    result={
                        "status": _run_outcome(refused.code),
                        "error_code": refused.code,
                        "output": refused.safe_message,
                    },
                    commit=False,
                )
                if finalized:
                    # The run's status and its terminal event land in one command.
                    append_event(
                        db=job,
                        conversation_id=conv.id,
                        run_id=run_id,
                        event_type="run.failed",
                        payload={
                            "error_code": refused.code,
                            "error": refused.safe_message,
                            "model": _terminal_model(job, run),
                        },
                        actor_id=None,
                    )
                    job.commit()
                else:
                    job.rollback()
                return bool(finalized)

            if user_msg:
                # Check if this is the first message (for auto-titling)
                is_first = self._is_first_message(job, conv, user_msg)

                # Load conversation history for context
                admitted_context_ids = tuple(
                    getattr(agent_execution, "admitted_context_message_ids", ())
                )
                history = _conversation_history(
                    job,
                    conversation=conv,
                    user_msg=user_msg,
                    run=run,
                    admitted_context_ids=admitted_context_ids,
                )

                # Build graph state with checkpoint namespace
                messages = []

                # Add system prompt with title generation instruction for first message
                system_content = _chat_system_prompt(
                    is_first=is_first,
                    preferred_search_kind=getattr(
                        agent_execution, "preferred_search_kind", None
                    ),
                )
                messages.append({"role": "system", "content": system_content})

                for msg in history:
                    messages.append({"role": msg.role, "content": msg.content})
                messages.append({"role": "user", "content": user_msg.content})
            else:
                # A v6 successor/resumed waiting run has no fresh primary
                # message: it continues through its checkpoint and the v6 block
                # below reads the session delta itself, so no run-local message
                # list is assembled here.
                messages = []

            state = {
                "messages": messages,
                "run_id": str(run_id),
                "conversation_id": str(conv.id),
                "model_configuration": snapshot.model_dump_json(),
            }
            thread_id = f"{run_id}-{claim.checkpoint_ns}"
            if agent_execution is not None:
                state["execution_configuration"] = agent_execution.model_dump_json()
                state["tool_policy_revision"] = run.tool_policy_revision
                if run.graph_version == 6:
                    thread_id = str(run.session_id)

            # The control and recorder are injected per invocation: neither is
            # ever serialized into graph state or a checkpoint.
            if agent_execution is not None:
                if run.graph_version == 6:
                    window = self._begin_v6_execution_window(
                        job,
                        claim,
                        run_timeout_seconds=snapshot.limits.run_timeout_seconds,
                        graph_thread_id=thread_id,
                    )
                else:
                    window = begin_execution_window(
                        job,
                        claim,
                        deadline_seconds=agent_execution.loop_limits.deadline_seconds,
                        graph_thread_id=thread_id,
                    )
                if window is None:
                    supervision.deny_lease()
                    return False
                _started_at, persisted_deadline = window
                remaining = max(
                    0.0,
                    (persisted_deadline - datetime.now(UTC)).total_seconds(),
                )
                deadline = time.monotonic() + remaining
                if remaining <= 0:
                    self._release_v6_session_writer(job, claim=claim, run=run)
                    finalized = finalize(
                        db=job,
                        run_id=run.id,
                        fence=claim.fence,
                        result={
                            "status": "timed_out",
                            "error_code": "budget_exceeded",
                        },
                        commit=False,
                    )
                    if finalized:
                        append_event(
                            db=job,
                            conversation_id=conv.id,
                            run_id=run.id,
                            event_type="run.failed",
                            payload={
                                "error_code": "budget_exceeded",
                                "error": "The run exceeded its time limit.",
                                "model": _terminal_model(job, run),
                            },
                        )
                        job.commit()
                    else:
                        job.rollback()
                    return bool(finalized)
                readiness_failure = preflight_connector_references(
                    session_factory=self.Session,
                    project_id=run.project_id,
                    references=tuple(getattr(agent_execution, "connector_refs", ())),
                )
                if readiness_failure is not None:
                    parked = park_connector_wait(
                        job,
                        claim=claim,
                        run_id=run.id,
                        conversation_id=conv.id,
                        project_id=run.project_id,
                        execution=agent_execution,
                        failure=readiness_failure,
                    )
                    if not parked:
                        supervision.deny_lease()
                    return parked
            else:
                deadline = time.monotonic() + snapshot.limits.run_timeout_seconds

            # Attempt admission and its event commit in a short transaction
            # before each provider request. This keeps the conversation lock
            # out of the network turn and leaves an audit record after a crash.
            # The manual outcomes this conversation already committed join the
            # session once, under this live owner, before this turn asks its
            # model: the turn's evidence is the durable history, not a delivery
            # the caller hands it.
            if run.graph_version == 6:
                self._import_v6_manual_outcomes(job, claim=claim, run=run)

            recorder = DatabaseAttemptRecorder(
                lambda: self.Session(), run_id, fence, commit_each=True
            )

            def invocation():
                return (
                    InvocationControl(
                        deadline=deadline,
                        clock=time.monotonic,
                        stop=supervision.stop,
                    ),
                    recorder,
                )

            if agent_execution is not None:
                if run.graph_version == 6:
                    runtime_factory = self._v6_runtime_factory(
                        claim=claim,
                        run=run,
                        conversation=conv,
                        execution=agent_execution,
                        model_config=snapshot,
                        deadline=deadline,
                        supervision=supervision,
                        recorder=recorder,
                    )
                    graph = None
                else:
                    from ..runs.budget import RunBudget

                    tool_context = self._tool_context(claim, run, conv, agent_execution)

                    def agent_invocation(_state):
                        return SimpleNamespace(
                            claim=claim,
                            context=tool_context,
                            control=InvocationControl(
                                deadline=deadline,
                                clock=time.monotonic,
                                stop=supervision.stop,
                            ),
                            recorder=recorder,
                            budget=RunBudget(
                                self.Session, claim, snapshot.limits, agent_execution
                            ),
                            session_factory=self.Session,
                            authorize_profile=authorize_current_profile,
                        )

                    graph = graph_factory(
                        self.checkpointer,
                        gateway_factory=lambda: ToolGateway(self.Session),
                        invocation_factory=agent_invocation,
                    )
            else:
                graph = graph_factory(self.checkpointer, invocation_factory=invocation)

            # Persist the graph thread on the Run record.
            if run.graph_version != 6:
                run.graph_thread_id = thread_id
            job.flush()

            # Provider dispatch boundary: immediately before the generation request
            # this worker is about to make. A lease this no longer holds stops here.
            if not mark_provider_started(job, run_id, fence):
                logger.warning(
                    f"[{self.worker_id}] Lease already lost for run {run_id} before dispatch"
                )
                supervision.deny_lease()
                return False

            # Start the supervisor: it watches the run while its turn runs.
            supervisor_thread = threading.Thread(
                target=self._supervise_in_thread,
                args=(supervision, run_id, fence),
                daemon=True,
            )
            supervisor_thread.start()

            # Invoke the graph with checkpointing via thread_id
            failure = None
            v6_user_msg = None
            try:
                if run.graph_version == 6:
                    from ..providers.contracts import ChatMessage
                    from .inbox.models import ConversationInboxEntry
                    from .sessions.history import read_session_delta
                    from .sessions.models import ConversationSession, SessionEntry
                    from .sessions.state import ConversationEntry, EntryProvenance

                    session = job.get(ConversationSession, run.session_id)
                    if session is None or session.owner_run_id != run.id or session.owner_fence != fence:
                        raise ProviderError("lease_lost")
                    v6_user_msg = None
                    if agent_execution is not None and agent_execution.input_frontier:
                        frontier_inbox = (
                            job.query(ConversationInboxEntry)
                            .filter(
                                ConversationInboxEntry.conversation_id == conv.id,
                                ConversationInboxEntry.sequence == agent_execution.input_frontier,
                            )
                            .one_or_none()
                        )
                        if frontier_inbox is not None:
                            v6_user_msg = job.get(Message, frontier_inbox.message_id)
                    if v6_user_msg is None:
                        latest_input = (
                            job.query(SessionEntry)
                            .filter(
                                SessionEntry.session_id == session.id,
                                SessionEntry.stable_id.like("input:%"),
                            )
                            .order_by(SessionEntry.sequence.desc())
                            .first()
                        )
                        if latest_input is not None and latest_input.reference_id:
                            v6_user_msg = job.get(
                                Message,
                                latest_input.reference_id
                                if isinstance(latest_input.reference_id, uuid.UUID)
                                else uuid.UUID(latest_input.reference_id),
                            )
                    if v6_user_msg is not None:
                        current = (
                            job.query(SessionEntry)
                            .filter(
                                SessionEntry.session_id == session.id,
                                SessionEntry.stable_id == f"input:{v6_user_msg.id}",
                            )
                            .one_or_none()
                        )
                        if current is None:
                            raise ProviderError("configuration_error")
                        prior = read_session_delta(
                            job,
                            session_id=session.id,
                            after_sequence=-1,
                            through_sequence=current.sequence - 1,
                        )
                        imported_rows = (
                            job.query(SessionEntry)
                            .filter(
                                SessionEntry.session_id == session.id,
                                SessionEntry.sequence > current.sequence,
                                SessionEntry.stable_id.like("manual-outcome:%"),
                            )
                            .order_by(SessionEntry.sequence, SessionEntry.id)
                            .all()
                        )
                        if imported_rows:
                            imported_ids = {row.id for row in imported_rows}
                            imported_delta = read_session_delta(
                                job,
                                session_id=session.id,
                                after_sequence=current.sequence,
                                through_sequence=imported_rows[-1].sequence,
                            )
                            prior = prior + tuple(
                                entry
                                for entry in imported_delta
                                if entry.id in imported_ids
                            )
                        new_input = ConversationEntry(
                            id=current.id,
                            sequence=current.sequence,
                            provenance=EntryProvenance(
                                kind="message", record_id=v6_user_msg.id, run_id=run.id
                            ),
                            message=ChatMessage(role="user", content=v6_user_msg.content),
                        )
                    else:
                        # A v6 successor or resumed waiting run has no fresh
                        # primary message and no ``input:{user_msg.id}`` entry:
                        # its episode continues through the checkpoint (an
                        # interrupt resume or a recovery), and its turn evidence
                        # is the session delta the origin already landed. No
                        # run-local input entry is looked up or injected here.
                        prior = ()
                        new_input = None
                    saver_context = self._v6_saver_context(session, claim)
                    with saver_context as v6_saver:
                        graph = graph_factory(
                            v6_saver, runtime_factory=runtime_factory
                        )
                        graph_config = {
                            "configurable": {"thread_id": str(session.id)}
                        }
                        saved = graph.get_state(graph_config)
                        disposition = self._v6_checkpoint_disposition(saved)
                        if v6_user_msg is not None and disposition == "new_input":
                            is_first = self._is_first_message(job, conv, v6_user_msg)
                        logger.info(f"[DEBUG] run={run_id} disposition={disposition} graph_version={run.graph_version} run_status={run.status} session_id={session.id}")
                        if disposition == "interrupt":
                            # A resumed waiting/successor run re-enters with its
                            # checkpoint still holding the durable wait's
                            # interrupt. Re-parking the same interrupt loops
                            # forever; instead resume through the graph's wait
                            # node with the committed decision's stable identity
                            # (its request_id), which the node validates before
                            # it continues the episode on.
                            from langgraph.types import Command

                            from .tasks.models import TaskDecisionRecord

                            interrupts = tuple(
                                interrupt
                                for task in saved.tasks
                                for interrupt in task.interrupts
                            )
                            # The parked interrupt names the wait it parked, so
                            # resume THAT request: one run waits several times
                            # across an episode, and the oldest committed
                            # decision is not the wait this re-entry answers.
                            parked = tuple(
                                uuid.UUID(str(payload["request_id"]))
                                for item in interrupts
                                for payload in (
                                    item.value if hasattr(item, "value") else item,
                                )
                                if isinstance(payload, dict) and payload.get("request_id")
                            )
                            committed = (
                                job.query(TaskDecisionRecord)
                                .filter(TaskDecisionRecord.schema_version == 2)
                                .filter(TaskDecisionRecord.request_id.in_(parked))
                                .filter(
                                    (TaskDecisionRecord.resuming_run_id == run.id)
                                    | (TaskDecisionRecord.run_id == run.id)
                                )
                                .filter(TaskDecisionRecord.state != "open")
                                .first()
                            ) if parked else None
                            if committed is None:
                                # Nothing resolved yet: leave the interrupt parked
                                # so the wait request is delivered, not resumed.
                                graph_state = {
                                    **(saved.values or {}),
                                    "__interrupt__": interrupts,
                                }
                            else:
                                graph_state = graph.invoke(
                                    Command(resume=str(committed.request_id)),
                                    config=graph_config,
                                    durability="sync",
                                )
                        elif disposition == "recover":
                            graph_state = graph.invoke(
                                None,
                                config=graph_config,
                                durability="sync",
                            )
                        elif new_input is not None:
                            graph_state = graph.invoke(
                                {
                                    "entries": [
                                        entry.model_dump(mode="json") for entry in prior
                                    ],
                                    "new_input": new_input.model_dump(mode="json"),
                                },
                                config=graph_config,
                                durability="sync",
                            )
                        else:
                            raise ProviderError("configuration_error")
                else:
                    graph_state = graph.invoke(
                        state, config={"configurable": {"thread_id": thread_id}}
                    )
                result = ModelResult(
                    assistant_response=graph_state.get("assistant_response", ""),
                    usage=graph_state.get("usage"),
                    finish_reason=graph_state.get("finish_reason"),
                )
            except ProviderError as refused:
                failure = refused
                result = ModelResult(assistant_response="")

            # Stop the heartbeat before reading anything it may have changed.
            supervision.interrupt()
            if supervisor_thread.is_alive():
                supervisor_thread.join()

            # A lease this worker no longer holds publishes nothing: another
            # worker owns the run, and the reconciler will finish it.
            if supervision.lease_lost() or (
                failure is not None and failure.code == "lease_lost"
            ):
                logger.warning(
                    f"[{self.worker_id}] Lease lost for run {run_id}; publishing nothing"
                )
                return False

            # A task wait parked inside this graph run already delivered its
            # own request and moved the run to a waiting status with its task
            # fence. Publishing an ordinary answer and a completion here would
            # claim the task finished while it waits for a human decision, so
            # this turn's disposition is the wait itself.
            parked = graph_state.get("parked") if failure is None else None
            if (
                failure is None
                and run.graph_version == 6
                and graph_state.get("__interrupt__")
            ):
                parked_title = (
                    (
                        clean_title((graph_state.get("interpretation") or {}).get("title"))
                        or (
                            self._generate_title(v6_user_msg.content)
                            if v6_user_msg is not None
                            else None
                        )
                    )
                    if is_first
                    else None
                )
                self._park_v6_interrupt(
                    job,
                    claim=claim,
                    run=run,
                    session=session,
                    conversation=conv,
                    new_title=parked_title,
                )
                logger.info(
                    "[%s] Run %s reached a durable v6 wait interrupt; no answer is published",
                    self.worker_id,
                    run_id,
                )
                return True
            if parked:
                logger.info(
                    f"[{self.worker_id}] Run {run_id} parked as {parked}; "
                    "publishing no final message or completion"
                )
                return True

            # Checkpoint B: a dispatch this run's ledger never settled is
            # uncertainty the worker must name, not permission to run that work
            # again or to repair it - Task 15 owns that decision and is absent.
            # The committed identities are the operations the durable graph
            # state already references; every other operation this run recorded
            # is still pending, dispatched or unreturned. Reconciling reads the
            # ledger only: it writes nothing and dispatches nothing, so the
            # charged attempt stays accounted exactly once and no new automatic
            # execution can join this turn.
            self.v6_dispatch_reconciliation = None
            if run.graph_version == 6:
                self.v6_dispatch_reconciliation = self._reconcile_v6_unsettled_dispatch(
                    job,
                    run_id=run_id,
                    graph_state=graph_state if failure is None else None,
                )
                if self.v6_dispatch_reconciliation.uncertain and failure is None:
                    # Fail closed: this turn's answer is not this run's success
                    # while one of its own dispatches is still unresolved.
                    failure = ProviderError(
                        "execution_interrupted",
                        safe_message=(
                            "A tool dispatch from this run is unresolved and will not be repeated automatically."
                        ),
                    )

            published_entry_id = None
            if run.graph_version == 6 and failure is None:
                try:
                    from .sessions.reconcile import reconcile_publication

                    checkpoint_identity = None
                    existing_identity = None
                    existing_message = None
                    deterministic_identity = uuid.uuid5(
                        run.session_id,
                        f"run:{run.id}:frontier:{agent_execution.input_frontier}:final-response",
                    )
                    existing_message = job.get(Message, deterministic_identity)
                    if existing_message is not None:
                        existing_identity = existing_message.id
                        if existing_message.content != result.assistant_response:
                            raise ProviderError("invalid_response")
                    try:
                        checkpoint_identity = self._v6_published_entry_id(
                            graph_state, result.assistant_response
                        )
                    except ProviderError:
                        if existing_identity is None:
                            raise
                    reconciled_publication = reconcile_publication(
                        content=result.assistant_response,
                        checkpoint_identity=checkpoint_identity,
                        existing_identity=existing_identity,
                    )
                    published_entry_id = reconciled_publication.identity
                except ProviderError as refused:
                    failure = refused
                except ValueError as refused:
                    failure = ProviderError(
                        "invalid_response",
                        safe_message="The committed public response could not be reconciled.",
                        cause=refused,
                    )

            # Auto-title the conversation if this is the first message
            new_title = None
            cleaned_response = result.assistant_response
            if is_first and failure is None:
                if run.graph_version == 6:
                    new_title = (
                        clean_title(graph_state.get("generated_title"))
                        or clean_title(
                            (graph_state.get("interpretation") or {}).get("title")
                        )
                        or (
                            self._generate_title(v6_user_msg.content)
                            if v6_user_msg is not None
                            else None
                        )
                    )
                else:
                    new_title = self._extract_title_from_response(
                        result.assistant_response
                    )
                    # A blank title still needs to stay out of the visible answer;
                    # when no standalone marker exists, this leaves the response intact.
                    cleaned_response = self._remove_title_from_response(
                        result.assistant_response
                    )
                    if not new_title:
                        # Fallback: generate title from user message
                        new_title = self._generate_title(user_msg.content)

            if failure is not None:
                status = _run_outcome(failure.code)
                self._release_v6_session_writer(job, claim=claim, run=run)
                finalized = finalize(
                    db=job,
                    run_id=run_id,
                    fence=fence,
                    result={
                        "status": status,
                        "error_code": failure.code,
                        "output": failure.safe_message,
                    },
                    commit=False,
                )
                if finalized:
                    # What the run asked first, then what it ended as: a reader
                    # follows the requests in the order they were made.
                    recorder.publish(job)
                    # The run's status, its event, and its outbox row are one command.
                    append_event(
                        db=job,
                        conversation_id=conv.id,
                        run_id=run_id,
                        event_type="run.failed",
                        payload={
                            "error_code": failure.code,
                            "error": failure.safe_message,
                            "model": _terminal_model(job, run),
                        },
                        actor_id=None,
                    )
                    job.commit()
                    logger.info(
                        f"[{self.worker_id}] Run {run_id} failed: {failure.safe_message}"
                    )
                else:
                    job.rollback()
                    logger.warning(
                        f"[{self.worker_id}] Run {run_id} already finalized by another worker"
                    )
            else:
                # Release the v6 writer in canonical lock order before finalizing Run.
                self._release_v6_session_writer(job, claim=claim, run=run)
                finalized = finalize(
                    db=job,
                    run_id=run_id,
                    fence=fence,
                    result={
                        "status": "success",
                        "output": cleaned_response,
                        "usage": _usage_record(result.usage),
                    },
                    commit=False,
                )
                if finalized:
                    # Only save assistant message if we own the run
                    assistant_msg = (
                        job.get(Message, published_entry_id)
                        if run.graph_version == 6
                        else None
                    )
                    if assistant_msg is None:
                        assistant_msg = Message(
                            id=(
                                published_entry_id
                                if run.graph_version == 6
                                else uuid.uuid4()
                            ),
                            conversation_id=conv.id,
                            run_id=run_id,
                            role="assistant",
                            content=cleaned_response,
                        )
                        job.add(assistant_msg)
                        job.flush()
                    elif (
                        assistant_msg.content != cleaned_response
                        or assistant_msg.conversation_id != conv.id
                        or assistant_msg.run_id != run_id
                    ):
                        raise ProviderError(
                            "invalid_response",
                            safe_message="The committed public response conflicts with this run.",
                        )
                    if run.graph_version == 6:
                        from .sessions.history import append_session_entry
                        from .sessions.models import SessionEntry

                        session_entry = (
                            job.query(SessionEntry)
                            .filter_by(
                                session_id=run.session_id,
                                stable_id=f"message:{assistant_msg.id}",
                            )
                            .one_or_none()
                        )
                        if session_entry is None:
                            append_session_entry(
                                job,
                                session_id=run.session_id,
                                stable_id=f"message:{assistant_msg.id}",
                                provenance="message",
                                reference_type="message",
                                reference_id=assistant_msg.id,
                                entry_id=assistant_msg.id,
                            )

                    # Update conversation title if this was the first message
                    if is_first and new_title:
                        conv.title = new_title

                    # The requests this turn made, stated in the order they
                    # were made, before the answer that one of them produced.
                    recorder.publish(job)

                    # Emit run.succeeded event
                    append_event(
                        db=job,
                        conversation_id=conv.id,
                        run_id=run_id,
                        event_type="run.succeeded",
                        payload={
                            "message_id": str(assistant_msg.id),
                            "usage": result.usage,
                            "model": _terminal_model(job, run),
                        },
                        actor_id=None,
                    )

                    # Emit title_updated event if title changed
                    if is_first and new_title:
                        append_event(
                            db=job,
                            conversation_id=conv.id,
                            run_id=run_id,
                            event_type="title_updated",
                            payload={
                                "conversation_id": str(conv.id),
                                "title": new_title,
                            },
                            actor_id=None,
                        )

                    # A completed status, its message, and its event land together.
                    job.commit()
                    logger.info(f"[{self.worker_id}] Run {run_id} completed")
                    if is_first and new_title:
                        logger.info(
                            f"[{self.worker_id}] Auto-titled conversation: {new_title}"
                        )
                else:
                    job.rollback()
                    logger.warning(
                        f"[{self.worker_id}] Run {run_id} already finalized by another worker"
                    )

            return True

        except Exception as e:
            from .sessions.checkpointer import OwnershipError

            if isinstance(e, OwnershipError) and self._v6_wait_commit_matches(
                run_id, fence
            ):
                logger.info(
                    "[%s] Run %s durably parked before its final v6 checkpoint",
                    self.worker_id,
                    run_id,
                )
                return True
            logger.exception(f"[{self.worker_id}] Error processing run {run_id}")
            # A failed publication may have staged a success status, answer,
            # attempts, or event in this session. Discard all of it before a
            # fresh fenced transaction publishes the failure atomically.
            try:
                if job is not None:
                    job.rollback()
                failure_db = self.Session()
                failed_run = failure_db.get(Run, run_id)
                if failed_run is not None:
                    self._release_v6_session_writer(failure_db, claim=claim, run=failed_run)
                finalized = finalize(
                    db=failure_db,
                    run_id=run_id,
                    fence=fence,
                    result={
                        "status": "failed",
                        "error_code": "internal_error",
                        "output": str(e),
                    },
                    commit=False,
                )
                if finalized and failed_run is not None:
                    from ..events.service import append_event

                    conversation = (
                        failure_db.query(Conversation)
                        .filter_by(id=failed_run.conversation_id)
                        .first()
                    )
                    if conversation is not None:
                        append_event(
                            db=failure_db,
                            conversation_id=conversation.id,
                            run_id=run_id,
                            event_type="run.failed",
                            payload={
                                "error_code": "internal_error",
                                "error": "The run could not be completed.",
                                "model": _terminal_model(failure_db, failed_run),
                            },
                            actor_id=None,
                        )
                        failure_db.commit()
                    else:
                        failure_db.rollback()
                else:
                    failure_db.rollback()
                failure_db.close()
            except Exception:
                try:
                    failure_db.rollback()
                    failure_db.close()
                except Exception:
                    pass
            return False
        finally:
            supervision.interrupt()
            if supervisor_thread and supervisor_thread.is_alive():
                supervisor_thread.join()
            if job is not None:
                job.close()
            # Promotion runs after the terminal transaction releases its locks.
            # Recovery also scans the queue if this best-effort attempt fails.
            try:
                from .inbox.assignment import assign_next_message
                from .inbox.promotion import promote_next_message

                with self.Session() as promotion_db:
                    finished = promotion_db.get(Run, run_id)
                    if (
                        finished is not None
                        and finished.status not in ACTIVE_RUN_STATUSES
                    ):
                        # Assign any awaiting message before promoting: a
                        # waiting_input run's open clarification owns the next
                        # reply; otherwise the oldest awaiting entry becomes a
                        # queued turn that promotion picks up.
                        conversation = promotion_db.get(
                            Conversation, finished.conversation_id
                        )
                        assign_next_message(
                            promotion_db,
                            conversation_id=finished.conversation_id,
                            user_id=conversation.user_id,
                            now=datetime.now(UTC),
                        )
                        promote_next_message(
                            promotion_db, conversation_id=finished.conversation_id
                        )
                        promotion_db.commit()
            except Exception:
                logger.exception("inbox promotion after run %s failed", run_id)

    def run(self):
        """Main worker loop with automatic reconciliation and resource cleanup."""
        try:
            self._run_loop()
        finally:
            self.close()
        logger.info(f"[{self.worker_id}] Shutdown complete")

    def _run_loop(self):
        logger.info(f"[{self.worker_id}] Starting worker loop")
        last_reconcile = time.time()
        reconcile_interval = settings.reconciler_interval
        last_availability = 0.0

        while self.running:
            # Periodically reconcile expired leases
            now = time.time()
            if now - last_availability >= 10:
                availability_db = self.Session()
                try:
                    self._refresh_tool_availability(availability_db)
                except Exception:
                    availability_db.rollback()
                    logger.warning("Runtime tool availability refresh failed")
                finally:
                    availability_db.close()
                last_availability = now

            if now - last_reconcile >= reconcile_interval:
                db = self.Session()
                try:
                    from ..connectors.blockers import expire_connector_blockers

                    expired_blockers = expire_connector_blockers(db)
                    if expired_blockers > 0:
                        logger.info(
                            f"[{self.worker_id}] Expired {expired_blockers} Connector waits"
                        )
                    reclaimed = reconcile_expired(db)
                    if reclaimed > 0:
                        logger.info(
                            f"[{self.worker_id}] Reclaimed {reclaimed} expired leases"
                        )
                    from .inbox.promotion import reconcile_queued_messages

                    reconcile_queued_messages(db)
                    db.commit()
                except Exception as e:
                    logger.warning(
                        f"[{self.worker_id}] Error during reconciliation: {e}"
                    )
                finally:
                    db.close()
                last_reconcile = now

            db = self.Session()
            try:
                # Claim a job
                claim = claim_next(
                    db=db,
                    worker_id=self.worker_id,
                    lease_seconds=settings.worker_lease_seconds,
                )

                if claim is None:
                    # No jobs available, sleep and retry
                    db.close()
                    time.sleep(settings.worker_poll_interval)
                    continue

                # Process the job (process_job will close db)
                self.process_job(claim)
                db = None  # process_job closed it

            except KeyboardInterrupt:
                self.running = False
                logger.info(f"[{self.worker_id}] Interrupted, shutting down")
            except Exception:
                logger.exception(f"[{self.worker_id}] Error in worker loop")
                time.sleep(1)
            finally:
                if db is not None:
                    db.close()


def main():
    """Run the production JetStream entry while keeping this module path stable."""
    from ..messaging.worker import main as messaging_worker_main

    messaging_worker_main()


if __name__ == "__main__":
    main()
