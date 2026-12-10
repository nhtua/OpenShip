"""Checks for the opt-in OpenSandbox manager deployment."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
HOST_FILES = ROOT / "scripts/bootstrap/roles/rootless_podman/files"


def prepare_sandbox_files(root):
    """Give the simulated Compose command the files its preflight requires."""
    contents = {
        "deploy/sandbox/config.local.toml": '[storage]\nallowed_host_paths = ["/tmp/openship-workspaces"]\n',
        "secrets/opensandbox-auth.map": '"~^test$" 1;\n',
        "secrets/openship-sandbox-key": "test-only\n",
    }
    for name, body in contents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)


def prepare_profile_source(root):
    """Copy the host helper and tracked disabled bootstrap example."""
    scripts = root / "scripts"
    scripts.mkdir(exist_ok=True)
    shutil.copy(ROOT / "scripts/sandbox_images.py", scripts)
    shutil.copytree(
        ROOT / "scripts/sandbox_image_lib",
        scripts / "sandbox_image_lib",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    example = root / "deploy/sandbox/sandbox-profiles.example.yaml"
    example.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "deploy/sandbox/sandbox-profiles.example.yaml", example)


def test_sandbox_services_in_base_compose_are_private_and_opt_in():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    server = compose["services"]["opensandbox-server"]
    assert server["profiles"] == ["sandbox"]
    assert not server.get("ports")
    assert "OPENSHIP_SANDBOX_SERVER_IMAGE" in server["image"]
    assert "OPENSHIP_SANDBOX_API_KEY" in server["environment"]["OPENSANDBOX_SERVER_API_KEY"]
    assert server["healthcheck"]
    assert server["restart"] == "unless-stopped"
    assert any("docker.sock" in volume for volume in server["volumes"])
    assert "sandbox-manager" in server["networks"]
    assert "sandbox-data" in server["networks"]
    for name, service in compose["services"].items():
        if name != "opensandbox-server":
            assert all("docker.sock" not in volume for volume in service.get("volumes", []))
    assert compose["networks"]["sandbox-data"]["internal"] is True
    assert compose["networks"]["sandbox-data"]["name"] == "openship-sandbox-data"


def test_example_config_explicitly_selects_gvisor_and_private_network():
    config = tomllib.loads((ROOT / "deploy/sandbox/config.example.toml").read_text())
    assert config["runtime"]["type"] == "docker"
    assert config["secure_runtime"] == {"type": "gvisor", "docker_runtime": "runsc"}
    assert config["docker"]["network_mode"] == "openship-sandbox-data"
    assert config["docker"]["no_new_privileges"] is True
    assert config["server"]["max_sandbox_timeout_seconds"] >= 1800
    assert config["runtime"]["execd_run_as_init"] is True
    assert config["docker"]["publish_host"] == "127.0.0.1"


def test_python_image_keeps_input_read_only_and_output_owned_by_workload():
    dockerfile = (ROOT / "deploy/sandbox/Dockerfile.python").read_text()
    assert "ARG PYTHON_BASE_IMAGE" in dockerfile
    assert "--uid 1000" in dockerfile
    assert "/code /inputs" in dockerfile
    assert "/outputs" in dockerfile
    assert "matplotlib" not in dockerfile


def test_plotting_runtime_is_a_pinned_separate_layer():
    dockerfile = (ROOT / "deploy/sandbox/Dockerfile.python-plotting").read_text()
    assert "ARG PLOTTING_BASE_IMAGE" in dockerfile
    for pin in ('"matplotlib==3.9.2"', '"numpy==2.1.0"', '"contourpy==1.3.3"',
                '"cycler==0.12.1"', '"fonttools==4.68.0"', '"kiwisolver==1.5.1"',
                '"pillow==13.0.0"', '"pyparsing==3.3.3"', '"python-dateutil==4.0.0"',
                '"tzdata==2026.6"'):
        assert pin in dockerfile
    assert "MPLBACKEND=Agg" in dockerfile
    config = json.loads((ROOT / "deploy/sandbox/images.json").read_text())
    assert config["plotting_workload_dockerfile"] == "deploy/sandbox/Dockerfile.python-plotting"
    assert config["plotting_dependency_pins"]["matplotlib"] == "3.9.2"
    assert config["plotting_dependency_pins"]["numpy"] == "2.1.0"
    assert config["plotting_profile_id"] == "python311-plot"
    assert config["plotting_dependency_identity"] == "matplotlib-3.9.2-numpy-2.1.0"
    assert config["python_base_image"].startswith("python:3.11-slim@sha256:")


@pytest.mark.parametrize("engine", ["docker", "podman"])
def test_stack_selects_sandbox_profile_only_when_requested(tmp_path, engine):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    stack = scripts / "openship-stack"
    stack.write_text((ROOT / "scripts/openship-stack").read_text())
    stack.chmod(0o755)
    (tmp_path / ".env").write_text("")
    prepare_profile_source(tmp_path)
    docker = tmp_path / engine
    docker.write_text('#!/bin/sh\nif [ "$2" = version ]; then echo 2.30.0; else printf "%s\\n" "$*" >> "$OPENSHIP_TEST_LOG"; fi\n')
    docker.chmod(0o755)
    log = tmp_path / "calls"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "CONTAINER_ENGINE": engine, "OPENSHIP_TEST_LOG": str(log)}

    subprocess.run([str(stack), "-e", "dev", "status"], env=env, check=True)
    assert "docker-compose.sandbox.yml" not in log.read_text()
    assert "docker-compose.sandbox.rootless.yml" not in log.read_text()
    log.unlink()
    missing = subprocess.run(
        [str(stack), "-e", "dev", "--sandbox", "status"], env=env,
        capture_output=True, text=True, check=False,
    )
    assert missing.returncode != 0
    assert "run init-sandbox first" in missing.stderr
    assert not log.exists()
    prepare_sandbox_files(tmp_path)
    subprocess.run([str(stack), "-e", "dev", "--sandbox", "status"], env=env, check=True)
    assert "docker-compose.sandbox.yml" not in log.read_text()
    assert "--profile sandbox" in log.read_text()
    assert ("docker-compose.sandbox.rootless.yml" in log.read_text()) == (engine == "podman")


def test_sandbox_preflight_rejects_empty_allowed_host_paths_and_exports_workspace_root(
    tmp_path,
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    stack = scripts / "openship-stack"
    stack.write_text((ROOT / "scripts/openship-stack").read_text())
    stack.chmod(0o755)
    shutil.copy(ROOT / "scripts/init_sandbox.py", scripts / "init_sandbox.py")
    (tmp_path / ".env").write_text("WORKSPACE_HOST_ROOT=\n")
    prepare_profile_source(tmp_path)
    prepare_sandbox_files(tmp_path)
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\nif [ "$2" = version ]; then echo 2.30.0; '
        'else printf "%s\\n" "$WORKSPACE_HOST_ROOT" >> "$OPENSHIP_TEST_LOG"; fi\n'
    )
    docker.chmod(0o755)
    log = tmp_path / "ws-root.log"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CONTAINER_ENGINE": "docker",
        "OPENSHIP_TEST_LOG": str(log),
    }

    for bad_toml in (
        "[storage]\nallowed_host_paths = []\n",
        '[storage]\nallowed_host_paths = ["REPLACE_WITH_WORKSPACE_HOST_ROOT"]\n',
        "[other]\nallowed_host_paths = [\"/tmp/ws\"]\n",
    ):
        (tmp_path / "deploy/sandbox/config.local.toml").write_text(bad_toml)
        failed = subprocess.run(
            [str(stack), "-e", "dev", "--sandbox", "status"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert failed.returncode != 0
        assert "allowed_host_paths" in failed.stderr

        init_failed = subprocess.run(
            [
                "python3",
                str(scripts / "init_sandbox.py"),
                "--config-template",
                str(ROOT / "deploy/sandbox/config.example.toml"),
                "--config-output",
                str(tmp_path / "deploy/sandbox/config.local.toml"),
                "--images-json",
                str(ROOT / "deploy/sandbox/images.json"),
                "--key-file",
                str(tmp_path / "secrets/openship-sandbox-key"),
                "--auth-map-file",
                str(tmp_path / "secrets/opensandbox-auth.map"),
                "--workspace-host-root",
                str(tmp_path / ".openship/workspaces"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert init_failed.returncode != 0
        assert "allowed_host_paths" in init_failed.stdout

    # A pre-existing config counts as prepared only when its allowlist is exactly
    # this install's workspaces subtree: an over-broad host path must fail preflight.
    host_root = (tmp_path / ".openship/workspaces").resolve()
    (host_root / "workspaces").mkdir(parents=True, exist_ok=True)
    (host_root / "artifacts").mkdir(parents=True, exist_ok=True)
    canonical = str(host_root / "workspaces")
    init_args = [
        "python3",
        str(scripts / "init_sandbox.py"),
        "--config-template",
        str(ROOT / "deploy/sandbox/config.example.toml"),
        "--config-output",
        str(tmp_path / "deploy/sandbox/config.local.toml"),
        "--images-json",
        str(ROOT / "deploy/sandbox/images.json"),
        "--key-file",
        str(tmp_path / "secrets/openship-sandbox-key"),
        "--auth-map-file",
        str(tmp_path / "secrets/opensandbox-auth.map"),
        "--workspace-host-root",
        str(host_root),
    ]
    for over_broad in (
        '[storage]\nallowed_host_paths = ["/"]\n',
        '[storage]\nallowed_host_paths = ["/tmp/other-install/workspaces"]\n',
        f'[storage]\nallowed_host_paths = ["{canonical}", "/tmp/other-install/workspaces"]\n',
    ):
        (tmp_path / "deploy/sandbox/config.local.toml").write_text(over_broad)
        broad = subprocess.run(init_args, capture_output=True, text=True, check=False)
        assert broad.returncode != 0, over_broad
        assert "allowed_host_paths" in broad.stdout, over_broad

    # The canonical allowlist is accepted and left untouched.
    (tmp_path / "deploy/sandbox/config.local.toml").write_text(
        f'[storage]\nallowed_host_paths = ["{canonical}"]\n'
    )
    accepted = subprocess.run(init_args, capture_output=True, text=True, check=False)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "already prepared" in accepted.stdout

    prepare_sandbox_files(tmp_path)
    subprocess.run([str(stack), "-e", "dev", "--sandbox", "status"], env=env, check=True)
    expected = str((tmp_path / ".openship/workspaces").resolve())
    assert log.read_text().splitlines() == [expected]


def test_stack_defaults_to_docker_when_both_engines_exist(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    stack = scripts / "openship-stack"
    stack.write_text((ROOT / "scripts/openship-stack").read_text())
    stack.chmod(0o755)
    (tmp_path / ".env").write_text("")
    prepare_profile_source(tmp_path)
    for name in ("docker", "podman"):
        executable = tmp_path / name
        executable.write_text(
            '#!/bin/sh\nif [ "$2" = version ]; then echo 2.30.0; '
            'else basename "$0" >> "$OPENSHIP_TEST_LOG"; fi\n'
        )
        executable.chmod(0o755)
    log = tmp_path / "calls"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "OPENSHIP_TEST_LOG": str(log)}
    env.pop("CONTAINER_ENGINE", None)
    prepare_sandbox_files(tmp_path)
    subprocess.run([str(stack), "-e", "dev", "--sandbox", "status"], env=env, check=True)
    assert log.read_text().splitlines() == ["docker"]


def test_rootless_manager_uses_user_socket_and_keeps_socket_access_private():
    compose = yaml.safe_load((ROOT / "docker-compose.sandbox.rootless.yml").read_text())
    assert set(compose["services"]) == {"opensandbox-server"}
    server = compose["services"]["opensandbox-server"]
    assert server["runtime"] == "runc"
    assert server["user"] == "0:0"
    assert server["security_opt"] == ["label=disable"]
    assert server["environment"]["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    mount = server["volumes"][0]
    assert mount.endswith(":/var/run/docker.sock")
    assert "XDG_RUNTIME_DIR" in mount
    assert "openship-sandbox/podman.sock" in mount
    assert "OPENSHIP_SANDBOX_ENGINE_SOCKET" in mount


def test_rootless_engine_profile_passes_flags_only_to_runsc():
    config = tomllib.loads((HOST_FILES / "containers.rootless.conf").read_text())
    assert config["engine"]["runtime"] == "runc"
    assert config["engine"]["runtimes"]["runsc"] == ["/usr/bin/runsc"]
    assert config["engine"]["runtimes_flags"] == {"runsc": ["ignore-cgroups"]}


def test_sandbox_socket_selects_runsc_in_its_own_rootless_service():
    service = (HOST_FILES / "openship-sandbox-engine.service").read_text()
    socket = (HOST_FILES / "openship-sandbox-engine.socket").read_text()
    assert "ExecStart=/usr/bin/podman --runtime=runsc system service" in service
    assert "Requires=openship-sandbox-engine.socket" in service
    assert "Delegate=true" in service
    assert "ListenStream=%t/openship-sandbox/podman.sock" in socket
    assert "SocketMode=0600" in socket


def test_gateway_authenticates_proxy_without_worker_bypass():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    server = compose["services"]["opensandbox-server"]
    gateway = compose["services"]["opensandbox-gateway"]
    assert "sandbox-control" not in server["networks"]
    assert set(gateway["networks"]) == {"sandbox-control", "sandbox-manager"}
    assert "sandbox-manager" in server["networks"]
    assert "sandbox-manager" not in compose["services"]["worker"].get("networks", [])
    assert not gateway.get("ports")
    assert gateway["profiles"] == ["sandbox"]
    assert "OPENSHIP_SANDBOX_GATEWAY_IMAGE" in gateway["image"]
    assert any("OPENSHIP_SANDBOX_AUTH_MAP" in value and value.endswith(":ro") for value in gateway["volumes"])
    config = (ROOT / "deploy/sandbox/nginx.conf").read_text()
    assert "map $http_open_sandbox_api_key $sandbox_authorized" in config
    assert "default 0;" in config
    assert "include /etc/opensandbox/auth.map;" in config
    assert "if ($sandbox_authorized = 0) { return 403; }" in config
    assert "proxy_pass http://opensandbox-server:8080;" in config
    assert "proxy_set_header Upgrade $http_upgrade;" in config


def test_provider_test_override_exposes_only_loopback_gateway():
    overlay = yaml.safe_load((ROOT / "docker-compose.sandbox.yml").read_text())
    assert set(overlay["services"]) == {"opensandbox-gateway"}
    assert overlay["services"]["opensandbox-gateway"]["ports"] == [
        "127.0.0.1:${OPENSHIP_SANDBOX_TEST_PORT:-18080}:8080"
    ]
    assert "sandbox-test-ingress" in overlay["services"]["opensandbox-gateway"]["networks"]
    assert not overlay["networks"]["sandbox-test-ingress"].get("internal", False)


def test_default_compose_renders_without_sandbox_runtime_settings():
    env = {**os.environ, "JWT_SECRET": "test", "ARTIFACT_STORAGE_ID": "test"}
    for name in list(env):
        if name.startswith("OPENSHIP_SANDBOX_"):
            del env[name]
    example = ROOT / "deploy/sandbox/sandbox-profiles.example.yaml"
    env["SANDBOX_PROFILES_FILE"] = str(example)
    result = subprocess.run(
        ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), "config", "--quiet"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr

    direct = {**env, "SANDBOX_PROFILES_FILE": ""}
    missing = subprocess.run(
        ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), "config", "--quiet"],
        cwd=ROOT, env=direct, capture_output=True, text=True, check=False,
    )
    assert missing.returncode != 0
    assert "SANDBOX_PROFILES_FILE" in missing.stderr


def test_manager_rejects_missing_key_before_starting():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    entrypoint = compose["services"]["opensandbox-server"]["entrypoint"]
    env = {**os.environ, "OPENSANDBOX_SERVER_API_KEY": ""}
    result = subprocess.run(entrypoint, env=env, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "key" in result.stderr.lower()


def test_legacy_inventory_values_remain_unchanged():
    config = json.loads((ROOT / "deploy/sandbox/images.json").read_text())
    assert config["python_base_image"] == "python:3.11-slim@sha256:6d10e720318bd84cc3d88af92bb5a47189222e17620a2fd214da6445e4afb679"
    assert config["workload_dockerfile"] == "deploy/sandbox/Dockerfile.python"
    assert config["plotting_workload_dockerfile"] == "deploy/sandbox/Dockerfile.python-plotting"
    assert config["plotting_profile_id"] == "python311-plot"
    assert config["plotting_dependency_identity"] == "matplotlib-3.9.2-numpy-2.1.0"
    assert config["plotting_dependency_pins"]["numpy"] == "2.1.0"
    assert "managed_base" in config
    assert "standard" in config["managed_profiles"]


def test_standard_smoke_requires_python_312_node_and_sympy(tmp_path):
    pins = json.loads((ROOT / "deploy/sandbox/pins.json").read_text())
    assert pins["python_version"] == "3.12"
    smoke = ROOT / "deploy/sandbox/profiles/standard/smoke.py"
    lock_text = (ROOT / "deploy/sandbox/profiles/standard/requirements.lock").read_text()
    assert re.search(r"--hash=sha256:[0-9a-f]{64}", lock_text)

    def workload_env(name, lock_body):
        env = tmp_path / name
        lock = tmp_path / f"{name}.lock"
        lock.write_text(lock_body)
        subprocess.run(["uv", "venv", str(env), "--python", "3.12"], check=True, capture_output=True)
        subprocess.run(["uv", "pip", "sync", "--python", str(env), str(lock)], check=True, capture_output=True)
        return env

    full = workload_env("full", lock_text)
    version = subprocess.run(
        [str(full / "bin/python"), "-c", "import sys; print(sys.version.split()[0])"],
        capture_output=True, text=True, check=True,
    )
    assert version.stdout.strip().startswith("3.12")
    passed = subprocess.run(
        [str(full / "bin/python"), str(smoke)], capture_output=True, text=True, check=False
    )
    assert passed.returncode == 0, passed.stderr
    assert "42" in passed.stdout

    partial = re.sub(r"^sympy[^\n]*\n(?:[ \t]+[^\n]*\n)*", "", lock_text, flags=re.MULTILINE)
    without_sympy = workload_env("partial", partial + "\n")
    missing = subprocess.run(
        [str(without_sympy / "bin/python"), str(smoke)], capture_output=True, text=True, check=False
    )
    assert missing.returncode != 0
    assert "sympy" in missing.stderr

    node_dirs = [d for d in os.environ["PATH"].split(os.pathsep) if os.path.exists(os.path.join(d, "node"))]
    assert node_dirs
    stripped = os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep) if d not in node_dirs)
    without_node = subprocess.run(
        [str(full / "bin/python"), str(smoke)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PATH": stripped},
    )
    assert without_node.returncode != 0
    assert "node" in without_node.stderr
