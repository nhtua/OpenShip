"""Installation settings reach pinned model and tool execution budgets."""

import json
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.openship.capabilities.contracts import ExecutionConfig, LoopLimits
from src.openship.config import Settings
from src.openship.connectors.selection import ConnectorSelectionError
from src.openship.database.session import SessionLocal
from src.openship.providers.contracts import RunLimits
from src.openship.providers.registry import load_profiles
from tests.conftest import profile_spec


def _settings(**overrides):
    profile = profile_spec("primary")
    # Operators can configure context without editing the profile JSON.
    profile["capabilities"].pop("context_tokens")
    profile["capabilities"]["tool_calls"] = True
    return Settings(
        _env_file=None,
        model_profiles_json=json.dumps([profile]),
        model_default_profile_id="primary",
        **overrides,
    )


def _build_tool_execution(model_config, monkeypatch, *, task_context=None):
    from src.openship.runs import service

    def no_configured_connector(*_args, **_kwargs):
        raise ConnectorSelectionError("connector_required")

    monkeypatch.setattr(service, "resolve_connector", no_configured_connector)
    monkeypatch.setattr(service, "_connector_rows_for_project", lambda *_args: 0)
    db = SessionLocal()
    try:
        execution, _policy_revision = service._tool_chat_execution(
            db, uuid.uuid4(), model_config, (), {}, task_context=task_context
        )
        return execution
    finally:
        db.close()


def test_default_runtime_budgets_are_thirty_minutes_and_128k():
    installed = _settings()
    pinned = load_profiles(installed).pin_selection(None)
    assert installed.workflow_run_timeout_seconds == 1800
    assert installed.model_context_tokens == 128000
    assert pinned.limits.run_timeout_seconds == 1800
    assert pinned.limits.max_context_bytes == 2 * 1024 * 1024
    assert pinned.primary.capabilities.context_tokens == 128000
    assert LoopLimits().deadline_seconds == 1800
    assert RunLimits().run_timeout_seconds == 1800


def test_environment_settings_override_defaults_and_change_registry_cache(monkeypatch):
    initial = load_profiles(_settings()).pin_selection(None)
    monkeypatch.setenv("WORKFLOW_RUN_TIMEOUT_SECONDS", "900")
    monkeypatch.setenv("MODEL_CONTEXT_TOKENS", "64000")
    monkeypatch.setenv("MODEL_MAX_CONTEXT_BYTES", "1048576")
    changed = load_profiles(_settings()).pin_selection(None)
    assert changed.limits.run_timeout_seconds == 900
    assert changed.limits.max_context_bytes == 1048576
    assert changed.primary.capabilities.context_tokens == 64000
    # Existing runs retain their original configuration.
    assert initial.limits.run_timeout_seconds == 1800
    assert initial.primary.capabilities.context_tokens == 128000


def test_empty_optional_connector_environment_values_remain_unconfigured(monkeypatch):
    monkeypatch.setenv("CONNECTOR_INSTALLATION_ID", "")
    monkeypatch.setenv("CONNECTOR_OPERATOR_USERNAME", "")

    installed = Settings(_env_file=None)

    assert installed.connector_installation_id is None
    assert installed.connector_operator_username is None


def test_explicit_profile_limits_remain_stricter_than_installation():
    installed = _settings()
    profile = json.loads(installed.model_profiles_json)[0]
    profile["capabilities"]["context_tokens"] = 32000
    profile["limits"] = {"run_timeout_seconds": 300, "max_context_bytes": 32768}
    installed.model_profiles_json = json.dumps([profile])
    pinned = load_profiles(installed).pin_selection(None)
    assert pinned.primary.capabilities.context_tokens == 32000
    assert pinned.limits.run_timeout_seconds == 300
    assert pinned.limits.max_context_bytes == 32768


