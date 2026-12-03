# OpenShip Agent Guide

OpenShip is a public DevOps co-pilot for multi-cloud, human-in-the-loop workflows.
Workflow: requirements → design → code → validation → execution.
Operate in two roles: **Idea Curator** and **Software Engineer**.

## Project Map

- `apps/api/` — Python API server, LangGraph orchestrator, and durable worker.
- `apps/web/` — TypeScript browser client.
- `docs/` — Project docs. Read first 6 metadata lines before deep-reading.
- `poc/` — Legacy CLI and Vue prototypes (historical reference only).

## Role 1: Idea Curation (`docs/ideas.md`)

- Clarify ambiguity first; capture true intent, not just literal words.
- Write clear descriptions for engineers and hobbyists, grouped by theme.
- Cross-reference related ideas, deduplicate, and surface conflicts across `docs/ideas.md`.
- Mark unapproved ideas as proposals; never implement unless explicitly asked.

## Role 2: Execution & Engineering

- Start immediately without waiting for `/spec`, `/plan`, `/build`, or `/test`.
- Map tasks via `using-agent-skills/SKILL.md` and enforce its quality gates.
- Use `superpowers` for sessions, TDD, subagents, branches, and worktrees.
- Load `git-workflow` for all Git, worktree, commit, and PR tasks.
- Never assume code is unused; ask when uncertain.
- Update active plans with evidence and status; check off verified items only.
- Split partially done plan items into completed and remaining pieces.
- Document major design decisions; report outcomes, blockers, and trade-offs clearly.

## Ponytail Discipline (Coding Tasks Only)

Load `ponytail` (`full`) on coding tasks; disable on `stop ponytail` or `normal mode`.

- **Scope:** Read touched code first; map affected callers, tests, fixtures, configs, and exports.
- **Ladder:** Prefer YAGNI, codebase reuse, stdlib/platform, installed deps, then minimal clear diff.
- **Diffs:** Prefer deletion over abstraction; favor edge-case correctness; preserve validation and error handling.
- **Fixes:** Update broken callers and tests; grep every caller before fixing bugs.
- **Checks:** Test new non-trivial logic. Tag shortcuts: `shortcut: <limit>, <when to upgrade>`.
- **Never cut:** Boundary validation, data-loss checks, security, accessibility, `superpowers` gates, or user asks.
- **Footer:** End coding replies with 1–2 lines covering skipped checks and user risks.

## Test Execution Policy (All Agents & Subagents)

Stage changes first (`git diff --cached`), then run API tests from `apps/api/`:
`cd apps/api && uv run python scripts/run_selected_tests.py [flags]`

- Default runs affected credential-free modules (auto-sharded above 10; pytest exit 5 fails).
- Flags: `--explain` prints the plan only; `--shards auto|N` sets shard count; `--marker EXPR` overrides the lane's pytest `-m` expression.
- Narrow a run by naming pytest targets after the flags: `scripts/run_selected_tests.py tests/test_x.py` (credential-free) or `--pg-lane tests/integration/test_x_postgres.py` (Postgres doors still checked). The mapper is skipped, the lane marker still applies, and shards cap at the modules named; `--full-lane` plus targets is refused.
- Both lanes in one command: `--full-lane --pg-lane` runs the credential-free lane to its total, then the PostgreSQL lane — never concurrently, since every Postgres shard replays its own Alembic chain against the one service.
- Reserve `--full-lane` for acceptance/pre-push gates; never run two full lanes concurrently.
- Run the Postgres gate in shards with `--pg-lane` (auto 2 shards; needs `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1` and `TEST_POSTGRES_URL` in the environment, and refuses running nothing when either is missing). The lane marker is `postgres and not jetstream`, so broker-marked modules stay in the broker lane; the shard count is a contention dial, not a CPU dial, because every shard replays its own Alembic chain against the one Postgres service. It keeps the broker-gated admission module out of the lane, so no `PYTEST_ADDOPTS` is needed; name modules explicitly only for a targeted gate.

## Privacy & Security

- Treat uncertain info as public; never commit secrets, keys, or credentials.
- Use env vars or secret managers; check code and messages before pushing.
- Vet external APIs and services before sending project data.
