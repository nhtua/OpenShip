"""Run the tests a commit can affect, chosen from the files it stages.

The commit gate asks the mapper what the staged files can reach, then runs
exactly that. When the mapper cannot see a dependency it runs the whole
credential-free lane, and when a change is invisible to the test lanes it
says so and runs nothing. Every run prints its decision, its reasons and the
command it issued. An empty credential-free run never passes: the mapper
replaces a selection whose tests all demand credential lanes with guards or
the whole lane, and a lane - one process or shards - that ran no test at all
fails with its emptiness reported, instead of the old exit-5 exception that
verified nothing or summed empty shards into a green lane.
The PostgreSQL gate lane (--pg-lane) runs the postgres-marked modules in the
same shards under the same report rules; it reads its credential doors from the
process environment and refuses, running nothing, when either is absent.
A run can name its modules and its marker expression (positional pytest targets
plus --marker) to iterate on one module instead of a whole lane, and --full-lane
with --pg-lane runs both lanes in one command, one after the other, sharded.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import testselect

APPS_API = Path(__file__).resolve().parents[1]
REPO_ROOT = APPS_API.parents[1]

# The credential-free lane, exactly as CI runs it: no PostgreSQL, no provider,
# no synthetic full stack, no real broker.
LANE_MARKER_EXPRESSION = "not postgres and not provider_live and not full_stack and not jetstream"
PYTEST_PREFIX = ["uv", "run", "pytest", "-q", "-m", LANE_MARKER_EXPRESSION]

# The shard plugin the CI workflow already loads. Sharding reuses that
# partition: deterministic, one module per shard, greedy-balanced by test count.
SHARD_PLUGIN = "scripts.pytest_shard"
# Measured on this tree (2026-11-10): 851.34 s single process, 249.1 s with 4
# shards, 152.6 s with 8. Eight is the point where the lane stops being the
# bottleneck for a developer waiting on a gate; more processes mostly add memory.
MAX_AUTO_SHARDS = 8
SELECTED_AUTO_SHARDS = 4
SELECTED_SHARD_THRESHOLD = 10
NO_TESTS_EXIT_CODE = 5
SHARD_ENV = "OPENSHIP_TEST_SHARD"

#: The PostgreSQL gate lane: the modules the credential-free lane deselects
#: behind the ``postgres`` marker. One process replays every module's Alembic
#: chain one after another, which is why the lane needs the same shard
#: partition as the credential-free lane - the plugin keeps each module whole,
#: and every module owns exactly one test schema, so a shard never shares a
#: schema with its neighbour.
PG_LANE_MARKER = "postgres and not jetstream"
PG_PYTEST_PREFIX = ["uv", "run", "pytest", "-q", "-m", PG_LANE_MARKER]
PG_LANE_TARGET = "tests"
#: The admission module keeps its own broker door; the documented Postgres
#: policy keeps it out of the lane so it never collects nothing useful.
PG_LANE_IGNORES = ("tests/integration/test_tool_admission_postgres.py",)
#: The lane's credential doors: the fixture selector and the throwaway
#: endpoint. Absent either, the lane says so and starts no process.
PG_LANE_SELECTOR_ENV = "OPENSHIP_TEST_PLANNING_V2_POSTGRES"
PG_LANE_URL_ENV = "TEST_POSTGRES_URL"
#: Every module builds its OWN Alembic schema, but they all share the ONE
#: Postgres service, so the shard count is a contention dial, not a CPU dial:
#: at 4 shards the Alembic subprocesses and psycopg statements start timing
#: out inside their own fixtures (measured: 31 setup errors were
#: ``statement timeout`` / ``timed out after 180 seconds``, not assertions).
#: Two shards keep each fixture inside its own timeout budget.
PG_LANE_AUTO_SHARDS = 2
_COUNTS = re.compile(r"(\d+) (passed|failed|errors?|skipped|deselected|xfailed|xpassed)")
_SUMMARY_WORDS = ("passed", "failed", "skipped", "deselected", "error", "no tests ran")

#: The pytest options every lane shares: quiet, and one marker expression. A
#: lane names its own expression, so the block is built from the marker rather
#: than fixed - and it stays ahead of the module arguments, which is where the
#: shard plugin is inserted.
def _pytest_options(marker: str) -> list[str]:
    return ["uv", "run", "pytest", "-q", "-m", marker]


# git variables the surrounding process may have exported. They win over
# ``cwd``, so a launcher that was handed a repository has to name its git
# directory explicitly: the commit hooks export GIT_DIR, and a linked
# worktree's git directory is not the one the parent process carries.
INHERITED_GIT_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)


def _git_environment(repo_root: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in INHERITED_GIT_VARS}
    discovered = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.strip()
    env["GIT_DIR"] = discovered
    env["GIT_WORK_TREE"] = str(repo_root)
    env["GIT_INDEX_FILE"] = os.path.join(discovered, "index")
    return env


def changed_files_from_index(repo_root: Path) -> list[str]:
    """The paths the commit stages, repo-root-relative.

    ``-z`` keeps paths raw: no quoting, no escaping, and deletions and renames
    come back as the single paths ``--name-only`` reports.
    """
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z", "-r", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=_git_environment(repo_root),
    )
    return sorted(name for name in result.stdout.split("\0") if name)


def build_command(plan: testselect.Plan, *, apps_api_prefix: str = "apps/api/") -> list[str]:
    """The lane command, narrowed to the selected modules when there are any."""
    command = list(PYTEST_PREFIX)
    if isinstance(plan, testselect.Selected):
        command.extend(path[len(apps_api_prefix) :] for path in plan.files)
    return command


def _run_and_exit_code(command: list[str]) -> int:
    return subprocess.call(command, cwd=APPS_API)


def _run_and_capture(command: list[str], env: dict[str, str]) -> tuple[int, str]:
    """One shard, with its output kept: a report needs each shard's summary line."""
    result = subprocess.run(command, cwd=APPS_API, env=env, capture_output=True, text=True, check=False)
    return result.returncode, result.stdout + result.stderr


