# The ability-matrix fixture (Task 4 of the v6-native completion plan).
#
# Capability-specific doubles for the credential-free ability lane. Each one
# replaces ONLY an external I/O edge: the search HTTP payload, the download
# HTTP payload, the AWS STS role acquisition and the AWS SDK client, and the
# connector-key materialization. Admission, the graph, plan validation, the
# gateway, publication and verification always answer unchanged.  # rayloc:ignore
from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from src.openship.config import settings
from src.openship.connectors.aws.broker import AwsRoleBroker
from src.openship.connectors.aws.clients import AwsRoleAccess
from src.openship.connectors.aws.read_catalog import (
    AwsReadCatalogError,
    require_read_operation,
)
from src.openship.connectors.service import (
    create_connector,
    create_project_aws_connector,
)
from src.openship.tools.search.http import BRAVE_SEARCH_ENDPOINT, TAVILY_SEARCH_ENDPOINT

SEARCH_API_KEY = "synthetic-ability-lane-search-key"  # rayloc:ignore
AWS_REGION = "us-east-1"
AWS_ACCOUNT_ID = "123456789012"
AWS_ROLE_ARN = "arn:aws:iam::123456789012:role/openship-basic-role"


def install_connector_keys(monkeypatch, tmp_path) -> None:
    """Materialize the installation's connector key ring for this lane."""
    encryption_path = tmp_path / "ability-connector-encryption.json"
    hmac_path = tmp_path / "ability-connector-hmac.json"
    for path, key in ((encryption_path, b"e" * 32), (hmac_path, b"h" * 32)):
        path.write_text(
            json.dumps(
                {
                    "active_key_id": "ability-test-v1",
                    "keys": {"ability-test-v1": base64.b64encode(key).decode("ascii")},
                }
            ),
            encoding="utf-8",
        )
        path.chmod(0o600)
    monkeypatch.setattr(settings, "connector_encryption_key_file", encryption_path)
    monkeypatch.setattr(settings, "connector_idempotency_hmac_key_file", hmac_path)
    monkeypatch.setattr(settings, "connector_installation_id", uuid.uuid4())


def seed_connector(db, user, *, kind, conversation_id, name=None):
    """Create one connector through the maintained service door.

    Search connectors are the installation's global operator connectors; the
    AWS read connector is the project's own, bootstrapped through the same
    door. Both are setup data the lane is allowed to seed.
    """
    from src.openship.connectors.aws.contracts import AwsBootstrapAuth
    from src.openship.workspace.models import Project

    if kind == "aws":
        from src.openship.chat.models import Conversation

        conversation = db.get(Conversation, uuid.UUID(str(conversation_id)))
        if conversation is None:
            raise AssertionError("the lane has no conversation to scope a connector for")
        project = db.get(Project, conversation.project_id)
        if project is None:
            raise AssertionError("the lane's conversation has no project to attach a connector to")
        result = create_project_aws_connector(
            db,
            actor=user,
            project_id=project.id,
            name=name or "ability aws read role",
            configuration_raw=_connector_configuration(kind),
            auth=AwsBootstrapAuth(
                access_key_id="synthetic-ability-access-key",
                secret_access_key="synthetic-ability-secret-key-value",
            ),
        )
        return uuid.UUID(str(result["id"]))

    monkeypatch_username = settings.connector_operator_username
    settings.connector_operator_username = user.username
    try:
        result = create_connector(
            db,
            actor=user,
            visibility="global",
            project_id=None,
            kind=kind,
            name=name or f"ability {kind}",
            configuration_raw=_connector_configuration(kind),
            api_key=SEARCH_API_KEY,
        )
    finally:
        settings.connector_operator_username = monkeypatch_username
    return uuid.UUID(str(result["id"]))


def _connector_configuration(kind):
    if kind == "aws":
        return {
            "schema_version": 1,
            "kind": "aws",
            "region": AWS_REGION,
            "expected_account_id": AWS_ACCOUNT_ID,
            "basic_role_arn": AWS_ROLE_ARN,
        }
    return {"schema_version": 1, "kind": kind}


