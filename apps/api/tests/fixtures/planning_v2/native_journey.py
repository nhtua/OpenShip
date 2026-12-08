# The v6-native connected lane fixture (Task 1 of the v6-native completion plan).
#
# Everything enters through the application: HTTP auth, the conversation
# creation door, real inbox message admission, the durable queue and the real
# ``Worker``. The only replaced edges are external: the model SDK transport
# (the maintained static script transport over pre-generated response JSON) and
# the artifact store's local root. The worker's saver stands in for the guarded
# PostgreSQL saver at the worker's declared injection edge, and a recording
# subclass of the maintained transport adds observation only - it never answers.
#
# Setup data is allowed data only: users, projects, conversations, uploaded
# input bytes, static scripts. No task, plan, attempt, operation or verdict row
# is ever seeded here; the connected cases read what the product wrote.  # rayloc:ignore
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver

from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.config import settings
from src.openship.messaging.models import MessageTransportState
from src.openship.runs.models import Outbox, ProviderAttempt, Run, RunJob
from src.openship.runs.queue import Claim, claim_run
from src.openship.runs.worker import Worker
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.model_transport import (
    StrictScriptTransport,
    _request_facts,
    install_static_model,
    load_script,
)

#: The scenario scripts the lane's model turns answer from. Static
#: pre-generated response JSON only: no live model traffic and no refresh
#: during setup or run.
_SCENARIO_SCRIPTS = (
    "ordinary-two-turns",
    "interpretation-invalid",
    "interpretation-task",
    "native-wages",
    "native-wages-result-only",
    "native-chart",
    "native-top-five",
    "native-axis",
    "native-axis-metadata-cite",
    "native-message-only",
    "native-uncited-artifact-claim",
    "native-window-cite",
    "native-tool-charge",
    "native-artifact-basis-message-cite",
    "native-style",
    "native-journey",
    "native-two-pass-stop",
    "native-eight-step",
    "ability-brave",
    "ability-tavily",
    "ability-workspace-list",
    "ability-workspace-read",
    "ability-download",
    "ability-aws-catalog",
    "ability-aws-read",
    "ability-observation-abstains",
    "ability-refusal-unadmitted",
    "ability-refusal-operator",
    "ability-python-profile",
    "ability-python-unadmitted",
    "ability-read-then-python",
    "manual-sandbox",
)

#: Sentinel: the journey injects its credential-free saver stand-in. Passing
#: ``None`` instead means "do not inject": the production worker builds its own
#: :class:`GuardedPostgresSaver` on its own PostgreSQL connection, which is
#: what the authorized durable lane drives. Nothing else changes.
_INJECT_STAND_IN = object()