def _shard_count(plan: testselect.Plan, requested: str, cpus: int) -> int:
    """How many processes run this plan.

    Auto shards the full lane up to eight ways, and selections of more than ten
    modules up to four ways. A number forces shards on any plan, capped at the
    modules it selected - a shard beyond that collects nothing.
    """
    if requested == "auto":
        if isinstance(plan, testselect.FullLane):
            requested = str(min(MAX_AUTO_SHARDS, max(1, cpus)))
        elif isinstance(plan, testselect.Selected) and len(plan.files) > SELECTED_SHARD_THRESHOLD:
            requested = str(min(SELECTED_AUTO_SHARDS, max(1, cpus)))
        else:
            return 1
    count = int(requested)
    if isinstance(plan, testselect.Selected):
        count = min(count, max(1, len(plan.files)))
    return count


def shard_commands(
    command: list[str],
    shards: int,
    *,
    options_prefix: int = len(PYTEST_PREFIX),
) -> list[tuple[list[str], dict[str, str]]]:
    """The same lane command, once per shard, each told which partition it owns."""
    commands = []
    for index in range(shards):
        env = dict(os.environ)
        env["OPENSHIP_TEST_SHARD"] = str(index)
        env["OPENSHIP_TEST_SHARDS"] = str(shards)
        # Same order as the workflow: options first, then the selected modules.
        prefix = command[:options_prefix]
        rest = command[options_prefix:]
        commands.append(([*prefix, "-p", SHARD_PLUGIN, *rest], env))
    return commands


def _summary_line(output: str) -> str:
    """pytest's own last summary line, which is where a shard's counts live."""
    for line in reversed(output.strip().splitlines()):
        if any(word in line for word in _SUMMARY_WORDS):
            return line.strip()
    return ""


def _report(results: list[tuple[int, str]], seconds: float, *, lane: str = "credential-free") -> int:
    """One line per shard, then the summed lane. Any shard that failed fails the lane.

    A shard that ran nothing (pytest's exit 5) is harmless only while another
    shard executed tests and every real exit succeeded: a lane whose shards all
    ran nothing verified nothing, and it fails - the sharded shape of the
    governance exception must not sum to a green total.
    """
    totals: Counter[str] = Counter()
    codes = []
    for index, (code, output) in enumerate(results, 1):
        codes.append(code)
        line = _summary_line(output)
        print(f"shard {index}/{len(results)} exit {code}: {line or 'no output'}")
        for value, label in _COUNTS.findall(line):
            if label == "deselected":
                # Each shard deselects the items the plugin assigned to the other
                # shards: summing that number counts the suite several times.
                continue
            totals["error" if label.startswith("error") else label] += int(value)
        if code not in (0, NO_TESTS_EXIT_CODE):
            print(output.rstrip())
    parts = [
        f"{totals[label]} {label}"
        for label in ("failed", "error", "skipped", "xfailed", "xpassed", "passed")
        if label in totals
    ]
    counts = f"{', '.join(parts)}, " if parts else "no tests ran, "
    print(f"lane total: {counts}in {seconds:.1f}s across {len(results)} shards")
    if all(code == NO_TESTS_EXIT_CODE for code in codes):
        print(f"every shard of the {lane} lane ran no test: the lane verified nothing")
        return 1
    return 0 if all(code in (0, NO_TESTS_EXIT_CODE) for code in codes) else 1