def user_project_id(db, user) -> uuid.UUID:
    from src.openship.workspace.models import Project

    project = (
        db.query(Project)
        .filter(Project.owner_user_id == user.id)
        .order_by(Project.id)
        .first()
    )
    if project is None:
        raise AssertionError("the lane's account owns no project to attach a connector to")
    return project.id


class _FakeSearchHttp:
    """The maintained search HTTP double: one canned payload per call."""

    def __init__(self, endpoint, *, payload=None, calls=None, **kwargs):
        self.endpoint = endpoint
        self.payload = payload
        self.calls = calls if calls is not None else []
        self.kwargs = kwargs

    async def get_json(self, *, params, headers, control):
        self.calls.append({"params": params, "headers": headers})
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    async def post_json(self, *, json_body, headers, control):
        self.calls.append({"json_body": json_body, "headers": headers})
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def install_search_http(monkeypatch, *, kind, payload, calls):
    """Replace only the search service's HTTP edge with the maintained double."""
    module = (
        "src.openship.tools.search.brave"
        if kind == "brave"
        else "src.openship.tools.search.tavily"
    )
    endpoint = BRAVE_SEARCH_ENDPOINT if kind == "brave" else TAVILY_SEARCH_ENDPOINT

    def _fake(served_endpoint, **kwargs):
        assert served_endpoint == endpoint
        return _FakeSearchHttp(served_endpoint, payload=payload, calls=calls)

    monkeypatch.setattr(f"{module}.BoundedSearchHttp", _fake)


class _SdkContext:
    """The maintained AWS SDK double: canned client responses, no network."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []
        self.client_requests = []

    def client(self, service, *, region=None):
        self.client_requests.append((service, region))
        api_names = {}
        for (want_service, operation) in self.responses:
            if want_service != service:
                continue
            try:
                api_names[operation] = require_read_operation(service, operation).api_name
            except AwsReadCatalogError:
                # The read catalog only classifies the packaged read surface;
                # the SDK double still names a non-read operation the way the
                # client itself does.
                api_names[operation] = operation
        client = SimpleNamespace(
            meta=SimpleNamespace(
                method_to_api_mapping=dict(api_names),
                service_model=SimpleNamespace(operation_names=set(api_names.values())),
            ),
        )
        for want_service, operation in self.responses:
            if want_service != service:
                continue

            def _answer(response=self.responses[(want_service, operation)],
                        **parameters):
                return response

            setattr(client, operation, _answer)
        return client

    async def run(self, method, **parameters):
        self.calls.append(parameters)
        return method(**parameters)

    async def aclose(self):
        return None


class _BrokerStub:
    """Stands in for the broker half the credential-free lane cannot drive:
    the STS assume-role HTTP. The connector rows and their validation stay
    real; only the external role exchange is replaced."""

    def _validate_before_dispatch(self, **_kwargs):
        return None

    def _usable(self, _session, _now):
        return True

    def _now(self):
        return datetime.now(UTC)


def install_aws_role_access(monkeypatch, *, responses, accesses):
    """Replace only the AWS role acquisition + SDK client edges."""

    class _Acquiring(_BrokerStub):
        def __init__(self):
            self._sdk = _SdkContext(responses)
            self._accesses = accesses

        async def acquire(self, **kwargs):
            access = AwsRoleAccess(
                broker=self,
                project_id=kwargs["project_id"],
                reference=kwargs["reference"],
                run_id=kwargs["run_id"],
                control=kwargs["control"],
                request_budget=kwargs["request_budget"],
                configuration=SimpleNamespace(
                    region=AWS_REGION,
                    expected_account_id=AWS_ACCOUNT_ID,
                    basic_role_arn=AWS_ROLE_ARN,
                ),
                session=None,
                sdk_context=self._sdk,
                capability_id=kwargs["capability_id"],
                allowed_operations=kwargs["allowed_operations"],
            )
            self._accesses.append(access)
            return access

    monkeypatch.setattr(AwsRoleBroker, "acquire", _Acquiring().acquire)
    return accesses


def install_download_http(monkeypatch, *, content, calls):
    """Replace only the download service's HTTP edge (maintained double)."""

    async def _fetch(url, control, write):
        calls.append(url)
        write(content)

    monkeypatch.setattr("src.openship.tools.download.tool.download_stream", _fetch)
