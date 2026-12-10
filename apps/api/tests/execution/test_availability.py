"""Runtime-owned tool availability contains only safe per-capability state."""

from datetime import UTC, datetime, timedelta

from src.openship.config import settings
from src.openship.database.session import SessionLocal
from src.openship.execution.availability import (
    observe_tool_availability,
    publish_tool_availability,
    read_tool_availability,
)
from src.openship.execution.models import ToolAvailability


def test_each_search_tool_availability_depends_only_on_its_own_binding(monkeypatch):
    monkeypatch.setattr(
        settings, "tool_enabled_ids", "brave_web_search,tavily_web_search"
    )
    test_value = "<<NOT_A_CREDENTIAL>>"
    values = {
        "BRAVE_SEARCH_API_KEY": test_value,
        "TAVILY_API_KEY": None,
    }

    observations = observe_tool_availability(
        enabled_ids=settings.enabled_tool_ids,
        credential_check=lambda binding: values.get(binding) is not None,
    )

    actual = {item.capability_id: (item.available, item.reason) for item in observations}
    assert actual["brave_web_search"] == (True, None)
    assert actual["tavily_web_search"] == (False, "missing_credentials")
    assert actual["workspace_list_dir"] == (False, "disabled")
    assert actual["workspace_read_file"] == (False, "disabled")
    assert all(test_value not in repr(item) for item in observations)


def test_runtime_availability_upserts_safe_observations_and_expires_them(monkeypatch):
    monkeypatch.setattr(
        settings, "tool_enabled_ids", "brave_web_search,tavily_web_search"
    )
    db = SessionLocal()
    now = datetime.now(UTC)
    observations = observe_tool_availability(
        enabled_ids=settings.enabled_tool_ids,
        credential_check=lambda binding: binding == "BRAVE_SEARCH_API_KEY",
        observed_at=now,
    )

    publish_tool_availability(db, "availability-worker", observations)
    db.commit()
    publish_tool_availability(db, "availability-worker", observations)
    db.commit()

    rows = db.query(ToolAvailability).all()
    assert len(rows) == 21
    assert all(row.worker_id == "availability-worker" for row in rows)
    assert all(not hasattr(row, "credential_binding_ref") for row in rows)
    fresh = read_tool_availability(db, now=now)
    assert fresh == {
        "brave_web_search": (True, None),
        "tavily_web_search": (False, "missing_credentials"),
        "workspace_list_dir": (False, "disabled"),
        "workspace_read_file": (False, "disabled"),
        "workspace_glob": (False, "disabled"),
        "workspace_grep": (False, "disabled"),
        "workspace_mkdir": (False, "disabled"),
        "workspace_write_file": (False, "disabled"),
        "workspace_edit_file": (False, "disabled"),
        "workspace_delete": (False, "disabled"),
        "workspace_move": (False, "disabled"),
        "workspace_register_artifact": (False, "disabled"),
        "aws_check_connection": (False, "disabled"),
        "aws_s3_bucket_storage": (False, "disabled"),
        "aws_s3_bucket_metadata": (False, "disabled"),
        "aws_read_catalog": (False, "disabled"),
        "aws_read": (False, "disabled"),
        "sandbox_analysis": (False, "disabled"),
        "download_file": (False, "disabled"),
        "python_execute": (False, "disabled"),
        "web_fetch": (False, "disabled"),
    }
    expired = read_tool_availability(db, now=now + timedelta(seconds=31))
    assert expired == {
        "brave_web_search": (False, "runtime_unavailable"),
        "tavily_web_search": (False, "runtime_unavailable"),
        "workspace_list_dir": (False, "runtime_unavailable"),
        "workspace_read_file": (False, "runtime_unavailable"),
        "workspace_glob": (False, "runtime_unavailable"),
        "workspace_grep": (False, "runtime_unavailable"),
        "workspace_mkdir": (False, "runtime_unavailable"),
        "workspace_write_file": (False, "runtime_unavailable"),
        "workspace_edit_file": (False, "runtime_unavailable"),
        "workspace_delete": (False, "runtime_unavailable"),
        "workspace_move": (False, "runtime_unavailable"),
        "workspace_register_artifact": (False, "runtime_unavailable"),
        "aws_check_connection": (False, "runtime_unavailable"),
        "aws_s3_bucket_storage": (False, "runtime_unavailable"),
        "aws_s3_bucket_metadata": (False, "runtime_unavailable"),
        "aws_read_catalog": (False, "runtime_unavailable"),
        "aws_read": (False, "runtime_unavailable"),
        "sandbox_analysis": (False, "runtime_unavailable"),
        "download_file": (False, "runtime_unavailable"),
        "python_execute": (False, "runtime_unavailable"),
        "web_fetch": (False, "runtime_unavailable"),
    }
    db.close()
