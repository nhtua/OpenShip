---
type: guide
summary: Development setup details, sandbox images, native/custom services, tests, and contributor checks.
date: 2026-12-04
status: current
---

# Development and custom local setup

Start with the [README quick start](../README.md#quick-start) for the recommended
Compose development stack. This guide covers image preparation, alternatives,
and running application processes directly. Commands are from the repository
root unless noted otherwise.

## Host setup

The Ansible [host bootstrap](../scripts/bootstrap/README.md) currently provides
Arch-family targets only. Prefer `arch-docker --verify` for the primary rootful
Docker/gVisor setup; `arch-docker-podman` configures both rootful engines.
Use `--configure-only --verify` when the required packages are already installed.
Read the bootstrap guide for AUR authorization and check-mode prerequisites.

The bootstrap configures container engines/runtimes, not application packages,
model credentials, Connector keys, or workload images. Rootful Docker commands
need authorized access to the system daemon; the bootstrap does not grant Docker
group membership. Confirm your ordinary account can use the intended daemon
before running stack commands. Docker socket access is privileged host access.

On other Linux distributions, install Python 3, Docker/Compose 2.24+ and configure
gVisor `runsc` for the sandbox provider manually, following the
[sandbox runbook](operations/opensandbox.md#rootful-dockergvisor--first-target).
The bootstrap guide also describes rootless Docker/Podman alternatives and their
qualification limits. For Podman, set `CONTAINER_ENGINE=podman` in the root `.env`
and install a compatible Compose provider. Do not assume a rootless engine has
the same runtime enforcement as the primary profile.

The primary Docker setup uses the system daemon for both stack and workload
images. If your CLI selects a different context, explicitly select it:

```bash
export DOCKER_HOST=unix:///var/run/docker.sock
export OPENSHIP_SANDBOX_ENGINE_SOCKET=/var/run/docker.sock
```

## Worker diagnostic redactor

The API and worker use `apps/api/Dockerfile`. Its shared runtime stage installs
Rayloc `2026.11.7` from a Linux musl release asset selected for the target
architecture (`amd64` or `arm64`) and verifies a pinned SHA-256 digest before
installing `/usr/local/bin/rayloc`. The executable is root-owned and
world-executable so the non-root application user can run it. Production and
development targets inherit the same binary. Keep the version, architecture
mapping, and digests explicit; do not replace this with an unpinned
`curl | sh` installation.

Sandbox stdout/stderr are passed separately through `rayloc redact` before
diagnostics can be retained or exposed. Detection is best effort, not a
guarantee that every credential is found. If redaction cannot complete safely,
diagnostic text is discarded and reported unavailable while known process
completion remains intact. Native workers need Rayloc on `PATH`; if it is
missing, diagnostics fail closed.

## Sandbox images for dev

`init-sandbox` generates provider configuration and gateway authentication files;
it does **not** select the Compose images, build a workload, or turn on application
execution. The `--sandbox` flag starts provider infrastructure. Prepare these
additional values in the root `.env` before using the README startup commands:

1. Read the non-secret pinned image references:

   ```bash
   python3 - <<'PY'
   import json
   from pathlib import Path

   images = json.loads(Path("deploy/sandbox/images.json").read_text())
   print("OPENSHIP_SANDBOX_SERVER_IMAGE=" + images["server_image"])
   print("OPENSHIP_SANDBOX_GATEWAY_IMAGE=" + images["gateway_image"])
   PY
   ```

   Add those two assignments to `.env`. Keep pins together with the versioned
   provider configuration; do not substitute arbitrary `latest` images.

2. Build a managed workload profile with the wrapper, on the **same engine the
   provider uses**. The wrapper resolves the socket explicitly; Docker defaults
   to `/var/run/docker.sock`, Podman to the rootless manager socket:

   ```bash
   scripts/openship-stack -e dev sandbox-images list
   scripts/openship-stack -e dev sandbox-images build logs-data   # or: build --all
   scripts/openship-stack -e dev sandbox-images smoke logs-data
   ```

   `build --all` builds `standard`, `logs-data`, `iac-validation` and
   `devops-shell`. Each successful build prints three settings; copy all three
   verbatim into `.env`:

   ```dotenv
   SANDBOX_IMAGE=openship-sandbox-logs-data:<printed recipe identity>
   SANDBOX_PROFILE_ID=logs-data
   SANDBOX_DEPENDENCY_IDENTITY=sha256:<printed recipe identity>
   ```

   An explicit `smoke` is advisory preparation evidence; managed startup
   requires recorded smoke for the current image.

3. Set the application runtime values in `.env`:

   ```dotenv
   SANDBOX_ENABLED=true
   ```

   Use a stable, installation-specific `SANDBOX_DEPLOYMENT_ID`. Keep the supplied
   Compose endpoint and secret-file path for this stack. A normal
   `--sandbox start` preflights the selected managed image and **never builds**;
   `--sandbox start --build-sandbox` (dev only) builds only the selected profile
   when its local image is missing or stale. Application services must be
   recreated to receive changed environment values; a code reload or Compose
   `restart` does not reread `.env`.

   Legacy alternative: build the standard-library image with
   `deploy/sandbox/Dockerfile.python` and select
   `SANDBOX_IMAGE=openship-python:local`, `SANDBOX_PROFILE_ID=python311`,
   `SANDBOX_DEPENDENCY_IDENTITY=stdlib`; charts additionally need the separate
   [plotting image and matching runtime identity](operations/opensandbox.md#plotting-layer-optional-general-python-execution).
   The managed `logs-data` profile already includes Matplotlib.

Return to [initialization and startup](../README.md#3-initialize-once-then-start).
Run `init-sandbox` before `init-artifacts` so it creates the private `secrets/`
directory before Docker mounts it.
Do not put the sandbox API key in `.env`: `init-sandbox` creates protected files
under `secrets/`, which the wrapper supplies automatically. These files must be
readable by the application container identity; see the
[UID and mount requirements](operations/opensandbox.md#scripted-dev-preparation-init-sandbox)
if your host user is not UID 1000 or you use rootless Podman.

For a chat-only development stack, you can skip sandbox image preparation and
`init-sandbox`. First create a private, user-owned mount directory with
`mkdir -m 700 -p secrets` before `init-artifacts` or `start`, so Docker does not
create it as root. Leave `SANDBOX_ENABLED=false` and use
`./scripts/openship-stack -e dev start` without `--sandbox` consistently for
start/status/stop. Messaging and artifact initialization still apply.

## Optional Connector setup

Plain model chat does not require Connectors. Global tool management requires
`CONNECTOR_OPERATOR_USERNAME` to match the exact registered account; Connector
provisioning additionally requires a stable `CONNECTOR_INSTALLATION_ID` UUID and
both host keyrings. Set these values in the root `.env` for Compose, or in
`apps/api/.env` for native processes.

The [keyring initialization command](operations/managed-connectors.md#initialize-keys)
runs on the host, unlike the container-only chat quick start. Install **Python
3.11+** and [uv](https://docs.astral.sh/uv/), then install the API dependencies:

```bash
cd apps/api
uv sync --extra dev
```

Run the keyring command from that same directory. It writes into the private
repository-root `secrets/` directory shared by API and worker containers; do not
store the keys in `.env` or Git. Restart the stack after changing its environment.
Register/sign in with the configured operator username, add provider credentials
on the Connectors page, and enable the relevant tools in Global Settings.

## Configuration beyond the quick start

- **Compose application settings:** copy the root `.env.example` to `.env`.
  PostgreSQL/NATS service addresses, role credential mounts, and the shared
  storage root are wired by Compose. Do not copy native host paths into them.
- **Native application settings:** copy `apps/api/.env.example` to `apps/api/.env`.
  It is read from the API working directory, not from the repository root.
- **Model configuration:** declare profiles and their credential bindings using
  [provider support](provider-support.md). Missing keys leave profiles unavailable;
  listing a profile does not qualify a model or endpoint.
- **Connectors and tools:** choose a stable `CONNECTOR_INSTALLATION_ID` UUID,
  set `CONNECTOR_OPERATOR_USERNAME` to an exact registered username, and
  [initialize both host keyrings](operations/managed-connectors.md#initialize-keys).
  Add your exact browser origin to `CONNECTOR_BROWSER_ORIGINS` if it differs from
  localhost:5173. Configure provider credentials on the Connectors page, then
  enable tools in Global Settings. `BRAVE_SEARCH_API_KEY`/`TAVILY_API_KEY` in the
  environment are legacy bindings, not the new Connector setup path. See
  [tool availability](operations/tool-availability.md) before setting a deployment ceiling.
- **LAN and port changes:** the dev stack defaults to all host interfaces for API
  and web. Use `DEV_BIND_ADDRESS=127.0.0.1` for workstation-only access. If changing
  the web host/port, update Connector browser origins as well.
- **Operations:** use the [messaging runbook](operations/messaging.md) for startup
  confirmations, NATS NUI (dev port 31312, local port 31311), queue migration,
  recovery, and production requirements. Use the [artifact storage
  runbook](operations/artifact-storage.md) for storage identities and restores.

Do not run separate worktrees against the same stack/database/volumes without
an explicit decision to share them. Preserve installation IDs and keys; never
regenerate them merely to bypass an initialization failure.

The dev web container mounts `/app` read-only and keeps `node_modules` in the
`openship-dev_web_node_modules` volume, so pnpm's automatic install check is
disabled there. After changing `apps/web/package.json` or `apps/web/pnpm-lock.yaml`
(including by switching worktrees with different dependencies), recreate that
volume so the image's locked install is used:

```bash
scripts/openship-stack -e dev stop
docker volume rm openship-dev_web_node_modules
scripts/openship-stack -e dev start
```

## Native / custom local development

Use this path when you want to run the API, worker, relay, and web client in
separate terminals rather than in Compose.

### Prerequisites

- Python **3.11+** and [uv](https://docs.astral.sh/uv/).
- Node.js **22.12+** and [pnpm](https://pnpm.io/installation).
- PostgreSQL **15+**, with a database and login you control.
- NATS at the version pinned in [`deploy/versions.env`](../deploy/versions.env),
  either native or started by the dependency Compose manifest.

### Install and configure

```bash
cd apps/api
uv sync --extra dev
cp .env.example .env
```

Edit `apps/api/.env`: set `DATABASE_URL` to your PostgreSQL connection, replace
`JWT_SECRET`, choose a new `ARTIFACT_STORAGE_ID` UUID, and configure model
profiles/keys. Keep `WORKSPACE_ROOT` persistent and shared by the API and worker.
Configure Connectors separately if needed. The native sandbox endpoint/key paths
must refer to a provider reachable from the host; the example's Compose service
DNS and `/run/secrets` paths do not work unchanged for native processes.

Create your database (for example, `createdb -U postgres openship` with an
appropriately authorized local account), then migrate it:

```bash
# From apps/api
uv run alembic upgrade head
```

### Initialize artifacts and messaging

Back at the repository root:

```bash
./scripts/openship-stack -e local init-messaging
./scripts/openship-stack -e local init-artifacts
./scripts/openship-stack -e local up-dependencies --only nats,nats-nui
./scripts/openship-stack -e local bootstrap --apply
```

Keep `NATS_SERVERS=nats://127.0.0.1:4222` in `apps/api/.env` for this default
broker port. To use Compose PostgreSQL too, start dependencies with no `--only`
selector **before** migrating, and set `DATABASE_URL` to the published port and
credentials in [`docker-compose.dependencies.yml`](../docker-compose.dependencies.yml).

Bootstrap creates broker resources; it does not activate an inactive messaging
installation. For an inactive installation, follow the
[drained-cutover procedure](operations/messaging.md#existing-installation-drained-cutover-proposed)
around native process startup: stop writers, preview/apply, start the new
processes with gates closed, then verify and open the gates in order. Do not
bypass blocked previews.

### Run application processes

Use separate terminals, each starting from `apps/api`:

```bash
NATS_AUTH_FILE=../../.openship/messaging/local/api.json \
  uv run uvicorn src.openship.main:app --reload --host 127.0.0.1 --port 8000
```

```bash
NATS_AUTH_FILE=../../.openship/messaging/local/worker.json \
  uv run python -m src.openship.runs.worker
```

```bash
NATS_AUTH_FILE=../../.openship/messaging/local/relay.json \
  uv run python -m src.openship.messaging.relay
```

For worker/relay automatic reload commands, see the
[messaging runbook](operations/messaging.md#developer-machine-startup). Start the browser
client in another terminal:

```bash
cd apps/web
pnpm install
pnpm dev
```

Open [http://localhost:5173](http://localhost:5173); Vite proxies API calls to
port 8000. API docs are at [http://localhost:8000/docs](http://localhost:8000/docs).
The dependency command also starts local NATS NUI at
[http://localhost:31311](http://localhost:31311). Its imported operator profile
can modify broker state; keep it on a trusted workstation.

## Implementing new tools: result contract

Built-in tool families define their result contract in
`apps/api/src/openship/tools/<family>/contracts.py`. New tools must ship the
frozen envelope vocabulary already in force so the gateway and orchestrator
map outcomes uniformly: `status: Literal["succeeded", "failed"]`, and the
`observation`/`failure` payloads are populated if and only if the status
matches — a `succeeded` envelope carries an observation and never a failure,
a `failed` envelope carries a failure and never an observation. The `ToolFailure.code`
vocabulary is unchanged: `invalid_response`, `missing_credentials`, `cancelled`,
`provider_unavailable`, `authentication_error`, `output_limit_exceeded`.
See [tool availability](operations/tool-availability.md) for which tools a
deployment exposes.

**Sanitize, do not raise:** text re-encodes use `errors="replace"`, so a
populated payload never raises `invalid_response` for an encoding edge case.
Never raise `invalid_response` for encoding problems on populated data —
sanitize the text and keep the result `succeeded`.

The envelope shape, verbatim from `tools/search/contracts.py`:

```python
class SearchEnvelope(SearchContract):
    status: Literal["succeeded", "failed"]
    observation: SearchObservation | None = None
    failure: ToolFailure | None = None

    @model_validator(mode="after")
    def _status_matches_payloads(self) -> SearchEnvelope:
        if self.status == "succeeded":
            if self.observation is None:
                raise ValueError("succeeded envelope requires an observation")
            if self.failure is not None:
                raise ValueError("succeeded envelope must not carry a failure")
        else:
            if self.observation is not None:
                raise ValueError("failed envelope must not carry an observation")
            if self.failure is None:
                raise ValueError("failed envelope requires a failure")
        return self
```

Checklist for adding a new tool:

1. Define the envelope in the family's `contracts.py` with the same
   `status`/`observation`/`failure` mutual-population validator.
2. Return `succeeded`/`failed` envelopes; never raise the family's tool error
   (e.g. `SearchToolError`) for payload-shape issues — encode them as a
   `failed` envelope with a `ToolFailure.code`.
3. Wire the gateway status so transport reports derive from
   `envelope.status`, not from exceptions.
4. Add tests covering both branches: `succeeded` carries an observation and
   no failure, `failed` carries a failure and no observation.

## Tests and contributor checks

Install dependencies with `uv sync --extra dev` in `apps/api` and `pnpm install`
in `apps/web`. Ordinary regression checks do not require live model credentials:

```bash
# From apps/api
uv run ruff check .
uv run pytest -q -m 'not postgres and not provider_live and not full_stack and not jetstream'
```

```bash
# From apps/web
pnpm typecheck
pnpm test:run
pnpm build
```

PostgreSQL/full-stack tests need an explicitly disposable `TEST_POSTGRES_URL`;
JetStream tests need the real broker qualification launcher. Live-provider tests
are opt-in and may incur charges. See [Phase 4 acceptance](testing/phase4-acceptance.md),
[provider support](provider-support.md), and [messaging qualification](operations/messaging.md#qualified-transport-versions).

### Changed-file test selection

The commit hooks run the tests that can observe the commit's files, not the whole
suite. `apps/api/scripts/run_selected_tests.py` reads the commit's file set from
the index, maps it through the repository's own imports
(`apps/api/scripts/testselect.py`), prints its decision, the reason for every
selected module, and the exact command, then runs

```bash
uv run pytest -q -m 'not postgres and not provider_live and not full_stack and not jetstream' <the selected modules>
```

`apps/web/scripts/run-changed-tests.mjs` is the same contract in vitest terms:
`pnpm exec vitest run --changed`, chosen by `vitest list --changed` so the
decision itself costs no run. Add `--explain` to either script to see the plan,
its per-file reasons and the command it would issue **without running
anything**; the hooks run them without the flag.

The full credential-free lane — the Python lane, `pnpm typecheck`,
`pnpm test:run` and a tree-wide secret scan — runs in CI and in
`scripts/openship-verify`. Install the push gate alongside the commit hook:

```bash
uvx pre-commit install --hook-type pre-commit --hook-type pre-push
uvx pre-commit run --all-files          # the hooks, over the whole tree
bash scripts/openship-verify            # the full lane, before you push
```

`--all-files` is a linter and typecheck sweep, not a test sweep: the two test
hooks decide from the index, so with nothing staged they select nothing and pass
in seconds. `scripts/openship-verify` is the full-tree test gate.

`git rebase` and `git commit --no-verify` run no commit hook, so
`scripts/openship-verify` before pushing is the gate for those paths. Merge
commits run the same hooks against the merge's own index, and a merge that
touches unmapped code hits the full-lane rule.

The selection rules, verbatim:

| Changed path | Outcome |
| --- | --- |
| `apps/api/src/**` | tests importing it, transitively through `src → src` |
| `apps/api/src/**` with no importer | **full lane** |
| `apps/api/tests/**.py` | that module, plus modules importing a changed test-support module |
| `apps/api/alembic/**` | **full lane** (no test imports a migration) |
| `apps/api/tests/**/conftest.py`, `pyproject.toml`, `uv.lock`, `.pre-commit-config.yaml`, `apps/api/scripts/**`, `scripts/**` | **full lane** |
| `apps/api/tests/fixtures/**`, `apps/api/tests/*.json` data | **full lane** (fixtures are reached by data, not by import) |
| `apps/web/src/**`, `apps/web/tests/**` | `vitest run --changed`; zero related tests for a `src/**` change → full `vitest run` |
| `docs/**`, `*.md`, `deploy/**`, `poc/**`, root config the lanes never read | ignored; a commit whose files are all ignored → `Skip` |

The graph sees `import`. It does not see: code reached through
`importlib`/entry points/CLI strings, `apps/api/src/openship/config.py` read from
the environment by fixtures, seed data, `docker-compose*.yml` and `.env*` effects
on behavior, or the `postgres`/`full_stack`/`live` lanes. The mitigations are
structural: the full-lane triggers cover conftest, packaging, scripts, migrations
and fixtures, and CI and `scripts/openship-verify` run the full lane.

The rule that makes the narrowing safe: **code the graph cannot map runs the
full lane.** An empty selection is never a pass, a mapper or `git diff` failure
exits non-zero and blocks the commit, and only prose — a commit the suite cannot
observe at all — exits 0 without running tests, and it prints why.

### Parallel shards on the full lane

A full-lane plan runs as parallel shards: `min(8, cpu_count)` processes by
default, through the same partition plugin CI loads
(`-p scripts.pytest_shard`, `OPENSHIP_TEST_SHARD` / `OPENSHIP_TEST_SHARDS`).
The launcher prints the plan, then one line per shard and the summed lane:

```
lane shards: 8
uv run pytest -q -m 'not postgres and not provider_live and not full_stack and not jetstream' -p scripts.pytest_shard
shard 1/8 exit 0: 255 passed, 1952 deselected, 26 warnings in 120.32s (0:02:00)
...
lane total: 2036 passed, in 152.6s across 8 shards
```

The per-shard `deselected` count is the planner's partition (the items it gave
to the other shards), so the summed line deliberately does not add it up.

A shard that collected nothing (`exit 5`, which a forced shard count above the
module count produces) is not a failure; any other failing shard fails the lane
and has its full output printed, so tracebacks survive. `--shards N` forces a
count on any plan, `--shards 1` is the single-process behaviour, `--shards 0`
is refused, and `--explain` announces the shard count and the per-shard
command without running anything. Narrowed selections — the normal commit —
stay single-process: a few dozen modules gain nothing from eight process starts.

Sharding changes how the lane runs, never what it contains: every shard command
carries the same `-m` expression from `LANE_MARKER_EXPRESSION`, and the summed
report adds up to the same counts as a single process.

Phase 7A adds two explicitly selected lanes. The fixture lane runs the durable
agentic task journeys and the Playwright qualification against the real
OpenSandbox gateway, a disposable PostgreSQL database, and the real API, worker
and browser; only the model transport and the controlled source body are
synthetic, and a missing prerequisite fails the lane instead of skipping it.

```bash
# From apps/api (the snapshot path is resolved, never invented):
OPENSHIP_FULL_STACK_AGENTIC_TASKS=1 \
SYNTHETIC_PROFILE_SNAPSHOT="$(realpath "$(python3 ../../scripts/sandbox_images.py --root ../.. --engine docker profiles-source)")" \
  uv run pytest -q -m full_stack tests/full_stack/test_agentic_tasks.py
```

The live lane (`tests/live/test_agentic_task_journey.py`, selector
`OPENSHIP_LIVE_AGENTIC_TASKS=1`) is real model, real manager and real source, and
names its own provider tuple, profiles file, endpoint, key file and broker
prerequisites; see
[the agentic task runbook](operations/opensandbox.md#agentic-task-activation-rollback-and-crash-recovery--2026-11-10)
for the commands. It has not been run: no live agentic claim is made anywhere in
the docs.

The Playwright leg inside that fixture lane signs in as one fixed account the
harness registers through the same API. `OPENSHIP_FULL_STACK_BROWSER_USERNAME`
and `OPENSHIP_FULL_STACK_BROWSER_PASSWORD` choose the credentials you type into
the real sign-in form; leave them unset and the harness mints a fresh pair for
the run and passes it to the spec in its environment, so the leg never depends
on a password written in a file.
`OPENSHIP_FULL_STACK_BROWSER_CONVERSATION` and
`OPENSHIP_FULL_STACK_BROWSER_RECOVERY_CONVERSATION` name the two conversations
the harness created for that account. The spec skips when any of the four is
absent, and the lane fails on that skip: an enabled selected lane reports
`1 passed` for the browser journey, never `1 skipped`.

The always-run prototype test hook also needs its own dev dependencies; otherwise
`uv run pytest` can pick up a host pytest outside the prototype environment.
Install those dependencies and the hooks for each checkout/worktree, from the
repository root:

```bash
uv sync --project poc/agent --extra dev
uvx pre-commit install
uvx pre-commit run --all-files
```

The [hook configuration](../.pre-commit-config.yaml) includes prototype tests,
frontend typecheck/tests, API lint/tests when API files change, and a staged
secret scan. Never commit `.env`, provider credentials, or generated key files.

### Secret scan and reviewed ignores

`rayloc scan .` runs over the whole tree in `scripts/openship-verify`, and the
staged form runs in the commit hooks. A line whose only match is a reviewed
false positive carries `# rayloc:ignore` at its end, which is how the dev
compose's local database password and the two documentation placeholders
(`change_me`, `user:pass`) stay readable without parking an ID in
`.rayloc.yaml`. The marker suppresses that one line only, must end the line,
and is checked in the same scan that gates a release: an unmarked credential
still fails the gate.
