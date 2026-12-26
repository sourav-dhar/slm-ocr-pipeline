"""When CI's jobs on kind run, and what `ci-ok` accepts: ``scripts/ci_jobs.py``
and how ``ci.yml`` uses it."""

import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

import ci_jobs

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci_jobs.py"
# What a job that the decision can skip carries, and nothing looser: after a
# failed or unreadable decision the output is empty, and the job runs.
SKIP_CONDITION = "${{ !cancelled() && needs.changes.outputs.kind != 'false' }}"


def _jobs() -> dict[str, Any]:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]


@pytest.mark.parametrize(
    "path",
    [
        ".dockerignore",
        ".github/workflows/ci.yml",
        ".python-version",
        "Cargo.lock",
        "Cargo.toml",
        "benchmarks/pyproject.toml",
        # The MCP tool, which milestone 12's exit evidence starts against the
        # cluster, as a process that no test imports (task 12.6).
        "clients/mcp/pyproject.toml",
        "clients/mcp/src/slm_ocr_mcp/server.py",
        "compose.yaml",
        "contract-suite/src/slm_ocr_contract/suite/checks.py",
        "contracts/openapi.yaml",
        "core/src/slm_ocr/result.py",
        "core/tests/valkey_support.py",
        "deploy/kubernetes/base/valkey.conf",
        "docker-bake.hcl",
        "justfile",
        "pyproject.toml",
        "scripts/ci_jobs.py",
        "scripts/images.py",
        "services/api/Dockerfile",
        "services/worker/src/slm_ocr_worker/store.py",
        "simulator/config.yaml",
        "targets/modal/pyproject.toml",
        "uv.lock",
        # Listed nowhere, so not known to be unrelated.
        "rust-toolchain.toml",
        "scripts/pages_gate.py",
        ".github/workflows/new.yml",
        "new-package/src/module.py",
        "clients/other/src/module.py",
        "new-file",
        # Only the whole name of a file, or what is inside a directory, counts.
        "docs",
        "README.md.orig",
        "deploy-notes/a.txt",
    ],
)
def test_a_path_that_can_affect_the_jobs_on_kind(path: str) -> None:
    assert ci_jobs.affecting([path]) == [path]


@pytest.mark.parametrize(
    "path",
    [
        ".editorconfig",
        ".github/ISSUE_TEMPLATE/task.yml",
        ".github/dependabot.yml",
        ".github/pull_request_template.md",
        ".github/workflows/pages.yml",
        ".github/workflows/pr-title.yml",
        ".github/workflows/release.yml",
        ".pre-commit-config.yaml",
        "CLAUDE.md",
        "CONTRIBUTING.md",
        "GLOSSARY.md",
        "LICENSE",
        "NOTICE",
        "README.md",
        "benchmarks/envs/omnidocbench/uv.lock",
        "benchmarks/src/slm_ocr_bench/cli.py",
        "cliff.toml",
        "deny.toml",
        "docs/kubernetes.md",
        "mkdocs.yml",
        "plans/02-milestones.md",
        "results/README.md",
        "scripts/tests/test_pages_gate.py",
        "targets/modal/src/slm_ocr_modal/spend.py",
        "typings/pypdfium2/__init__.pyi",
    ],
)
def test_a_path_that_cannot(path: str) -> None:
    assert ci_jobs.affecting([path]) == []


@pytest.mark.parametrize("entry", sorted({*ci_jobs.DEPENDENCIES, *ci_jobs.UNRELATED}))
def test_every_listed_path_is_there(entry: str) -> None:
    path = ROOT / entry
    assert path.is_dir() if entry.endswith("/") else path.is_file()


def _copied_into_the_images() -> set[str]:
    """What the Dockerfiles copy from the repository, and what .dockerignore
    lets into the build."""
    sources: set[str] = set()
    for dockerfile in ROOT.glob("services/*/Dockerfile"):
        for line in dockerfile.read_text(encoding="utf-8").splitlines():
            words = line.split()
            if words[:1] == ["COPY"] and not words[1].startswith("--from="):
                sources.update(words[1:-1])
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    sources.update(line[1:] for line in ignore.splitlines() if line.startswith("!"))
    return sources


def test_what_the_images_are_built_from_is_a_dependency() -> None:
    sources = _copied_into_the_images()
    assert "benchmarks/pyproject.toml" in sources
    files = [f"{s}/a" if (ROOT / s).is_dir() else s for s in sorted(sources)]
    assert ci_jobs.affecting(files) == files


def test_every_workspace_members_manifest_is_a_dependency() -> None:
    """`uv sync --locked`, which the jobs on kind run, reads each."""
    root = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    members = root["tool"]["uv"]["workspace"]["members"]
    manifests = [f"{member}/pyproject.toml" for member in members]
    assert ci_jobs.affecting(manifests) == manifests


