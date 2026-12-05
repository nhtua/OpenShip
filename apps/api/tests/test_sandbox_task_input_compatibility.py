"""Task-input blockers must not change pre-v6 sandbox errors."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.execution.publication import ToolPublicationError
from src.openship.sandboxes.tool import prepare_execution
from tests.sandboxes.test_tool import Lane


def _ref(artifact):
    return ArtifactRef(
        id=artifact.id,
        sha256=artifact.sha256,
        size_bytes=artifact.size_bytes,
        media_type=artifact.media_type,
    )


def test_legacy_sandbox_input_keeps_legacy_storage_error_code(tmp_path):
    lane = Lane(tmp_path)
    try:
        source = lane.store_artifact(b"source")
        data = lane.store_artifact(b"input")
        (lane.store.root / data.relative_storage_key).unlink()
        request = SimpleNamespace(
            root_run_id=lane.run.id,
            source=_ref(source),
            inputs=(SimpleNamespace(alias="data", artifact=_ref(data)),),
        )

        with pytest.raises(ToolPublicationError) as refused:
            prepare_execution(lane.db, claim=lane.claim, request=request, store=lane.store)

        assert refused.value.code == "artifact_unavailable"
    finally:
        lane.db.close()
