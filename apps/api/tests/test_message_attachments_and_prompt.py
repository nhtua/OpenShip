"""Verify message attachment persistence and artifact filename rendering in stage prompts."""

import base64
import hashlib
import uuid

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.config import settings
from src.openship.runs.sessions.evidence import (
    EvidenceCatalog,
    EvidenceRef,
    _catalog_digest,
    format_selected_attachments,
    render_stage_prompt,
)


def _upload_text(client, headers, conversation_id: str, name: str, body: bytes) -> dict:
    digest = "sha-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
    response = client.post(
        f"/api/conversations/{conversation_id}/artifacts",
        content=body,
        headers={
            **headers,
            "Content-Type": "text/plain",
            "Digest": digest,
            "Idempotency-Key": str(uuid.uuid4()),
            "X-Artifact-Name": name,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_render_stage_prompt_includes_display_name_and_selected_attachments():
    digest_a = hashlib.sha256(b"hello world").hexdigest()
    digest_b = hashlib.sha256(b"other file").hexdigest()
    id_a = uuid.uuid4()
    id_b = uuid.uuid4()

    ref_a = EvidenceRef(
        kind="artifact",
        id=id_a,
        sha256=digest_a,
        size_bytes=11,
        media_type="text/plain",
        display_name="readme.md",
        availability="inspected",
    )
    ref_b = EvidenceRef(
        kind="artifact",
        id=id_b,
        sha256=digest_b,
        size_bytes=10,
        media_type="text/plain",
        display_name="notes.txt",
        availability="metadata",
    )
    refs_payload = {
        "session_id": uuid.uuid4(),
        "run_id": uuid.uuid4(),
        "admitted_message_ids": (),
        "message_refs": (),
        "artifact_refs": tuple(sorted((ref_a, ref_b), key=lambda item: (str(item.id), item.kind))),
        "result_refs": (),
    }
    catalog = EvidenceCatalog(**refs_payload, digest=_catalog_digest(refs_payload))

    rendered = render_stage_prompt(
        catalog,
        purpose="answer",
        excerpts={ref_a.token: (b"hello", 11)},
    )
    assert f'Name {ref_a.token}: name="readme.md"' in rendered.prompt
    assert f'Name {ref_b.token}: name="notes.txt"' in rendered.prompt
    assert f'{ref_b.token} [metadata]' in rendered.prompt
    line_a = next(line for line in rendered.prompt.splitlines() if line.startswith(ref_a.token))
    assert "[inspected] bytes read: hello" in line_a
    assert line_a.endswith("[truncated]")

    selected = format_selected_attachments(
        catalog,
        (ArtifactRef(id=id_a, sha256=digest_a, size_bytes=11, media_type="text/plain"),),
    )
    assert selected == f'Files attached to this turn: {ref_a.token} ("readme.md")'
    assert format_selected_attachments(catalog, ()) is None


def test_get_messages_returns_persisted_attachments_scoped_to_conversation(
    client, authorized_client, monkeypatch, tmp_path
):
    from src.openship.artifacts.filesystem import LocalArtifactStore

    storage_id = uuid.uuid4()
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", artifact_root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    LocalArtifactStore(artifact_root, storage_id).initialize()

    conv_a = client.post(
        "/api/conversations", json={"title": "A"}, headers=authorized_client
    ).json()["id"]
    conv_b = client.post(
        "/api/conversations", json={"title": "B"}, headers=authorized_client
    ).json()["id"]

    uploaded_a = _upload_text(client, authorized_client, conv_a, "readme.md", b"# Hello\n")
    foreign_b = _upload_text(client, authorized_client, conv_b, "secret.txt", b"secret\n")

    plain = client.post(
        f"/api/runs/{conv_a}/messages",
        json={"content": "plain message", "client_request_id": str(uuid.uuid4())},
        headers=authorized_client,
    )
    assert plain.status_code == 202, plain.text

    with_file = client.post(
        f"/api/runs/{conv_a}/messages",
        json={
            "content": "summarize attached file",
            "client_request_id": str(uuid.uuid4()),
            "enable_tools": True,
            "artifact_ids": [uploaded_a["id"], foreign_b["id"]],
        },
        headers=authorized_client,
    )
    assert with_file.status_code == 202, with_file.text

    messages = client.get(f"/api/conversations/{conv_a}/messages", headers=authorized_client)
    assert messages.status_code == 200
    items = messages.json()
    assert len(items) == 2
    assert "attachments" not in items[0]
    assert items[1]["attachments"] == [
        {
            "id": uploaded_a["id"],
            "name": "readme.md",
            "media_type": "text/plain",
            "size_bytes": 8,
            "status": "ready",
        }
    ]