def _run_lane(command: list[str], runner: Callable[[list[str]], int], *, lane: str = "credential-free") -> int:
    """Run one process and report an empty lane honestly.

    pytest exits 5 when its selection ran no test. Handing that raw exit to the
    commit hook was the governance exception: a non-zero gate that verified
    nothing, which the fix rounds then had to bypass. Report the empty run and
    fail as a normal lane failure instead; the selector no longer hands a
    selection the lane can run nothing from, so this path is a backstop.
    """
    code = runner(command)
    if code == NO_TESTS_EXIT_CODE:
        print(f"{lane} lane ran no tests (pytest exit {NO_TESTS_EXIT_CODE}): nothing was verified")
        return 1
    return code


#: The shard seam, derived from a caller-supplied runner: a test that fakes the
#: executor fakes it for shards too, so no real process is ever started.
def _shard_via(
    runner: Callable[[list[str]], int],
) -> Callable[[list[str], dict[str, str]], tuple[int, str]]:
    def run_shard(command: list[str], env: dict[str, str]) -> tuple[int, str]:
        return runner(command), ""

    return run_shard


def _run_sharded(
    command: list[str],
    shards: int,
    *,
    options_prefix: int,
    explain: bool,
    lane: str,
    shard_runner: Callable[[list[str], dict[str, str]], tuple[int, str]],
    runner: Callable[[list[str]], int],
) -> int:
    """Run one lane: ``shards`` processes over the partition, or one process.

    The shard plugin is an option, so it joins the option block ahead of the
    module arguments - the partition keeps every module whole, so a shard never
    splits a module-scoped fixture. ``--explain`` announces the same decision,
    the command and the environment each shard would get, and starts nothing.
    """
    if shards > 1:
        print(f"lane shards: {shards}")
        print(" ".join([*command[:options_prefix], "-p", SHARD_PLUGIN, *command[options_prefix:]]))
        if explain:
            for index in range(shards):
                print(f"  shard {index + 1}/{shards}: OPENSHIP_TEST_SHARD={index} OPENSHIP_TEST_SHARDS={shards}")
            return 0
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=shards) as pool:
            results = list(
                pool.map(
                    lambda pair: shard_runner(*pair),
                    shard_commands(command, shards, options_prefix=options_prefix),
                )
            )
        return _report(results, time.monotonic() - started, lane=lane)
    if explain:
        return 0
    return _run_lane(command, runner, lane=lane)


def _pg_lane_gate() -> str | None:
    """Why the PostgreSQL lane cannot run, or None when its doors are set.

    The lane never invents an endpoint and never writes a credential: the
    fixture reads both doors from the process environment, so a launcher that
    sees them absent starts no process and says which door is missing.
    """
    if os.environ.get(PG_LANE_SELECTOR_ENV, "") != "1":
        return f"{PG_LANE_SELECTOR_ENV} is not set to 1"
    if not os.environ.get(PG_LANE_URL_ENV, ""):
        return f"{PG_LANE_URL_ENV} is not set"
    return None


def _pg_lane_command(marker: str, targets: Iterable[str]) -> list[str]:
    """The PostgreSQL lane command: the marker, the documented ignores, then the targets."""
    command = [*_pytest_options(marker)]
    for path in PG_LANE_IGNORES:
        command += ["--ignore", path]
    command.extend(targets)
    return command