def test_partial_profile_limits_do_not_reintroduce_old_default_ceilings():
    installed = _settings(
        workflow_run_timeout_seconds=3600, model_max_context_bytes=4 * 1024 * 1024,
    )
    profile = json.loads(installed.model_profiles_json)[0]
    profile["limits"] = {"max_attempts": 1}
    installed.model_profiles_json = json.dumps([profile])
    pinned = load_profiles(installed).pin_selection(None)
    assert pinned.limits.max_attempts == 1
    assert pinned.limits.run_timeout_seconds == 3600
    assert pinned.limits.max_context_bytes == 4 * 1024 * 1024


def test_installation_context_cap_does_not_inflate_provider_capability():
    installed = _settings(model_context_tokens=16000)
    profile = json.loads(installed.model_profiles_json)[0]
    profile["capabilities"]["context_tokens"] = 32000
    installed.model_profiles_json = json.dumps([profile])
    pinned = load_profiles(installed).pin_selection(None)
    assert pinned.primary.capabilities.context_tokens == 16000


def test_tool_chat_pins_configured_deadline_and_preserves_saved_run(monkeypatch):
    from src.openship.runs import service

    installed = _settings(workflow_run_timeout_seconds=900)
    installed.tool_enabled_ids = "brave_web_search"
    monkeypatch.setattr(service, "settings", installed)
    pinned = load_profiles(installed).pin_selection(None)
    execution = _build_tool_execution(pinned, monkeypatch)
    saved = execution.model_dump_json()
    assert execution.loop_limits.deadline_seconds == 900
    installed.workflow_run_timeout_seconds = 1800
    assert ExecutionConfig.model_validate_json(saved).loop_limits.deadline_seconds == 900
    repinned = load_profiles(installed).pin_selection(None)
    assert _build_tool_execution(repinned, monkeypatch).loop_limits.deadline_seconds == 1800


def test_tool_chat_honors_a_shorter_profile_deadline(monkeypatch):
    from src.openship.runs import service

    installed = _settings()
    profile = json.loads(installed.model_profiles_json)[0]
    profile["limits"] = {"run_timeout_seconds": 300}
    installed.model_profiles_json = json.dumps([profile])
    installed.tool_enabled_ids = "brave_web_search"
    monkeypatch.setattr(service, "settings", installed)
    pinned = load_profiles(installed).pin_selection(None)
    assert _build_tool_execution(pinned, monkeypatch).loop_limits.deadline_seconds == 300


def test_tool_task_snapshot_uses_effective_task_ceilings(monkeypatch):
    from src.openship.runs import service
    from src.openship.runs.tasks.contracts import TaskContext

    installed = _settings()
    installed.tool_enabled_ids = "brave_web_search"
    monkeypatch.setattr(service, "settings", installed)
    pinned = load_profiles(installed).pin_selection(None)
    context = TaskContext(
        root_run_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        initiator_id=uuid.uuid4(),
        scope="conversation",
        mode="auto",
        graph_version=5,
        original_intent="Search and summarize.",
    )

    execution = _build_tool_execution(pinned, monkeypatch, task_context=context)
    assert execution.loop_limits.max_tool_calls == 16
    assert execution.loop_limits.max_model_turns == 20
    assert execution.loop_limits.max_generation_attempts == 3
    assert execution.loop_limits.max_output_tokens_per_request == 4000
    assert execution.loop_limits.max_total_output_tokens == 48000


def test_tool_task_snapshot_applies_profile_attempt_and_output_caps(monkeypatch):
    from src.openship.runs import service
    from src.openship.runs.tasks.contracts import TaskContext

    installed = _settings()
    profile = json.loads(installed.model_profiles_json)[0]
    profile["limits"] = {"max_attempts": 1, "max_output_tokens": 900}
    installed.model_profiles_json = json.dumps([profile])
    installed.tool_enabled_ids = "brave_web_search"
    monkeypatch.setattr(service, "settings", installed)
    pinned = load_profiles(installed).pin_selection(None)
    execution = _build_tool_execution(
        pinned,
        monkeypatch,
        task_context=TaskContext(
            root_run_id=uuid.uuid4(), project_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(), initiator_id=uuid.uuid4(),
            scope="conversation", mode="auto", graph_version=5,
            original_intent="Search with bounded output.",
        ),
    )
    assert execution.loop_limits.max_generation_attempts == 1
    assert execution.loop_limits.max_output_tokens_per_request == 900


