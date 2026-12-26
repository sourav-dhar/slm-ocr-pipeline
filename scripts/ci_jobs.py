"""Which of CI's jobs a change has to run, and whether the run passed.

    python3 scripts/ci_jobs.py decide   writes `kind=true` or `kind=false`
    python3 scripts/ci_jobs.py gate     fails unless every job ended as it should

``decide`` is the ``changes`` job of ``ci.yml``: it says whether the jobs on kind
have anything to test. On ``main``, by hand, on anything but a pull request and
on a pull request into another branch than ``main`` (``BASE``) they do. On a
pull request into ``main`` they do unless every path it changes is known to be
unrelated to them, so a path this file does not name runs them, as does a
comparison that fails.

``gate`` is ``ci-ok``: it reads ``NEEDS``, the workflow's ``toJSON(needs)``, and
passes if every job succeeded. A job named in ``SKIPPABLE`` may also have been
skipped, if ``changes`` succeeded and said `kind=false`. ``ci-ok`` fails a
failed or cancelled job by itself before it runs this, as this file is the pull
request's own copy; what is left to it is to judge the skips.

Both run on the runner's own Python, with the standard library alone.
"""

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

# What the jobs on kind read, run or build from. A name that ends in "/" is a
# directory and all that is in it. Each of these runs the jobs, though a
# directory below is unrelated.
DEPENDENCIES = (
    # The jobs themselves, and this decision.
    ".github/workflows/ci.yml",
    "scripts/ci_jobs.py",
    # The recipes they run, and the environment `uv sync --locked` installs for
    # them: the manifest of every workspace member, and the lock.
    "justfile",
    ".python-version",
    "pyproject.toml",
    "uv.lock",
    "benchmarks/pyproject.toml",
    "targets/modal/pyproject.toml",
    # The MCP tool, its manifest among it, which milestone 12's exit evidence
    # starts against the cluster: as a process, which no test need import.
    "clients/mcp/",
    # What the two images are built from: docker-bake.hcl, the Dockerfiles in
    # services/, the files .dockerignore lets in, and the script that names them.
    "docker-bake.hcl",
    ".dockerignore",
    "Cargo.toml",
    "Cargo.lock",
    "services/",
    "core/",  # also the tests' support modules, in core/tests/
    "scripts/images.py",
    # The cluster, its platform, the manifests and the tests on it.
    "deploy/",
    # The job store's image, which the tests on kind read; the simulator's
    # image and settings, which the manifests repeat.
    "compose.yaml",
    "simulator/",
    # The contract suite, which a test on kind runs, and the documents it and
    # the other tests submit.
    "contract-suite/",
    "contracts/",
)

# What the jobs on kind cannot depend on. A path in neither list runs them.
UNRELATED = (
    # Documentation, plans, records and licence texts.
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    "GLOSSARY.md",
    "LICENSE",
    "NOTICE",
    "README.md",
    "docs/",
    "plans/",
    "results/",
    "mkdocs.yml",
    # Packages that are in no image and that no test on kind imports.
    "benchmarks/",
    "targets/",
    # Tests and settings of checks that other jobs run.
    "scripts/tests/",
    "typings/",
    "deny.toml",
    "cliff.toml",
    ".editorconfig",
    ".pre-commit-config.yaml",
    # The repository's other settings on GitHub.
    ".github/ISSUE_TEMPLATE/",
    ".github/dependabot.yml",
    ".github/pull_request_template.md",
    ".github/workflows/pages.yml",
    ".github/workflows/pr-title.yml",
    ".github/workflows/release.yml",
)


def _listed(path: str, entries: Iterable[str]) -> bool:
    return any(
        path.startswith(entry) if entry.endswith("/") else path == entry
        for entry in entries
    )


def affecting(paths: Iterable[str]) -> list[str]:
    """Those of ``paths`` that can change what the jobs on kind do."""
    return [
        path
        for path in paths
        if _listed(path, DEPENDENCIES) or not _listed(path, UNRELATED)
    ]


def _git(*arguments: str) -> str:
    return subprocess.run(  # noqa: S603 - git, on arguments from this file
        ["git", *arguments],  # noqa: S607 - whichever git is installed
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout


def changed_paths() -> list[str]:
    """What the pull request changes against its base: the commit checked out is
    its merge into the base, so the first parent is the base. Both names of a
    moved file are given."""
    # Fails on a commit that is no merge, whose first parent is not the base.
    _git("rev-parse", "--verify", "--quiet", "HEAD^2")
    names = _git("diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD")
    return [name for name in names.split("\0") if name]


def _runs_the_jobs_on_kind(event: str, base: str) -> bool:
    if event != "pull_request":
        print(f"the event is {event!r}, not a pull request: the jobs run")
        return True
    # A skip holds only against a base that has passed them, as main has. Another
    # branch may not have, and a change of base to main starts no new run.
    if base != "main":
        print(f"the base is {base!r}, not main: the jobs run")
        return True
    try:
        paths = changed_paths()
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        print(f"::warning::the change could not be compared, so they run: {error}")
        return True
    if not paths:
        print("no changed path was found: the jobs run")
        return True
    found = affecting(paths)
    print(f"{len(found)} of {len(paths)} changed paths can affect the jobs on kind")
    for path in found:
        print(f"  {path!r}")
    return bool(found)


def decide() -> None:
    event, base = os.environ.get("EVENT", ""), os.environ.get("BASE", "")
    kind = "true" if _runs_the_jobs_on_kind(event, base) else "false"
    print(f"kind={kind}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"kind={kind}\n")


def complaints(needs: Mapping[str, Any], skippable: Sequence[str]) -> list[str]:
    """Why the run whose jobs ended as ``needs`` says does not pass."""
    if not needs:
        return ["no job's result was given"]
    changes = needs.get("changes", {})
    unaffected = (
        changes.get("result") == "success"
        and changes.get("outputs", {}).get("kind") == "false"
    )
    found: list[str] = []
    for name, job in needs.items():
        result = job.get("result")
        if result == "success":
            continue
        if result == "skipped" and name in skippable and unaffected:
            continue
        found.append(f"the job {name} finished with {result!r}")
    return found


def gate() -> None:
    needs = json.loads(os.environ["NEEDS"])
    for name, job in needs.items():
        print(f"{name}: {job.get('result')}")
    found = complaints(needs, os.environ.get("SKIPPABLE", "").split())
    for complaint in found:
        print(f"::error::{complaint}")
    if found:
        sys.exit(1)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Decide CI's jobs, and judge them.")
    parser.add_argument("command", choices=("decide", "gate"))
    command = parser.parse_args(argv).command
    {"decide": decide, "gate": gate}[command]()


if __name__ == "__main__":
    main()