def run_pg_lane(
    shards_requested: str,
    explain: bool,
    *,
    cpus: int,
    inside_shard: str | None,
    shard_runner: Callable[[list[str], dict[str, str]], tuple[int, str]],
    runner: Callable[[list[str]], int],
    targets: tuple[str, ...] = (),
    marker: str | None = None,
) -> int:
    """Run the PostgreSQL gate lane - the whole lane, or the named modules - in shards."""
    blocked = _pg_lane_gate()
    if blocked:
        print(f"pg-lane: {blocked}: the PostgreSQL lane ran nothing")
        return 2
    marker = marker or PG_LANE_MARKER
    if targets:
        # Named modules are the developer's own selection: the documented
        # ignore exists to keep a broker-gated module out of the whole-lane
        # sweep, so a module named explicitly is honoured, not ignored.
        print(f"pg-lane: {len(targets)} named PostgreSQL module(s)")
        command = [*_pytest_options(marker), *targets]
    else:
        print("pg-lane: the whole PostgreSQL gate lane")
        command = _pg_lane_command(marker, (PG_LANE_TARGET,))
    print(" ".join(command))
    if shards_requested == "auto":
        shards = min(PG_LANE_AUTO_SHARDS, max(1, cpus))
    else:
        shards = int(shards_requested)
    if inside_shard is not None:
        # Auto-shard is a top-level decision only: a lane already running as a
        # shard runs one process, never a fan-out of its own.
        shards = 1
    elif targets:
        # The partition keeps every module whole, so a shard beyond the number
        # named collects nothing.
        shards = min(shards, max(1, len(targets)))
    return _run_sharded(
        command,
        shards,
        options_prefix=len(PG_PYTEST_PREFIX),
        explain=explain,
        lane="PostgreSQL",
        shard_runner=shard_runner,
        runner=runner,
    )


def run_direct_targets(
    targets: list[str],
    *,
    marker: str | None,
    pg_lane: bool,
    shards_requested: str,
    explain: bool,
    cpus: int,
    inside_shard: str | None,
    shard_runner: Callable[[list[str], dict[str, str]], tuple[int, str]],
    runner: Callable[[list[str]], int],
) -> int:
    """Run exactly the named modules, sharded by the same partition, under a lane marker.

    This is the quick loop a developer asks for: one module, one process, and
    the lane expression still applied, so a named module keeps the credential
    door it belongs to - name ``--pg-lane`` when the selection needs Postgres.
    The mapper is skipped: the modules came from the command line, so the graph
    has nothing to infer, and the shard partition caps at the modules named.
    """
    if pg_lane:
        return run_pg_lane(
            shards_requested,
            explain,
            cpus=cpus,
            inside_shard=inside_shard,
            shard_runner=shard_runner,
            runner=runner,
            targets=tuple(targets),
            marker=marker,
        )
    lane_marker = marker or LANE_MARKER_EXPRESSION
    print(f"direct: {len(targets)} named module(s), the mapper not consulted")
    command = [*_pytest_options(lane_marker), *targets]
    print(" ".join(command))
    shards = _shard_count(testselect.Selected(files=tuple(targets), reasons=()), shards_requested, cpus)
    if inside_shard is not None:
        shards = 1
    return _run_sharded(
        command,
        shards,
        options_prefix=len(PYTEST_PREFIX),
        explain=explain,
        lane="credential-free" if lane_marker == LANE_MARKER_EXPRESSION else "marker",
        shard_runner=shard_runner,
        runner=runner,
    )


