"""Map a commit's files to the tests that import them.

The commit gate needs a selection it can explain: this module reads the
repository's own imports with ``ast`` and answers which test modules can
observe a changed source module. It is a pure function over a file list with
no cache: 412 files parse in about half a second, so staleness is not a risk
worth a cache.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

APPS_API = Path(__file__).resolve().parents[1]
REPO_ROOT = APPS_API.parents[1]


@dataclass(frozen=True)
class FullLane:
    """The selection cannot be trusted: run the whole credential-free lane."""

    reason: str
    kind: str = "full-lane"


@dataclass(frozen=True)
class Selected:
    """The test modules a changed file can affect, with the reason for each."""

    files: tuple[str, ...]
    reasons: tuple[tuple[str, str], ...]
    kind: str = "selected"


@dataclass(frozen=True)
class Skip:
    """No changed file is visible to the test lanes."""

    reason: str
    kind: str = "skip"


def _module_name(path: Path, api_root: Path) -> str:
    parts = list(path.relative_to(api_root).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _imported_names(node: ast.AST, package: list[str]) -> set[str]:
    """Every dotted module an import statement can make this file depend on.

    Relative imports are resolved against ``package`` - the directory the
    importing file sits in - because `src/openship` is written almost entirely
    in them: `from .task_graph import …` and `from ...providers.errors import …`
    name modules as exactly as an absolute import does, and a graph that read
    only absolute imports would map most of `src` to no test at all.
    """
    names: set[str] = set()
    if isinstance(node, ast.ImportFrom):
        if node.level:
            base = package[: len(package) - (node.level - 1)]
            if not base:
                return names
            parts = base + (node.module.split(".") if node.module else [])
            prefix = ".".join(parts)
            candidates = {prefix, *(f"{prefix}.{alias.name}" for alias in node.names)}
        elif node.module is None:
            return names
        else:
            candidates = {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
    elif isinstance(node, ast.Import):
        candidates = {alias.name for alias in node.names}
    else:
        return names
    for candidate in candidates:
        parts = candidate.split(".")
        for index in range(1, len(parts) + 1):
            names.add(".".join(parts[:index]))
    return names


GRAPH_ROOTS = ("src.", "tests.")


def build_graph(api_root: Path) -> dict[str, set[str]]:
    """Dotted module name -> the dotted names whose imports mention it."""
    graph: dict[str, set[str]] = {}
    for directory in (api_root / "src", api_root / "tests"):
        for path in sorted(directory.rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            importer = _module_name(path, api_root)
            package = list(path.relative_to(api_root).with_suffix("").parts)[:-1]
            for node in ast.walk(tree):
                for imported in _imported_names(node, package):
                    if not imported.startswith(GRAPH_ROOTS):
                        continue
                    graph.setdefault(imported, set()).add(importer)
    return graph


def _node_path(node: str, api_root: Path) -> str:
    path = api_root.joinpath(*node.split(".")).with_suffix(".py")
    return path.relative_to(api_root.parents[1]).as_posix()


def tests_for_src(graph: dict[str, set[str]], module: str, api_root: Path) -> set[str]:
    """Test modules importing ``module``, closing transitively through ``src``."""
    selected: set[str] = set()
    seen: set[str] = {module}
    pending = [module]
    while pending:
        node = pending.pop()
        for importer in graph.get(node, set()):
            if importer in seen:
                continue
            seen.add(importer)
            if importer.startswith("tests."):
                selected.add(_node_path(importer, api_root))
            elif importer.startswith("src."):
                pending.append(importer)
    return selected


Plan = FullLane | Selected | Skip

# A commit touching any of these runs the whole credential-free lane: the
# selection cannot see what shared infrastructure changes, and an empty
# selection is never a pass.
FULL_LANE_TRIGGERS: tuple[str, ...] = (
    "apps/api/pyproject.toml",
    "apps/api/uv.lock",
    ".pre-commit-config.yaml",
    "apps/api/scripts/",
    "scripts/",
    "apps/api/alembic/",
    "apps/api/tests/fixtures/",
)

# Paths the test lanes never read, so they cannot select or force anything.
IGNORED_PREFIXES: tuple[str, ...] = ("docs/", "deploy/", "poc/", "apps/web/", ".github/")

# Paths whose changes the import graph can follow.
CODE_PREFIXES: tuple[str, ...] = ("apps/api/src/", "apps/api/tests/")

# The markers the credential-free lane deselects. ``run_selected_tests.py`` owns
# the lane expression (``LANE_MARKER_EXPRESSION``); these names are what tells
# whether a selected test module can contribute any test that lane runs. A
# selection whose tests all need services collects nothing: pytest exits 5, and
# the gate must not call an empty run a pass.
CREDENTIAL_MARKERS = frozenset({"postgres", "provider_live", "full_stack", "jetstream"})


def _mark_names(node: ast.AST) -> set[str]:
    """Names a mark expression can mention: ``pytest.mark.postgres`` -> ``postgres``."""
    return {
        *(item.attr for item in ast.walk(node) if isinstance(item, ast.Attribute)),
        *(item.id for item in ast.walk(node) if isinstance(item, ast.Name)),
    }


def _credential_requiring_module(module: str, api_root: Path) -> bool:
    """True when every test the module's file holds demands a credential lane.

    A file that holds no test (support, harness or fixture module), or one that
    does not parse, is not a credential-requiring test module: it contributes
    no test to any lane either way, and it stays where today's selection puts
    it. Only a module whose collected tests all carry - directly or through the
    module's own ``pytestmark`` - a marker the credential-free lane deselects is
    a module that lane can run nothing from.
    """
    path = api_root.joinpath(*module.split(".")).with_suffix(".py")
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False
    module_marks: set[str] = set()
    for statement in tree.body:
        names_pytestmark = (
            isinstance(statement, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in statement.targets)
        ) or (
            isinstance(statement, ast.AnnAssign)
            and isinstance(statement.target, ast.Name)
            and statement.target.id == "pytestmark"
        )
        if names_pytestmark and statement.value is not None:
            module_marks |= _mark_names(statement.value)
    tests = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test")
    ]
    if not tests:
        return False
    lane_module_marks = module_marks & CREDENTIAL_MARKERS
    return all(
        lane_module_marks
        or {name for decorator in node.decorator_list for name in _mark_names(decorator)} & CREDENTIAL_MARKERS
        for node in tests
    )


def _sources_imported(module: str, api_root: Path, graph: dict[str, set[str]]) -> set[str]:
    """The source modules whose import lists mention ``module``.

    Import prefixes alone: the graph also carries the parent of an absolute
    import, and a prefix that names no module file must not widen the guards -
    only a real source module's own imports count as affected sources.
    """
    return {
        name
        for name, importers in graph.items()
        if name.startswith("src.")
        and module in importers
        and (api_root / Path(*name.split("."))).with_suffix(".py").is_file()
    }


def _full_lane_reason(path: str) -> str | None:
    if path.endswith("conftest.py"):
        return f"{path} is shared fixture code for every lane"
    for trigger in FULL_LANE_TRIGGERS:
        if path == trigger or path.startswith(trigger):
            return f"{path} is shared lane infrastructure"
    return None


def _module_of(path: str) -> str:
    """The dotted module a repo-root-relative ``apps/api/`` path names."""
    parts = list(PurePosixPath(path).relative_to("apps/api").with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _selection_for(path: str, api_root: Path, graph: dict[str, set[str]]) -> set[str]:
    """The test modules this changed file can affect, and how they are named."""
    if not path.endswith(".py"):
        return set()
    module = _module_of(path)
    if module.startswith("src."):
        selected = tests_for_src(graph, module, api_root)
    else:
        selected = {path} if PurePosixPath(path).name.startswith("test_") else set()
        selected |= {
            _node_path(importer, api_root)
            for importer in graph.get(module, set())
            if importer.startswith("tests.")
        }
    # A conftest is collected with its directory: naming it as a target only
    # inflates the count, and pytest never runs tests from it.
    return {target for target in selected if PurePosixPath(target).name != "conftest.py"}


def map_files(
    changed: Iterable[str],
    *,
    api_root: Path = APPS_API,
    graph: dict[str, set[str]] | None = None,
) -> Plan:
    """Decide what the commit gate runs for this set of changed paths."""
    paths = sorted(set(changed))
    if not paths:
        return Skip("no file the test lanes observe")

    for path in paths:
        reason = _full_lane_reason(path)
        if reason:
            return FullLane(reason)

    code = [path for path in paths if path.startswith(CODE_PREFIXES)]
    if not code:
        return Skip("no file the test lanes observe")

    if graph is None:
        graph = build_graph(api_root)

    files: set[str] = set()
    reasons: list[tuple[str, str]] = []
    for path in code:
        selected = _selection_for(path, api_root, graph)
        if not selected:
            return FullLane(f"{path} maps to no test module")
        files |= selected
        label = _module_of(path) if path.startswith("apps/api/src/") else path
        reasons.extend((target, f"{label} -> {target}") for target in sorted(selected))

    runnable = {path for path in files if not _credential_requiring_module(_module_of(path), api_root)}
    if runnable != files:
        # A module whose tests all demand credential lanes contributes no test
        # to the credential-free lane: naming only such modules is what made the
        # lane collect nothing and pytest exit 5 - the recorded governance
        # exception, a gate that aborted or summed empty without verifying one
        # test. Drop the modules the lane runs nothing from.
        if runnable:
            files = runnable
            reasons = [(target, reason) for target, reason in reasons if target in files]
        else:
            # Nothing runnable was selected: name the credential-free guards of
            # the same sources when the graph knows them.
            guards: dict[str, str] = {}
            for module in sorted(_module_of(path) for path in files):
                for source in sorted(_sources_imported(module, api_root, graph)):
                    for guard in tests_for_src(graph, source, api_root):
                        if (
                            guard not in guards
                            and PurePosixPath(guard).name != "conftest.py"
                            and not _credential_requiring_module(_module_of(guard), api_root)
                        ):
                            guards[guard] = f"{source} -> {guard}"
            if not guards:
                return FullLane(
                    "no selected module holds a credential-free test and none is guarded: "
                    + ", ".join(sorted(files))
                )
            files = set(guards)
            reasons = [(guard, reason) for guard, reason in guards.items()]

    return Selected(tuple(sorted(files)), tuple(reasons))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="testselect", description=__doc__)
    parser.add_argument("--explain", action="store_true", help="print why each module was selected")
    parser.add_argument("files", nargs="*", help="repo-root-relative changed paths")
    args = parser.parse_args(argv)

    plan = map_files(args.files, api_root=APPS_API)
    print(plan.kind)
    if isinstance(plan, Selected):
        print(f"selected {len(plan.files)} test modules")
        if args.explain:
            for target, reason in plan.reasons:
                print(f"  {target} <- {reason}")
    else:
        print(plan.reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