@pytest.mark.asyncio
async def test_large_context_reaches_provider_and_byte_guard_still_applies(monkeypatch):
    from src.openship.providers.errors import ProviderError
    from src.openship.providers.runner import run_model_turn
    from tests.providers.conftest import (
        FakeRecorder,
        control,
        conversation,
        sdk_chunk,
        serve_requests,
    )

    # This exceeds the old 64-KiB guard by several times. This tests bytes,
    # without claiming a local tokenizer or a measured provider context limit.
    request = conversation(("user", "infrastructure notes " * 24000))
    pinned = load_profiles(_settings()).pin_selection(None)
    transport = serve_requests(monkeypatch, [{
        "chunks": [sdk_chunk(content="Reviewed.", finish_reason="stop")],
    }])
    result = await run_model_turn(request, pinned, control(), FakeRecorder())
    assert result.text == "Reviewed."
    assert transport.requests == 1

    too_large = conversation(("user", "x" * (2 * 1024 * 1024)))
    with pytest.raises(ProviderError) as refused:
        await run_model_turn(too_large, pinned, control(), FakeRecorder())
    assert refused.value.code == "context_limit_exceeded"
    assert transport.requests == 1


@pytest.mark.parametrize(
    "invalid",
    [
        {"workflow_run_timeout_seconds": 0},
        {"workflow_run_timeout_seconds": 3601},
        {"model_context_tokens": 0},
        {"model_max_context_bytes": 0},
        {"workspace_max_bytes": 0},
        {"workspace_max_files": 0},
        {"workspace_max_file_bytes": 0},
        {"workspace_grep_max_files": 0},
        {"workspace_grep_max_bytes": 0},
        {"workspace_grep_timeout_seconds": 0.0},
        {"workspace_grep_timeout_seconds": 30.1},
    ],
)
def test_invalid_installation_budgets_fail_at_startup(invalid):
    with pytest.raises(ValidationError):
        _settings(**invalid)


def test_workspace_settings_defaults():
    installed = Settings(_env_file=None)
    assert installed.workspace_root == Path("var/workspaces")
    assert installed.workspace_host_root == ""
    assert installed.workspace_max_bytes == 256 * 1024 * 1024
    assert installed.workspace_max_files == 10_000
    assert installed.workspace_max_file_bytes == 16 * 1024 * 1024
    assert installed.workspace_grep_max_files == 2_000
    assert installed.workspace_grep_max_bytes == 16 * 1024 * 1024
    assert installed.workspace_grep_timeout_seconds == 2.0


def test_workspace_settings_accept_environment_overrides(monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", "/var/lib/openship/workspaces")
    monkeypatch.setenv("WORKSPACE_HOST_ROOT", "/srv/openship/workspaces")
    monkeypatch.setenv("WORKSPACE_MAX_BYTES", "1048576")
    monkeypatch.setenv("WORKSPACE_MAX_FILES", "250")
    monkeypatch.setenv("WORKSPACE_MAX_FILE_BYTES", "65536")
    monkeypatch.setenv("WORKSPACE_GREP_MAX_FILES", "100")
    monkeypatch.setenv("WORKSPACE_GREP_MAX_BYTES", "32768")
    monkeypatch.setenv("WORKSPACE_GREP_TIMEOUT_SECONDS", "5.5")

    installed = Settings(_env_file=None)
    assert installed.workspace_root == Path("/var/lib/openship/workspaces")
    assert installed.workspace_host_root == "/srv/openship/workspaces"
    assert installed.workspace_max_bytes == 1048576
    assert installed.workspace_max_files == 250
    assert installed.workspace_max_file_bytes == 65536
    assert installed.workspace_grep_max_files == 100
    assert installed.workspace_grep_max_bytes == 32768
    assert installed.workspace_grep_timeout_seconds == 5.5