def run(
    argv: list[str],
    *,
    repo_root: Path,
    changed: Iterable[str] | None = None,
    runner: Callable[[list[str]], int] | None = None,
    plan: testselect.Plan | None = None,
    shard_runner: Callable[[list[str], dict[str, str]], tuple[int, str]] | None = None,
    cpus: int | None = None,
) -> int:
    """Decide, announce, and run. Returns the lane's exit code."""
    if runner is None:
        runner = _run_and_exit_code
        if shard_runner is None:
            shard_runner = _run_and_capture
    elif shard_runner is None:
        shard_runner = _shard_via(runner)
    args = argparse.ArgumentParser(prog="run_selected_tests", description=__doc__)
    args.add_argument(
        "--explain",
        action="store_true",
        help="print the plan, why each module is in it, and the exact command - and run nothing",
    )
    args.add_argument(
        "--full-lane",
        action="store_true",
        help="run the whole credential-free lane (the pre-push gate asks for this)",
    )
    args.add_argument(
        "--pg-lane",
        action="store_true",
        help="run the whole PostgreSQL gate lane in shards (needs OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 and TEST_POSTGRES_URL)",
    )
    args.add_argument(
        "--shards",
        default="auto",
        help="'auto' shards the full lane or selections over 10 modules; a number forces that many on any plan",
    )
    args.add_argument(
        "--marker",
        default=None,
        help="override the lane's pytest -m expression (the lane flag still owns its credential doors)",
    )
    args.add_argument(
        "targets",
        nargs="*",
        help="pytest targets to run instead of the mapped selection: tests/test_x.py, tests/integration/test_y_postgres.py::test_z",
    )
    parsed = args.parse_args(argv)
    inside_shard = os.environ.get(SHARD_ENV)
    if parsed.shards != "auto":
        try:
            forced = int(parsed.shards)
        except ValueError:
            forced = 0
        if forced < 1:
            print("--shards must be 'auto' or a positive integer")
            return 2
        if forced > 1 and inside_shard is not None:
            # Every shard runs this suite. A shard that shards again forks the
            # lane inside itself, and each nesting level runs every test again.
            print(
                "cannot shard a lane that is already running inside a shard "
                f"({SHARD_ENV}={inside_shard}); it would fork itself"
            )
            return 2

    resolved_cpus = cpus if cpus is not None else (os.cpu_count() or 1)

    if parsed.targets and parsed.full_lane:
        # --full-lane names the whole lane and the targets narrow a run: the
        # two requests cannot both be honoured, and refusing is cheaper than
        # silently picking one of them.
        print("--full-lane names the whole lane; name the modules without it to narrow a run")
        return 2

    if parsed.targets:
        return run_direct_targets(
            parsed.targets,
            marker=parsed.marker,
            pg_lane=parsed.pg_lane,
            shards_requested=parsed.shards,
            explain=parsed.explain,
            cpus=resolved_cpus,
            inside_shard=inside_shard,
            shard_runner=shard_runner,
            runner=runner,
        )

    if parsed.pg_lane and not parsed.full_lane:
        # The gate lane is not derived from the staged files: it runs the whole
        # PostgreSQL lane, credential doors checked, in shards.
        return run_pg_lane(
            parsed.shards,
            parsed.explain,
            cpus=resolved_cpus,
            inside_shard=inside_shard,
            shard_runner=shard_runner,
            runner=runner,
            marker=parsed.marker,
        )

    if changed is None:
        try:
            changed = changed_files_from_index(repo_root)
        except Exception as exc:  # noqa: BLE001 - a gate that cannot read the index blocks the commit; it never falls back to running nothing.
            print(f"git failed: {exc}")
            return 2

    try:
        if plan is None:
            plan = testselect.map_files(changed, api_root=repo_root / "apps" / "api")
    except Exception as exc:  # noqa: BLE001 - an unreadable graph blocks the commit, same rule as a failed test.
        print(f"mapper failed: {exc}")
        return 2

    if parsed.full_lane:
        plan = testselect.FullLane("--full-lane: the whole credential-free lane")

    print(plan.kind)
    if isinstance(plan, testselect.Skip):
        print(f"skip: {plan.reason}")
        return 0
    if isinstance(plan, testselect.Selected):
        print(f"selected {len(plan.files)} test modules")
        if parsed.explain:
            for target, reason in plan.reasons:
                print(f"  {target} <- {reason}")
    else:
        print(plan.reason)

    command = build_command(plan)
    print(" ".join(command))
    shards = _shard_count(plan, parsed.shards, resolved_cpus)
    if inside_shard is not None:
        # Auto-shard is a top-level decision only: a lane already running as a
        # shard runs one process, never a fan-out of its own.
        shards = 1
    credential_free = _run_sharded(
        command,
        shards,
        options_prefix=len(PYTEST_PREFIX),
        explain=parsed.explain,
        lane="credential-free",
        shard_runner=shard_runner,
        runner=runner,
    )
    if not parsed.pg_lane:
        return credential_free
    # --full-lane --pg-lane: both lanes from one command, one after the other.
    # They never overlap on their own: every Postgres shard replays its own
    # Alembic chain against the one Postgres service, and the documented policy
    # forbids two lanes at once, so the gate waits for the credential-free
    # total before the PostgreSQL lane starts.
    postgres = run_pg_lane(
        parsed.shards,
        parsed.explain,
        cpus=resolved_cpus,
        inside_shard=inside_shard,
        shard_runner=shard_runner,
        runner=runner,
        marker=parsed.marker,
    )
    if credential_free == 0 and postgres == 0:
        return 0
    print("both lanes: at least one lane failed")
    return 1


def main(argv: list[str]) -> int:
    return run(argv, repo_root=REPO_ROOT)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