class _RecordingScriptTransport(StrictScriptTransport):
    """The maintained static transport plus read-only request observation.

    ``create`` stays the maintained one: this subclass records the same
    bounded request facts the transport already computes, so a case can name
    what a later model request actually carried instead of trusting a copy.

    The one addition a connected lane needs is the SDK's terminal chunk: the
    maintained static script answers a stage with content parts, while the real
    Chat Completions stream closes with a finish reason and a usage report. The
    script declares both (``finish_reason`` and ``usage`` next to its parts), so
    this subclass only replays what the pre-generated answer already says.
    """

    def __init__(self, *args, uploads=None, evidence=None, connectors=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.observed_requests: list[tuple[str, ...]] = []
        self.observed_contents: list[tuple[str, ...]] = []
        self.observed_messages: list[tuple[dict, ...]] = []
        self.observed_tools: list[tuple[str, ...]] = []
        self._observed_count = 0
        #: Connectors this journey's submissions selected, in order: a canned
        #: tool call names one by ``@connector:<i>`` and the real model would
        #: have echoed the connector id the submission pinned.
        self._connectors = connectors if connectors is not None else []
        #: Citation tokens this journey's earlier turns admitted, by reference:
        #: a canned answer names one by ``@evidence:<i>`` and the real model
        #: would have echoed the token the stage's own prompt carried. The
        #: transport replays that same answer with this run's token - it never
        #: decides what a stage cited.
        self._evidence = evidence if evidence is not None else []
        #: The journey's uploads, by reference: a canned tool call names an
        #: input by an ``@upload:<i>`` placeholder, and the real Chat
        #: Completions answer would have carried the artifact id the browser
        #: just uploaded. The transport replays that same answer, parameterized
        #: by this run's upload identity - it never answers a stage itself.
        self._uploads = uploads if uploads is not None else []

    async def create(self, **kwargs):
        self._observed_count += 1
        facts = _request_facts(kwargs)
        self.observed_requests.append(tuple(facts["contents"]))
        # The maintained facts bound each content to a prefix; a stage's own
        # instruction is longer than that prefix, so a case that asks what the
        # provider ACTUALLY received - which record's bytes the receipt showed
        # it and which it only named - reads this untruncated copy of the same
        # messages the maintained transport was handed. It is the same read-only
        # observation, bounded only to what the request carried.
        received = tuple(
            str(item.get("content") or "")
            for item in kwargs.get("messages") or ()
            if isinstance(item, dict)
        )
        self.observed_contents.append(received)
        self.observed_messages.append(
            tuple(
                {
                    "role": str(item.get("role") or ""),
                    "content": str(item.get("content") or ""),
                    "name": item.get("name"),
                    "tool_call_id": item.get("tool_call_id"),
                    "tool_calls": tuple(
                        {
                            "id": tc.get("id"),
                            "name": (tc.get("function") or {}).get("name"),
                        }
                        for tc in (item.get("tool_calls") or ())
                        if isinstance(tc, dict)
                    ),
                }
                for item in kwargs.get("messages") or ()
                if isinstance(item, dict)
            )
        )
        self.observed_tools.append(tuple(facts["tools"]))
        from tests.fixtures.planning_v2.model_transport import (
            _seen_facts,
            _Stream,
            error_fixture,
        )

        super()._record(facts)
        self._requests += 1
        self._seen.append(_seen_facts(self._requests, facts))
        index = self._consumed
        if index < len(self._responses) and self._responses[index].get("request_keyed"):
            # A request-keyed run: the canned answer is SELECTED by what the
            # stage actually received, not by its position. Each candidate
            # names the markers its answer was written for (with the same
            # ``@evidence:<i>`` placeholders the answer itself carries, so a
            # needle names this run's record identity); the first candidate
            # whose markers are all present in the request answers it. A
            # request no candidate describes is refused like the maintained
            # door refuses an unexpected request - never answered from the
            # tail, and an answer whose markers the stage never carried can
            # never be the one served.
            matched = None
            while index < len(self._responses) and self._responses[index].get("request_keyed"):
                if self._markers_match(self._responses[index], facts, received):
                    matched = index
                    break
                index += 1
            if matched is None:
                raise AssertionError(
                    "no request-keyed scripted answer matches the markers this "
                    f"stage's request actually carried (request {self._requests})"
                )
            entry = self._responses[matched]
            self._consumed = matched + 1
        else:
            if index >= len(self._responses):
                raise AssertionError(
                    "exhausted static script: the request beyond the script's "
                    f"{len(self._responses)} entries gets no scripted answer "
                    f"(request {self._requests})"
                )
            entry = self._responses[index]
            self._check_expects(entry, facts)
            self._consumed += 1
        answer = entry.get("answer", {})
        if answer.get("raises") is not None:
            raise error_fixture("openai", str(answer["raises"]))
        return _Stream(self._chunks(answer), self)

    def _markers_match(self, entry: dict, facts: dict, received: tuple[str, ...]) -> bool:
        """Whether every marker a request-keyed answer declares is in the request.

        The needles are the maintained ``expects`` markers, with the journey's
        own ``@evidence:<i>`` placeholders resolved to the citation tokens this
        run admitted - so a needle can name WHICH record's markers it keys on,
        and the fixture never decides what the stage cited, only which canned
        answer the received markers fit. The needles are matched against the
        complete contents the transport was handed, not the maintained bounded
        prefix: a citation surface's markers sit past that prefix.
        """

        expects = entry.get("expects") or {}
        for needle in expects.get("contains") or ():
            resolved = re.sub(
                r"@evidence:(\d+)",
                lambda match: self._evidence[int(match.group(1))],
                str(needle),
            )
            if not any(resolved in content for content in received):
                return False
        for name in expects.get("tools_include") or ():
            if name not in facts["tools"]:
                return False
        return True

    def _chunks(self, answer: dict) -> list:
        from tests.providers.conftest import sdk_chunk

        parts = answer.get("parts")
        if parts is None:
            call = answer.get("tool_call")
            if isinstance(call, dict) and isinstance(call.get("arguments"), dict):
                answer = {
                    **answer,
                    "tool_call": {
                        **call,
                        "arguments": self._resolve_uploads(call["arguments"]),
                    },
                }
            return super()._chunks(answer)
        chunks = [sdk_chunk(content=self._resolve_evidence(part)) for part in parts]
        usage = answer.get("usage")
        chunks.append(
            sdk_chunk(
                finish_reason=str(answer.get("finish_reason") or "stop"),
                usage=tuple(usage) if usage is not None else None,
            )
        )
        return chunks

    def _resolve_uploads(self, arguments: dict) -> dict:
        """Replay the canned answer with this run's upload/connector identities.

        A canned tool call names an input by ``@upload:<i>`` and a connector
        by ``@connector:<i>``; the real model would have echoed the artifact
        id the browser just uploaded or the connector id the submission
        selected, so the transport substitutes that identity here. It reads
        only the journey's own uploads and connectors - it never decides
        which input a step takes or which connector serves.
        """

        def _identity(token):
            if not isinstance(token, str):
                return token
            if token.startswith("@upload:"):
                return self._uploads[int(token.split(":", 1)[1])]
            if token.startswith("@connector:"):
                return self._connectors[int(token.split(":", 1)[1])]
            return token

        resolved = {}
        for key, value in arguments.items():
            if isinstance(value, dict):
                resolved[key] = {
                    name: _identity(token) for name, token in value.items()
                }
            else:
                resolved[key] = _identity(value)
        return resolved

    def _resolve_evidence(self, part) -> str:
        """Replay a canned answer with the citation tokens this run admitted.

        A canned answer names a citation by ``@evidence:<i>`` because the real
        model would have echoed the token the stage's own prompt carried, and
        that token names this run's identities. The transport substitutes that
        same token here; it reads only the journey's own admitted tokens.
        """

        if not isinstance(part, str):
            return part
        return re.sub(
            r"@evidence:(\d+)",
            lambda match: self._evidence[int(match.group(1))],
            part,
        )

    @property
    def observed_requests_count(self) -> int:
        return self._observed_count


class ThreadRecordingSaver(InMemorySaver):
    """CREDENTIAL-FREE IN-MEMORY SAVER STAND-IN for the guarded durable saver.

    The production saver is :class:`GuardedPostgresSaver`
    (:mod:`src.openship.runs.sessions.checkpointer`), PostgreSQL-backed, so no
    credential-free lane can drive it: this stand-in covers the credential-free
    HALF of the connected journey only, and the guarded-durable-saver half of
    G0 stays OPEN until the user authorizes the PostgreSQL lane. It is injected
    at the worker's declared checkpointer edge (never built inside the worker),
    and the maintained in-memory checkpoint code answers unchanged; this
    subclass only notes the thread ids it was driven under, which is what the
    connected continuity cases read back.

    The maintained in-memory checkpoint code answers unchanged; this subclass
    only notes the thread ids it was driven under, which is what the connected
    continuity cases read back.
    """

    def __init__(self, *, observed_threads: list[str]):
        super().__init__()
        self._observed_threads = observed_threads

    def _observed(self, config) -> None:
        configurable = (config or {}).get("configurable") or {}
        thread_id = configurable.get("thread_id")
        if thread_id is not None and str(thread_id) not in self._observed_threads:
            self._observed_threads.append(str(thread_id))

    def get_tuple(self, config):
        self._observed(config)
        return super().get_tuple(config)

    def get_state(self, config):
        self._observed(config)
        return super().get_state(config)

    def put(self, config, *args, **kwargs):
        self._observed(config)
        return super().put(config, *args, **kwargs)

    def put_writes(self, config, *args, **kwargs):
        self._observed(config)
        return super().put_writes(config, *args, **kwargs)


class NativeJourney:
    """One credential-free native journey over the application's own doors."""

    def __init__(
        self,
        monkeypatch,
        client,
        headers: dict,
        tmp_path,
        *,
        scenario: str = "ordinary-two-turns",
        tools: bool = False,
        pinned_episode: bool = False,
        profile_limits: dict | None = None,
        session_factory=TestSessionLocal,
        checkpointer=_INJECT_STAND_IN,
    ):
        if scenario not in _SCENARIO_SCRIPTS:
            raise AssertionError(
                f"no native scenario script {scenario!r}: the lane answers only "
                "from its pre-generated scenarios"
            )
        self.headers = headers
        self.client = client
        self.tmp_path = Path(tmp_path)
        self._monkeypatch = monkeypatch
        #: The application's session factory. Credential-free default: the
        #: shared SQLite lane. The authorized durable lane passes the session
        #: factory of its own test-owned PostgreSQL schema; nothing else about
        #: the journey changes.
        self.db_factory = session_factory
        #: The rollout gate this installation runs under. The deployment default
        #: stays False everywhere else; this lane names its own gate explicitly.
        monkeypatch.setattr(settings, "planning_v2_enabled", True)
        self.tools = tools
        #: Uploads this journey landed, in order: the client attaches the
        #: uploads it just made to the turn it submits, as the browser does.
        self.uploaded_ids: list[str] = []
        #: Connectors this journey's submissions selected, in order: a canned
        #: tool call names one by ``@connector:<i>`` and the transport replays
        #: it with this run's connector identity.
        self.connector_ids: list[str] = []
        self.connector_selections: dict[str, str] = {}
        #: The episode this journey's turns run under. A pinned leg names
        #: ``scenario="pinned-episode"`` through the admission contract's own
        #: field on every turn, so the pre-claim door resolves the exact pinned
        #: ceilings from the submitted scenario - validated against the lane's
        #: own profile snapshot, refused rather than lowered when it cannot
        #: admit them. An ordinary leg names nothing and keeps the deployment's
        #: defaults; a profile that declares caps without naming the scenario
        #: stays an ordinary episode, because the scenario is what the door
        #: reads, not the caps.
        self.pinned_episode = pinned_episode
        if tools:
            # A tool lane declares the installation the maintained chat-tool
            # authority expects: one qualified OpenAI profile with sequential
            # tool-call support and no fallback, and the capabilities this
            # deployment enables.
            from tests.conftest import configure_profiles, profile_spec

            spec = profile_spec("primary-fixture")
            spec["capabilities"].update({"tool_calls": True, "parallel_tool_calls": False})
            if profile_limits is not None:
                # A lane that needs more than the deployment's default task
                # ceilings declares them the way an operator does: the profile
                # itself carries the caps, so the admission door resolves a
                # snapshot that can admit them - nothing about the product
                # changes and no authority function is replaced.
                spec["limits"] = dict(profile_limits)
            configure_profiles(monkeypatch, [spec], "primary-fixture")
            monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
        #: Citation tokens this journey's earlier turns admitted, in order: a
        #: later canned answer names one by ``@evidence:<i>`` and the recording
        #: transport replays it with this run's token. Cleared per conversation,
        #: in place - the transport holds this same list.
        self.evidence_tokens: list[str] = []
        self.transport = _RecordingScriptTransport(
            load_script(scenario),
            uploads=self.uploaded_ids,
            evidence=self.evidence_tokens,
            connectors=self.connector_ids,
            record_path=self.tmp_path / "model-transport-calls.jsonl",
        )
        #: The maintained adapter's SDK-client door is poisoned: an attempt to
        #: build a real provider client records and raises, so the lane can
        #: prove nothing fell back to a live provider anywhere.
        self.live_factory_calls: list[str] = []
        install_static_model(
            monkeypatch, self.transport, poison_factory_calls=self.live_factory_calls
        )
        self.threads: list[str] = []
        #: Credential-free default: the in-memory stand-in at the worker's
        #: declared injection edge, exactly as disclosed. Passing
        #: ``checkpointer=None`` injects NOTHING, so the production worker
        #: builds its own :class:`GuardedPostgresSaver` on its own PostgreSQL
        #: connection - what the authorized durable G0 lane drives. No third
        #: saver shape exists here.
        self.saver = (
            ThreadRecordingSaver(observed_threads=self.threads)
            if checkpointer is _INJECT_STAND_IN
            else checkpointer
        )
        self.storage_root = self.tmp_path / "artifacts"
        self.storage_id = uuid.uuid4()
        monkeypatch.setattr(settings, "artifact_root", self.storage_root)
        monkeypatch.setattr(settings, "artifact_storage_id", self.storage_id)
        store = LocalArtifactStore(self.storage_root, self.storage_id)
        store.initialize()
        self.store = store
        monkeypatch.setattr(
            "src.openship.artifacts.routes.configured_store", lambda: store
        )
        from src.openship.workspace.store import ConversationWorkspaceStore

        self.workspace_root = self.tmp_path / "workspaces"
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(settings, "workspace_root", self.workspace_root)
        self.workspace_store = ConversationWorkspaceStore(self.workspace_root)
        self.conversation_id: str | None = None
        self.worker_restarts = 0
        #: Manual outcomes this journey asks the maintained import door to
        #: join into the NEXT native run's session, in order.
        self.pending_imports: list[str] = []
        self.imported_outcomes: list[str] = []
        self.import_refusals: list[str] = []
        self.live_claims: list[Claim] = []

    def open_transport_gates(self) -> None:
        """Open this installation's own transport gates, as a deployment does."""
        with self.db_factory() as db:
            transport = db.get(MessageTransportState, 1)
            assert transport is not None, "the migration seeds the transport gate"
            transport.active = True
            transport.execution_open = True
            db.commit()

    def close_transport_gates(self) -> None:
        """Close this installation's own transport gates, as a cutover does.

        A closed window pauses new publication accounting; durable submissions
        still land in the outbox, and the lane re-opens the gates before it
        claims the command, exactly as the maintained cutover legs do.
        """
        with self.db_factory() as db:
            transport = db.get(MessageTransportState, 1)
            assert transport is not None, "the migration seeds the transport gate"
            transport.active = False
            transport.execution_open = False
            db.commit()

    def create_conversation(self, title: str = "Native lane") -> str:
        """Create one conversation through the application's creation door."""
        response = self.client.post(
            "/api/conversations", json={"title": title}, headers=self.headers
        )
        assert response.status_code == 201, f"creation refused: {response.text}"
        self.conversation_id = str(response.json()["id"])
        # Uploads belong to the conversation they were landed into: a later
        # conversation's submits carry only its own admitted ids. Clear in
        # place - the recording transport holds this same list.
        self.uploaded_ids.clear()
        self.evidence_tokens.clear()
        self.open_transport_gates()
        return self.conversation_id

    def upload_csv(self, name: str, data: str) -> str:
        """Land input bytes through the artifact upload door; bytes only."""
        assert self.conversation_id is not None, "no conversation to upload into"
        body = data.encode()
        digest = hashlib.sha256(body).digest()
        response = self.client.post(
            f"/api/conversations/{self.conversation_id}/artifacts",
            content=body,
            headers={
                **self.headers,
                "Idempotency-Key": str(uuid.uuid4()),
                "Digest": "sha-256=" + base64.b64encode(digest).decode(),
                "X-Artifact-Name": name,
                "Content-Type": "text/plain",
            },
        )
        assert response.status_code == 201, f"upload refused: {response.text}"
        self.uploaded_ids.append(str(response.json()["id"]))
        return str(response.json()["id"])

    def set_agent_mode(self, mode: str, expected_revision: int = 1) -> None:
        """Write this account's agent-mode preference through its own door.

        The connected task lane runs under ``auto`` mode: the inbox freezes the
        account's current preference into the admitted snapshot, so the lane
        states its own mode the way the browser's preference dialog does - a
        compare-and-swap from the creation default revision - rather than
        smuggling a mode past admission. A lane that restates the preference
        again passes the revision its previous write landed.
        """
        response = self.client.patch(
            "/api/auth/preferences",
            json={"agent_mode": mode, "expected_revision": expected_revision},
            headers=self.headers,
        )
        assert response.status_code == 200, f"preference write refused: {response.text}"

    def submit(self, text: str, *, artifact_ids=None, scenario: str | None = None) -> dict:
        """Admit one message through real inbox admission and return its reply.

        A pinned leg names its scenario through the admission contract's own
        field, so the inbox entry carries it exactly as a submission does and
        the pre-claim admission door resolves the pinned ceilings from it.
        """
        assert self.conversation_id is not None, "no conversation to submit into"
        payload = {
            "content": text,
            "client_request_id": str(uuid.uuid4()),
        }
        if scenario is not None:
            payload["scenario"] = scenario
        if self.tools:
            # The tool lane submits the uploads it just landed, exactly as the
            # browser client does; the ordinary lane keeps its plain shape.
            payload["enable_tools"] = True
            attached = (
                list(self.uploaded_ids) if artifact_ids is None else list(artifact_ids)
            )
            if attached:
                payload["artifact_ids"] = attached
            # The ability lane relies on the installation's sole eligible
            # connector per service: the maintained selection door resolves
            # a sole eligible record without an explicit selection, exactly
            # as a project that connected one service does.
        response = self.client.post(
            f"/api/runs/{self.conversation_id}/messages",
            json=payload,
            headers=self.headers,
        )
        return {
            "status_code": response.status_code,
            "body": response.json() if response.status_code == 202 else None,
        }

    def retune_profile_limits(self, limits: dict) -> None:
        """Re-declare the installation's profile caps between turns.

        An operator editing the profile is a real installation action: the NEXT
        admission resolves its run ceilings from what the profile now declares,
        and the profile pin is re-resolved for that turn. Nothing about the
        product changes - the same door reads the same declaration.
        """

        from tests.conftest import configure_profiles, profile_spec

        spec = profile_spec("primary-fixture")
        spec["capabilities"].update({"tool_calls": True, "parallel_tool_calls": False})
        spec["limits"] = dict(limits)
        configure_profiles(self._monkeypatch, [spec], "primary-fixture")

    def attach_artifact(self, artifact_id: str) -> int:
        """Note an artifact this conversation already owns as this turn's input.

        A follow-up turn names an EARLIER artifact instead of uploading it
        again: the browser echoes the identity the conversation already carries,
        and the canned tool call names that input by the same ``@upload:<i>``
        placeholder the recording transport resolves. The index this returns is
        the one the scenario script's placeholder names.
        """
        self.uploaded_ids.append(str(artifact_id))
        return len(self.uploaded_ids) - 1

    def submit_turn(self, text: str, *, artifact_ids=(), scenario: str | None = None) -> str:
        """Admit one tool turn through the product's own doors.

        Nothing is written past the doors here: the turn goes through the same
        public admission door the browser uses, so the inbox entry, its request
        digest and its ordinal are the ones the maintained admission door
        computes, and the maintained promotion door queues the command. A
        pinned leg names ``scenario="pinned-episode"`` through that same door,
        so the pre-claim admission resolves the episode's exact pinned ceilings
        from the submitted scenario - validated against the lane's own profile
        snapshot, refused rather than lowered when it cannot admit them. The
        account's agent-mode preference is written through its own preference
        door before the turn is sent, so the frozen mode the admission captures
        is the one this lane stated.
        """

        if scenario is None and self.pinned_episode:
            scenario = "pinned-episode"
        reply = self.submit(text, artifact_ids=list(artifact_ids), scenario=scenario)
        assert reply["status_code"] == 202, (
            f"the admission door refused its own turn: {reply['status_code']}"
        )
        body = reply["body"]
        assert body is not None and body["status"] == "promoted", (
            f"the promotion door left this turn unqueued: {body}"
        )
        assert body["run_id"] is not None, "the promoted turn has no run to claim"
        return str(body["run_id"])

    def manual_tool_run(self, command) -> str:
        """Submit one manual tool command through the maintained service door."""
        from src.openship.chat.models import Conversation
        from src.openship.runs.service import submit_tool_run

        assert self.conversation_id is not None, "no conversation to run a manual tool under"
        with self.db_factory() as db:
            conversation = db.get(Conversation, uuid.UUID(self.conversation_id))
            assert conversation is not None
            run = submit_tool_run(db, conversation.user_id, conversation.id, command)
            db.commit()
            return str(run.id)

    def manual_tool_command(self, command) -> dict:
        """Submit one manual tool command through the real manual API route.

        The maintained browser door: ``POST /api/runs/{conversation_id}/tools``
        lands a model-free tool run the real worker then executes.
        """
        assert self.conversation_id is not None, "no conversation to run a manual tool under"
        response = self.client.post(
            f"/api/runs/{self.conversation_id}/tools",
            json=json.loads(command.model_dump_json()),
            headers=self.headers,
        )
        return {
            "status_code": response.status_code,
            "body": response.json() if response.status_code == 202 else None,
        }

    def drain_tool_runs(self) -> list[bool]:
        """Run the real worker over the queued model-free tool commands."""
        processed: list[bool] = []
        while True:
            claim = self._next_tool_claim()
            if claim is None:
                return processed
            worker = self.restart_worker()
            try:
                processed.append(worker.process_job(claim))
            finally:
                worker.engine.dispose()

    def _next_tool_claim(self) -> Claim | None:
        with self.db_factory() as db:
            transport = db.get(MessageTransportState, 1)
            if transport is None or not transport.active or self.conversation_id is None:
                return None
            command = (
                db.query(Outbox)
                .join(Run)
                .filter(
                    Outbox.destination == "command",
                    Outbox.type == "run.execute",
                    Outbox.conversation_id == uuid.UUID(self.conversation_id),
                    Run.kind == "tool",
                    Run.status == "queued",
                )
                .order_by(Outbox.created_at)
                .first()
            )
            if command is None:
                return None
            decision = claim_run(
                db,
                run_id=command.run_id,
                generation=command.dispatch_generation,
                epoch=transport.transport_epoch,
                worker_id=f"native-lane-{self.worker_restarts + 1}",
                lease_seconds=600,
            )
            db.commit()
            if decision.kind != "claimed":
                raise AssertionError(
                    f"the queue refused its own tool command: {decision.kind} code={decision.code}"
                )
            return decision.claim

    def drain(self) -> list[bool]:
        """Run the real worker over every queued command this installation holds."""
        processed: list[bool] = []
        while True:
            claim = self._next_claim()
            if claim is None:
                return processed
            self.live_claims.append(claim)
            self._import_pending_manual_outcomes(claim)
            worker = self.restart_worker()
            try:
                processed.append(worker.process_job(claim))
            finally:
                worker.engine.dispose()

    def claim_live_writer(self) -> Claim | None:
        """Claim the next queued v6 command and leave its writer LIVE.

        The maintained queue door decides the acquisition; the journey keeps
        the claim instead of running it, so a second writer can be pointed at
        the same session while this one still holds it.
        """
        return self._next_claim()

    def claim_live_tool_writer(self) -> Claim | None:
        """Claim the next queued model-free tool command and leave it LIVE.

        The maintained queue door decides the acquisition; the journey keeps
        the claim instead of running it, so a second live writer exists while
        another writer still holds its own lease.
        """
        return self._next_tool_claim()

    def settle_live_writer(self, claim: Claim) -> bool:
        """Run the real worker over one live claim this lane already holds.

        The worker presents the claim's own worker identity: the lease door
        compares the persisted job owner against the worker driving it, so a
        claim held across other restarts settles only under its holder.
        """
        self.worker_restarts += 1
        fields: dict = {
            "worker_id": claim.worker_id,
            "session_factory": self.db_factory,
        }
        if self.saver is not None:
            fields["checkpointer"] = self.saver
        worker = Worker(**fields)
        try:
            return worker.process_job(claim)
        finally:
            worker.engine.dispose()

    def _import_pending_manual_outcomes(self, claim: Claim) -> None:
        """Drive the maintained session import door under a live claim.

        The fixture only hands the door its outcome; the door itself decides
        ownership, once-only serialization and the session's writer state.
        """
        from src.openship.runs.models import Run
        from src.openship.runs.sessions.admission import (
            SessionAdmissionError,
            acquire_session_owner,
            import_manual_outcome,
        )

        while self.pending_imports:
            outcome_id = uuid.UUID(self.pending_imports[0])
            with self.db_factory() as db:
                run = db.get(Run, claim.run_id)
                if run is None or run.session_id is None:
                    self.pending_imports.pop(0)
                    continue
                try:
                    acquire_session_owner(db, claim=claim)
                    import_manual_outcome(
                        db,
                        session_id=run.session_id,
                        claim=claim,
                        outcome_id=outcome_id,
                    )
                    db.commit()
                    self.imported_outcomes.append(str(outcome_id))
                    self.pending_imports.pop(0)
                except SessionAdmissionError as refused:
                    db.rollback()
                    self.import_refusals.append(str(refused))
                    return

    def _next_claim(self) -> Claim | None:
        """Claim the next queued v6 command through the maintained command door."""
        with self.db_factory() as db:
            transport = db.get(MessageTransportState, 1)
            if transport is None or not transport.active or self.conversation_id is None:
                return None
            command = (
                db.query(Outbox)
                .join(Run)
                .join(RunJob, RunJob.run_id == Run.id)
                .filter(
                    Outbox.destination == "command",
                    Outbox.type == "run.execute",
                    Outbox.conversation_id == uuid.UUID(self.conversation_id),
                    Run.status == "queued",
                    Run.graph_version == 6,
                    # A re-queued lease leaves its stale command in the Outbox: the
                    # product delivery hook acks it, so the lane claims only the
                    # current generation.
                    Outbox.dispatch_generation == RunJob.dispatch_generation,
                )
                .order_by(Outbox.created_at)
                .first()
            )
            if command is None:
                return None
            decision = claim_run(
                db,
                run_id=command.run_id,
                generation=command.dispatch_generation,
                epoch=transport.transport_epoch,
                worker_id=f"native-lane-{self.worker_restarts + 1}",
                lease_seconds=600,
            )
            db.commit()
            if decision.kind != "claimed":
                raise AssertionError(
                    f"the queue refused its own command: {decision.kind} "
                    f"code={decision.code}"
                )
            return decision.claim

    def restart_worker(self) -> Worker:
        """A fresh worker over the same installation: the restart boundary."""
        self.worker_restarts += 1
        fields: dict = {
            "worker_id": f"native-lane-{self.worker_restarts}",
            "session_factory": self.db_factory,
        }
        if self.saver is not None:
            #: The credential-free shape: injection at the declared edge.
            fields["checkpointer"] = self.saver
        return Worker(**fields)

    def snapshot(self) -> dict:
        """The public view the browser reloads: the conversation's own messages."""
        assert self.conversation_id is not None, "no conversation to read back"
        response = self.client.get(
            f"/api/conversations/{self.conversation_id}/messages",
            headers=self.headers,
        )
        assert response.status_code == 200, f"snapshot read refused: {response.text}"
        return {"messages": response.json()}

    def enable_sandbox(self):
        """Install the maintained sandbox transport over a real local execution.

        The one external edge the connected task lane replaces is the sandbox's
        HTTP transport - nothing else. What the transport answers is no longer
        canned bytes this lane declared: the transport stages exactly the bytes
        the gateway uploaded, runs exactly the program the step submitted, and
        lists and downloads exactly the files that execution produced. A published
        output therefore only agrees when the SUBMITTED program computed it from
        the STAGED bytes - a fixture that answered expected bytes without the
        inputs agreeing cannot pass here.

        The sandbox filesystem is a local directory under this lane's own
        temporary root; the program runs with the same environment the client
        asked for, so the step's own input/output doors are the ones exercised.
        """
        from email import policy
        from email.parser import BytesParser

        import httpx

        from tests.sandboxes.test_tool import ANALYSIS_ID, Provider, enable_sandbox

        prior = {
            item.strip()
            for item in str(settings.tool_enabled_ids or "").split(",")
            if item.strip()
        }
        enable_sandbox(self._monkeypatch, self.tmp_path)
        # This lane runs the general Python capability, not the analysis one,
        # and keeps whatever else the lane already enabled: a two-step plan
        # names a workspace capability alongside the sandbox one.
        enabled = (prior - {ANALYSIS_ID}) | {"python_execute"}
        self._monkeypatch.setattr(settings, "tool_enabled_ids", ",".join(sorted(enabled)))
        # A plan step may name a managed sandbox profile only when this
        # installation mounts a catalog that carries it, so the lane seeds the
        # reviewed lane catalog before the run pins its own profile snapshot.
        from src.openship.sandboxes.profiles import runtime_catalog
        from tests.test_task_profile_selection import _all_profiles, _catalog

        # The mount belongs to this journey's turn: monkeypatch restores the
        # installation's previous mount at teardown, so a later module in the
        # same lane process sees what it started with, not this catalog.
        self._monkeypatch.setattr(
            "src.openship.sandboxes.profiles._runtime_catalog",
            _catalog(_all_profiles()),
        )
        mounted_catalog = runtime_catalog()
        self._monkeypatch.setattr(settings, "sandbox_profile_id", "standard")
        self._monkeypatch.setattr(
            "src.openship.sandboxes.profiles.load_runtime_catalog",
            lambda _path=None: mounted_catalog,
        )
        provider = Provider()
        root = self.tmp_path / "sandbox-legs"
        staged: dict[str, bytes] = {}

        def _local(path: str) -> Path:
            return root / path.removeprefix("/")

        def _upload(request):
            # The maintained client uploads the source, the parameters and every
            # staged input as multipart; the transport records the bytes it was
            # handed under the sandbox paths it was asked to write them at.
            envelope = (
                b"Content-Type: "
                + request.headers["content-type"].encode()
                + b"\r\nMIME-Version: 1.0\r\n\r\n"
                + request.content
            )
            parts = [
                part.get_payload(decode=True)
                for part in BytesParser(policy=policy.default).parsebytes(envelope).iter_parts()
            ]
            metadata, content = parts[0], parts[1]
            staged[json.loads(metadata)["path"]] = content

        def command_response(body):
            # The command body names the sandbox directory, the program path and
            # the environment the client staged the inputs under: the transport
            # replays that request on a local filesystem, so the program runs
            # over the staged bytes and the outputs are whatever it wrote.
            directory = body["cwd"]
            for path in (directory, body["envs"]["OPENSHIP_INPUT_DIR"], body["envs"]["OPENSHIP_OUTPUT_DIR"]):
                _local(path).mkdir(parents=True, exist_ok=True)
            for path, content in staged.items():
                target = _local(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            argv = list(body["argv"])
            argv[0] = sys.executable
            argv[1:] = [str(_local(item)) for item in argv[1:]]
            envs = {key: str(_local(value)) for key, value in body["envs"].items()}
            completed = subprocess.run(
                argv,
                cwd=str(_local(directory)),
                env=envs,
                capture_output=True,
                timeout=60,
                check=False,
            )
            staged.clear()
            frames = []
            for stream, kind in ((completed.stdout, "stdout"), (completed.stderr, "stderr")):
                text = stream.decode(errors="replace")
                if text:
                    frames.append(json.dumps({"type": kind, "text": text}))
            frames.append(json.dumps({"type": "execution_complete", "exit_code": completed.returncode}))
            return httpx.Response(200, content=("\n".join(frames) + "\n").encode())

        def listing(outputs_dir):
            # The listing door answers with the files this leg's execution wrote.
            directory = _local(outputs_dir)
            if not directory.is_dir():
                return []
            return [
                {
                    "path": f"{outputs_dir}/{entry.name}",
                    "size": entry.stat().st_size,
                    "type": "file",
                }
                for entry in sorted(directory.iterdir())
                if entry.is_file()
            ]

        def download(path):
            source = _local(path)
            return source.read_bytes() if source.is_file() else None

        def route(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/files/upload"):
                _upload(request)
            elif request.method == "POST" and request.url.path.endswith("/directories"):
                for path in json.loads(request.content):
                    _local(path).mkdir(parents=True, exist_ok=True)
            return Provider.route(provider, request)

        provider.command_response = command_response
        provider.listing = listing
        provider.download = download
        # The maintained Provider's own route answers every edge; this one adds
        # the staging and directory edges the local execution needs, then hands
        # over to the maintained route unchanged.
        provider.route = route
        provider.install(self._monkeypatch)
        self.sandbox_provider = provider

    def enable_capabilities(self, *capability_ids: str) -> None:
        """Enable more maintained capabilities on this installation.

        The deployment's enablement door is the settings list the maintained
        chat-tool authority reads; this only restates what the lane enables.
        """
        enabled = {item.strip() for item in str(settings.tool_enabled_ids or "").split(",") if item.strip()}
        enabled.update(capability_ids)
        self._monkeypatch.setattr(
            settings, "tool_enabled_ids", ",".join(sorted(enabled))
        )

    def seed_connector(self, kind: str) -> str:
        """Create one project connector through the maintained service door."""
        from src.openship.auth.models import User
        from src.openship.chat.models import Conversation
        from tests.fixtures.planning_v2.ability_transports import (
            install_connector_keys,
            seed_connector,
        )

        install_connector_keys(self._monkeypatch, self.tmp_path)
        with self.db_factory() as db:
            conversation = db.get(Conversation, uuid.UUID(self.conversation_id))
            assert conversation is not None, "no conversation to scope a connector for"
            user = db.get(User, conversation.user_id)
            assert user is not None, "the lane's conversation has no owner user"
            connector_id = seed_connector(
                db, user, kind=kind, conversation_id=self.conversation_id
            )
            db.commit()
        self.connector_ids.append(str(connector_id))
        self.connector_selections[kind] = str(connector_id)
        return str(connector_id)

    def enable_search(self, kind: str, *, payload: dict) -> None:
        """Enable one maintained search capability with its static HTTP double."""
        from tests.fixtures.planning_v2.ability_transports import install_search_http

        self.seed_connector(kind)
        capability = f"{kind}_web_search"
        self.enable_capabilities(capability)
        self.transport_calls: list[dict] = []
        install_search_http(
            self._monkeypatch, kind=kind, payload=payload, calls=self.transport_calls
        )

    def enable_download_http(self, *, content: bytes) -> None:
        """Enable the maintained download capability with its static HTTP double."""
        from tests.fixtures.planning_v2.ability_transports import install_download_http

        self.enable_capabilities("download_file")
        self.download_calls: list[str] = []
        install_download_http(
            self._monkeypatch, content=content, calls=self.download_calls
        )

    def enable_aws(self, *, responses: dict, identity_account: str | None = None) -> None:
        """Enable the AWS read abilities over the maintained connector double."""
        from tests.fixtures.planning_v2.ability_transports import (
            install_aws_transport,
        )

        self.seed_connector("aws")
        self.enable_capabilities("aws_read_catalog", "aws_read")
        # The AWS reads are deployment-restricted by default: an operator
        # enables them through the maintained policy override door.
        from src.openship.capabilities.models import ToolPolicyOverride

        with self.db_factory() as db:
            db.merge(ToolPolicyOverride(capability_id="aws_read_catalog", enabled=True))
            db.merge(ToolPolicyOverride(capability_id="aws_read", enabled=True))
            db.commit()
        self.aws_requests: list = []
        install_aws_transport(
            self._monkeypatch,
            responses=responses,
            requests=self.aws_requests,
            identity_account=identity_account,
        )

    def enable_workspace(self) -> None:
        """Enable the maintained workspace abilities over the real store."""
        self.enable_capabilities("workspace_list_dir", "workspace_read_file")

    def seed_workspace_file(self, path: str, content: str) -> dict:
        """Seed one UTF-8 file in the current conversation's real workspace."""
        assert self.conversation_id is not None, "no conversation to seed workspace for"
        return self.workspace_store.write_file(
            uuid.UUID(self.conversation_id), path, content
        )

    @property
    def requests(self) -> int:
        """Model requests the maintained transport actually served."""
        return self.transport.observed_requests_count

    @property
    def script_consumed(self) -> int:
        return self.transport.script_consumed

    def ledger(self) -> dict:
        """Row counts the product wrote for THIS lane, read back through the models.

        Every count is scoped to the conversation this journey created: the
        credential-free lane shares one database across modules, so a count that
        swept the whole table would answer for someone else's lane. Scoping is by
        the durable links only - task rows by their conversation, plan/step/
        grant/decision/cycle/binding rows by the task they belong to, provider
        attempts by their run and tool attempts by their operation - never by a
        name prefix or a row this fixture wrote.
        """
        assert self.conversation_id is not None, "no conversation to count its ledger"
        conversation_id = uuid.UUID(self.conversation_id)
        from src.openship.execution.models import ToolAttempt, ToolOperation
        from src.openship.runs.tasks.models import (
            TaskDecisionRecord,
            TaskGrantRecord,
            TaskInputBinding,
            TaskPlanRecord,
            TaskRecord,
            TaskRepairCycle,
            TaskStepAttempt,
        )

        with self.db_factory() as db:
            runs = [
                row.id
                for row in db.query(Run).filter(Run.conversation_id == conversation_id).all()
            ]
            tasks = [
                row.id
                for row in db.query(TaskRecord).filter(
                    TaskRecord.conversation_id == conversation_id
                ).all()
            ]
            operations = [
                row.id
                for row in db.query(ToolOperation).filter(
                    ToolOperation.conversation_id == conversation_id
                ).all()
            ]

            def _by_task(table):
                return db.query(table).filter(table.task_id.in_(tasks)).count()

            return {
                "runs": len(runs),
                "tasks": len(tasks),
                "plans": _by_task(TaskPlanRecord),
                "cycles": _by_task(TaskRepairCycle),
                "step_attempts": _by_task(TaskStepAttempt),
                "input_bindings": _by_task(TaskInputBinding),
                "decisions": _by_task(TaskDecisionRecord),
                "grants": _by_task(TaskGrantRecord),
                "attempts": db.query(ProviderAttempt).filter(
                    ProviderAttempt.run_id.in_(runs)
                ).count(),
                "tool_attempts": db.query(ToolAttempt).filter(
                    ToolAttempt.operation_id.in_(operations)
                ).count(),
                "operations": len(operations),
            }
