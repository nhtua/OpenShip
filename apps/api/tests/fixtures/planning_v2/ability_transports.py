# The ability-matrix fixture (Task 4 of the v6-native completion plan).
#
# Capability-specific doubles for the credential-free ability lane. Each one
# replaces ONLY an external I/O edge: the search HTTP payload, the download
# HTTP payload, the AWS STS/S3 wire beneath the real role broker, and the
# connector-key materialization. Admission, the graph, plan validation, the
# gateway, publication and verification always answer unchanged.  # rayloc:ignore
from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx

from src.openship.config import settings
from src.openship.connectors.aws.broker import AwsRoleBroker
from src.openship.connectors.service import (
    create_connector,
    create_project_aws_connector,
)
from src.openship.tools.search.http import BRAVE_SEARCH_ENDPOINT, TAVILY_SEARCH_ENDPOINT

SEARCH_API_KEY = "synthetic-ability-lane-search-key"  # rayloc:ignore
AWS_REGION = "us-east-1"
AWS_ACCOUNT_ID = "123456789012"
AWS_ROLE_ARN = "arn:aws:iam::123456789012:role/openship-basic-role"
AWS_ROLE_NAME = "openship-basic-role"
ROLE_ACCESS = "synthetic-role-access-key"  # rayloc:ignore
ROLE_SECRET = "synthetic-role-secret-key"  # rayloc:ignore
ROLE_TOKEN = "synthetic-role-session-token"  # rayloc:ignore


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


def _aws_http_transport(requests, *, responses, identity_account=None):
    """The maintained AWS double: canned STS/S3 HTTP BENEATH the real SDK.

    The real :class:`AwsRoleBroker` keeps its validation, session usability
    and role-exchange behaviour; the real boto client signs, serializes and
    parses. Only the wire is canned: every STS and service request answers
    from a static XML payload the same way the maintained cloud-observation
    lane does, so no credential-free leg reaches the network. ``identity_account``
    lets the negative witness make the canned caller-identity lie about its
    account so the REAL broker's verification - not the double - decides.
    """

    class _BodyStream(httpx.AsyncByteStream):
        def __init__(self, body: bytes):
            self.body = body

        async def __aiter__(self):
            yield self.body

        async def aclose(self):
            return None

    def _xml(tag, inner):
        return (
            f'<{tag}Response xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
            f"<{tag}Result>{inner}</{tag}Result>"
            f"<ResponseMetadata><RequestId>synthetic-request</RequestId>"
            f"</ResponseMetadata></{tag}Response>"
        ).encode()

    session_state = {"name": None}

    async def respond(request):
        requests.append(request)
        if request.url.host.startswith("sts."):
            parameters = parse_qs(request.content.decode("ascii"))
            action = parameters.get("Action", [None])[0]
            if action == "AssumeRole":
                session_state["name"] = parameters["RoleSessionName"][0]
                expiration = (datetime.now(UTC) + timedelta(seconds=900)).isoformat()
                inner = (
                    f"<Credentials><AccessKeyId>{ROLE_ACCESS}</AccessKeyId>"
                    f"<SecretAccessKey>{ROLE_SECRET}</SecretAccessKey>"
                    f"<SessionToken>{ROLE_TOKEN}</SessionToken>"
                    f"<Expiration>{expiration}</Expiration></Credentials>"
                    f"<AssumedRoleUser><AssumedRoleId>synthetic-role-id:"
                    f"{session_state['name']}</AssumedRoleId>"
                    f"<Arn>arn:aws:sts::{AWS_ACCOUNT_ID}:assumed-role/"
                    f"{AWS_ROLE_NAME}/{session_state['name']}</Arn></AssumedRoleUser>"
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/xml"},
                    stream=_BodyStream(_xml("AssumeRole", inner)),
                )
            assert action == "GetCallerIdentity"
            session_name = session_state["name"] or "openship-lane"
            account = identity_account or AWS_ACCOUNT_ID
            inner = (
                f"<UserId>synthetic-role-id:{session_name}</UserId>"
                f"<Account>{account}</Account>"
                f"<Arn>arn:aws:sts::{account}:assumed-role/"
                f"{AWS_ROLE_NAME}/{session_name}</Arn>"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/xml"},
                stream=_BodyStream(_xml("GetCallerIdentity", inner)),
            )
        if request.url.host.startswith("s3."):
            assert request.method == "GET"
            query = request.url.query.decode()
            if "list" in request.url.path or query in {"", "max-buckets=20"}:
                buckets = responses.get(("s3", "list_buckets"))
                names = (buckets or {}).get("Buckets", [{"Bucket": "synthetic"}])
                inner = (
                    f"<Owner><ID>{AWS_ACCOUNT_ID}</ID><DisplayName>synthetic</DisplayName></Owner>"
                    f"<Buckets>"
                    + "".join(
                        f"<Bucket><Name>{item['Bucket']}</Name>"
                        f"<CreationDate>2025-01-01T00:00:00.000Z</CreationDate></Bucket>"
                        for item in names
                    )
                    + "</Buckets>"
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "application/xml"},
                    stream=_BodyStream(
                        
                            b'<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                            + inner.encode()
                            + b"</ListAllMyBucketsResult>"
                        
                    ),
                )
            raise AssertionError(f"unexpected S3 request: {request.url.path}?{query}")
        raise AssertionError(f"unexpected AWS request host: {request.url.host}")

    return lambda _endpoint: httpx.MockTransport(respond)


def install_aws_transport(monkeypatch, *, responses, requests, identity_account=None):
    """Inject the canned transport into the REAL broker at every door.

    The broker itself - its connector validation, session usability and
    role-exchange verification - stays untouched; only the SDK's HTTP seam
    is canned, exactly as the maintained cloud-observation lane injects it.
    """
    transport = _aws_http_transport(requests, responses=responses, identity_account=identity_account)
    real = AwsRoleBroker

    def _broker(session_factory):
        return real(session_factory, transport_factory=transport)

    for module in (
        "src.openship.connectors.aws.broker",
        "src.openship.execution.gateway",
        "src.openship.connectors.readiness",
        "src.openship.connectors.blockers",
    ):
        monkeypatch.setattr(f"{module}.AwsRoleBroker", _broker)
    return requests


def install_download_http(monkeypatch, *, content, calls):
    """Replace only the download service's HTTP edge (maintained double)."""

    async def _fetch(url, control, write):
        calls.append(url)
        write(content)

    monkeypatch.setattr("src.openship.tools.download.tool.download_stream", _fetch)