def _imported(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
    return names


def test_what_the_tests_on_kind_import_is_a_dependency() -> None:
    deploy = ROOT / "deploy"
    sources = [*deploy.glob("tests/*.py"), *deploy.glob("slm_kube/*.py")]
    names = set[str]().union(*(_imported(path) for path in sources))
    found: set[str] = set()
    for name in names - sys.stdlib_module_names:
        spec = importlib.util.find_spec(name)
        if spec is None or spec.origin is None:
            continue
        origin = Path(spec.origin)
        if origin.is_relative_to(ROOT) and ".venv" not in origin.parts:
            found.add(origin.relative_to(ROOT).as_posix())
    assert "core/tests/large_documents.py" in found
    assert ci_jobs.affecting(sorted(found)) == sorted(found)


class _Repository:
    """A repository checked out at a merge of a branch into its base, as CI
    checks out a pull request."""

    def __init__(self, path: Path) -> None:
        git = shutil.which("git")
        if git is None:
            pytest.skip("needs git")
        self._git = git
        self.path = path
        self._commits = 0
        path.mkdir()
        self.git("init", "--quiet", "--initial-branch=main")

    def git(self, *arguments: str) -> None:
        subprocess.run(  # noqa: S603 - no shell
            [
                self._git,
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "-c",
                "commit.gpgsign=false",
                *arguments,
            ],
            cwd=self.path,
            check=True,
            capture_output=True,
        )

    def commit(self, *changed: str) -> None:
        """A commit that writes ``changed``, each time with other content."""
        self._commits += 1
        for name in changed:
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{name}\n{self._commits}\n", encoding="utf-8")
        self.git("add", "--all")
        self.git("commit", "--quiet", "--allow-empty", "--no-verify", "-m", "c")

    def merge(self) -> None:
        self.git("switch", "--quiet", "main")
        self.git("merge", "--quiet", "--no-ff", "--no-verify", "branch")


def _decide(
    directory: Path, event: str, output: Path, base: str | None = "main"
) -> str:
    """The script as the workflow's step runs it, and what it wrote."""
    output.write_text("", encoding="utf-8")
    env = {**os.environ, "EVENT": event, "GITHUB_OUTPUT": str(output)}
    env.pop("BASE", None)
    if base is not None:
        env["BASE"] = base
    subprocess.run(  # noqa: S603 - this repository's script
        [sys.executable, str(SCRIPT), "decide"],
        cwd=directory,
        check=True,
        env=env,
    )
    return output.read_text(encoding="utf-8")


def _pull_request(path: Path, *changed: str) -> _Repository:
    repository = _Repository(path)
    repository.commit("deploy/a.yaml")
    repository.git("switch", "--quiet", "--create", "branch")
    repository.commit(*changed)
    repository.git("switch", "--quiet", "main")
    # The base moves on, with something the jobs depend on, which is not the
    # pull request's change.
    repository.commit("core/from-main.py")
    repository.merge()
    return repository


@pytest.mark.parametrize(
    ("event", "changed", "kind"),
    [
        ("pull_request", ["docs/a.md", "README.md"], "false"),
        ("pull_request", ["docs/a.md", "deploy/a.yaml"], "true"),
        # A name that git would quote.
        ("pull_request", ["deploy/é b.yaml"], "true"),
        ("pull_request", ["docs/é b.md"], "false"),
        # A pull request that changes nothing: nothing is known about it.
        ("pull_request", [], "true"),
        ("push", ["docs/a.md"], "true"),
        ("workflow_dispatch", ["docs/a.md"], "true"),
        ("", ["docs/a.md"], "true"),
    ],
)
def test_the_decision(
    tmp_path: Path, event: str, changed: list[str], kind: str
) -> None:
    repository = _pull_request(tmp_path / "repository", *changed)
    output = tmp_path / "output"
    assert _decide(repository.path, event, output) == f"kind={kind}\n"


@pytest.mark.parametrize("base", ["feat/1-lower-branch", "maintenance", "", None])
def test_a_pull_request_into_another_branch_runs(
    tmp_path: Path, base: str | None
) -> None:
    """A skip holds only against a base that has passed the tests on kind. A
    branch below this one may not have, and changing the base to main starts no
    new run."""
    repository = _pull_request(tmp_path / "repository", "docs/a.md")
    output = tmp_path / "output"
    decided = _decide(repository.path, "pull_request", output, base)
    assert decided == "kind=true\n"


def test_a_file_moved_out_of_a_dependency_counts(tmp_path: Path) -> None:
    repository = _Repository(tmp_path / "repository")
    repository.commit("deploy/a.yaml")
    repository.git("switch", "--quiet", "--create", "branch")
    (repository.path / "docs").mkdir()
    repository.git("mv", "deploy/a.yaml", "docs/a.yaml")
    repository.commit()
    repository.merge()
    output = tmp_path / "output"
    assert _decide(repository.path, "pull_request", output) == "kind=true\n"


def test_a_checkout_that_is_not_a_merge_runs(tmp_path: Path) -> None:
    """Its first parent would be the branch's last commit but one."""
    repository = _Repository(tmp_path / "repository")
    repository.commit("deploy/a.yaml")
    repository.commit("docs/a.md")
    output = tmp_path / "output"
    assert _decide(repository.path, "pull_request", output) == "kind=true\n"


def test_a_comparison_that_fails_runs(tmp_path: Path) -> None:
    empty = tmp_path / "not-a-repository"
    empty.mkdir()
    output = tmp_path / "output"
    assert _decide(empty, "pull_request", output) == "kind=true\n"


def _needs(
    kind: str | None = "false",
    decision: str = "success",
    kubernetes: str = "skipped",
    **others: str,
) -> dict[str, Any]:
    """``toJSON(needs)``, as ``ci-ok`` is given it."""
    outputs = {} if kind is None else {"kind": kind}
    return {
        "changes": {"result": decision, "outputs": outputs},
        "kubernetes": {"result": kubernetes, "outputs": {}},
        **{name: {"result": r, "outputs": {}} for name, r in others.items()},
    }


@pytest.mark.parametrize(
    ("needs", "passes"),
    [
        (_needs(python="success"), True),
        (_needs(kind="true", kubernetes="success"), True),
        (_needs(kind="false", kubernetes="success"), True),
        # Failed or cancelled, whatever the decision said.
        (_needs(kubernetes="failure"), False),
        (_needs(kubernetes="cancelled"), False),
        (_needs(kind="true", kubernetes="failure"), False),
        (_needs(kind="true", kubernetes="cancelled"), False),
        # Skipped without the decision saying so.
        (_needs(kind="true"), False),
        (_needs(kind=""), False),
        (_needs(kind=None), False),
        (_needs(decision="failure"), False),
        (_needs(decision="cancelled"), False),
        (_needs(decision="skipped"), False),
        # The decision failed and the jobs ran: the run still fails.
        (_needs(kind=None, decision="failure", kubernetes="success"), False),
        # No other job may be skipped.
        (_needs(python="skipped"), False),
        (_needs(python="failure"), False),
        (_needs(python="cancelled"), False),
        ({}, False),
    ],
)
def test_the_gate(needs: dict[str, Any], passes: bool) -> None:
    result = subprocess.run(  # noqa: S603 - this repository's script
        [sys.executable, str(SCRIPT), "gate"],
        check=False,
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "NEEDS": json.dumps(needs), "SKIPPABLE": "kubernetes"},
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


def test_the_workflow_takes_the_decision_from_the_script() -> None:
    job = _jobs()["changes"]
    assert "if" not in job
    assert job["outputs"] == {"kind": "${{ steps.decide.outputs.kind }}"}
    checkout, decide = job["steps"]
    # The merge commit and its parents, which the decision compares.
    assert checkout["with"]["fetch-depth"] == 2
    assert decide["id"] == "decide"
    assert decide["env"] == {
        "EVENT": "${{ github.event_name }}",
        "BASE": "${{ github.base_ref }}",
    }
    assert decide["run"] == "python3 scripts/ci_jobs.py decide"


def test_the_workflows_gate_stands_for_every_job() -> None:
    jobs = _jobs()
    gate = jobs["ci-ok"]
    assert gate["if"] == "always()"
    assert set(gate["needs"]) == set(jobs) - {"ci-ok"}
    _, checkout, require = gate["steps"]
    assert "actions/checkout" in checkout["uses"]
    assert require["run"] == "python3 scripts/ci_jobs.py gate"
    assert require["env"]["NEEDS"] == "${{ toJSON(needs) }}"

    skippable = require["env"]["SKIPPABLE"].split()
    conditional = {
        name
        for name, job in jobs.items()
        if "needs.changes.outputs" in str(job.get("if", ""))
    }
    assert set(skippable) == conditional
    assert "kubernetes" in conditional
    for name in conditional:
        assert jobs[name]["if"] == SKIP_CONDITION, name
        assert jobs[name]["needs"] == "changes", name


def test_a_failed_or_cancelled_job_fails_the_gate_without_the_script() -> None:
    """The script is the pull request's own copy, so the workflow fails such a
    run itself, before it checks anything out."""
    first, checkout, _ = _jobs()["ci-ok"]["steps"]
    assert "actions/checkout" in checkout["uses"]
    assert "uses" not in first
    assert first["if"] == (
        "${{ contains(needs.*.result, 'failure')"
        " || contains(needs.*.result, 'cancelled') }}"
    )
    assert first["run"].splitlines()[-1] == "exit 1"
    assert "scripts/" not in first["run"]
    assert "continue-on-error" not in first
