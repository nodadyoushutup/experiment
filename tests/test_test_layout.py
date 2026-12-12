"""No two ``test_*.py`` files in the repo may share a basename.

Jira EXPERIMENT-97: bare ``python -m pytest`` from the repo root aborts during
collection with "import file mismatch" when two test files share a basename,
because pytest imports top-level test modules by basename alone (the suite has
no ``__init__.py`` packaging). A committed scratch copy of
``tests/test_alert_bulk_dismiss.py`` lived at
``EXPERIMENT-51/tests/test_alert_bulk_dismiss.py`` and shadowed the real module,
so collection died on the checkout root while the path-scoped CI command
(``python -m pytest tests/ -v``) stayed green. This guard walks the checkout and
fails if that layout ever comes back; it is a pure filesystem walk (no
subprocess, no network, no database).
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Directories pruned before descending: build/vendor trees are slow and never
#: hold collected tests, and the caches are regenerated churn.
PRUNED_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".cache",
        "node_modules",
        "site-packages",
        "build",
        "dist",
        "htmlcov",
    }
)
#: Any directory whose name starts with this is a linked worktree checkout
#: (``.worktrees/<name>``), i.e. a second copy of the suite.
PRUNED_DIR_PREFIXES = (".worktrees",)


def _is_worktree_mount(path: Path) -> bool:
    """True when ``path`` is itself a checkout (.git directory *or* file)."""
    return (path / ".git").exists()


def walk_test_modules(root: Path = ROOT) -> dict[str, list[str]]:
    """Map every ``test_*.py`` basename under ``root`` to its full paths."""
    found: dict[str, list[str]] = {}
    for dirpath, dirs, files in os.walk(root):
        here = Path(dirpath)
        # Prune in place so os.walk never descends into the skipped trees.
        dirs[:] = sorted(
            name
            for name in dirs
            if name not in PRUNED_DIR_NAMES
            and not name.startswith(PRUNED_DIR_PREFIXES)
            and not _is_worktree_mount(here / name)
        )
        for name in files:
            if name.startswith("test_") and name.endswith(".py"):
                found.setdefault(name, []).append(str((here / name).resolve()))
    return found


def duplicate_basenames(paths_by_basename: dict[str, list[str]]) -> dict[str, list[str]]:
    """The entries of ``paths_by_basename`` claimed by more than one path."""
    return {
        basename: sorted(paths)
        for basename, paths in paths_by_basename.items()
        if len(paths) > 1
    }


def test_walk_finds_this_module():
    """Sanity check: the walk reaches the suite and prunes nothing needed."""
    found = walk_test_modules()
    assert str(Path(__file__).resolve()) in found["test_test_layout.py"]
    assert str((ROOT / "tests" / "test_alert_bulk_dismiss.py").resolve()) in found[
        "test_alert_bulk_dismiss.py"
    ]


def test_duplicate_basenames_flags_copies():
    """The duplicate check itself works on a synthetic collision."""
    duplicates = duplicate_basenames(
        {"test_x.py": ["/a/tests/test_x.py", "/b/tests/test_x.py"], "test_y.py": ["/y"]}
    )
    assert duplicates == {"test_x.py": ["/a/tests/test_x.py", "/b/tests/test_x.py"]}


def test_no_duplicate_test_module_basenames():
    """Bare ``python -m pytest`` imports test modules by basename, so a second
    ``test_*.py`` with the same name anywhere in the checkout aborts collection
    with "import file mismatch" before a single test runs (EXPERIMENT-97)."""
    duplicates = duplicate_basenames(walk_test_modules())
    lines = [
        f"every test_*.py basename must be unique for bare `python -m pytest` to "
        f"collect {ROOT}",
        f"found {len(duplicates)} duplicated basename(s):",
    ]
    for basename in sorted(duplicates):
        lines.append(f"  {basename}:")
        lines.extend(f"    {path}" for path in duplicates[basename])
    assert not duplicates, "\n".join(lines)
