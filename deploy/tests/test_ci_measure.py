"""When CI's ``kubernetes-measure`` job measures the job store: on demand, or
when the job store's configuration or the code that measures it changed. A job of
its own, so that its minutes are not the tests'."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIGURATION = "deploy/kubernetes/base/valkey.conf"


def _jobs() -> dict[str, Any]:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]


def _steps() -> list[dict[str, Any]]:
    return _jobs()["kubernetes-measure"]["steps"]


def _decision() -> dict[str, Any]:
    [step] = [s for s in _steps() if s.get("id") == "measure"]
    return step


def test_the_measurements_wait_for_the_decision() -> None:
    [step] = [s for s in _steps() if s.get("run") == "just kind-measure"]
    assert step["if"] == "steps.measure.outputs.run == 'true'"
    # And so does everything the job would do for it: with nothing to measure it
    # ends after the decision.
    after = _steps()[_steps().index(_decision()) + 1 :]
    assert after
    for later in after:
        assert "steps.measure.outputs.run == 'true'" in later["if"], later
    [checkout] = [s for s in _steps() if "actions/checkout" in s.get("uses", "")]
    # The first parent, which the decision compares with.
    assert checkout["with"]["fetch-depth"] == 2


def test_the_job_is_required_and_the_tests_job_does_not_measure() -> None:
    jobs = _jobs()
    assert "kubernetes-measure" in jobs["ci-ok"]["needs"]
    # ci-ok fails a skipped job, so this one has no condition of its own.
    assert "if" not in jobs["kubernetes-measure"]
    runs = [s.get("run") for s in jobs["kubernetes"]["steps"]]
    assert "just kind-test" in runs
    assert "just kind-measure" not in runs


def test_the_watched_files_are_the_configuration_and_the_measurement() -> None:
    watched = _decision()["env"]["MEASURED"].split()
    assert [path for path in watched if not (ROOT / path).exists()] == []
    assert {
        CONFIGURATION,
        # A policy can keep the benchmark from the job store.
        "deploy/kubernetes/base/network-policies",
        "deploy/kubernetes/base/valkey.yaml",
        "deploy/kubernetes/overlays/kind/size.conf",
        "deploy/kubernetes/overlays/kind/valkey-size.yaml",
        "deploy/slm_kube/measure.py",
        "deploy/slm_kube/scaling.py",
    } <= set(watched)


@pytest.mark.parametrize(
    ("event", "changed", "measures"),
    [
        ("pull_request", "README.md", False),
        ("pull_request", CONFIGURATION, True),
        ("push", "deploy/slm_kube/measure.py", True),
        ("push", "docs/kubernetes.md", False),
        ("workflow_dispatch", "README.md", True),
    ],
)
def test_the_decision(tmp_path: Path, event: str, changed: str, measures: bool) -> None:
    """The step's own script, in a repository whose last commit changed one
    file."""
    bash, git = shutil.which("bash"), shutil.which("git")
    if bash is None or git is None:
        pytest.skip("needs bash and git")
    repository, output = tmp_path / "repository", tmp_path / "output"
    repository.mkdir()
    output.touch()

    def run(*arguments: str) -> None:
        subprocess.run(  # noqa: S603 - no shell
            [git, "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
            cwd=repository,
            check=True,
            capture_output=True,
        )

    run("init", "--quiet")
    run("commit", "--quiet", "--allow-empty", "--no-verify", "--message=base")
    path = repository / changed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed\n", encoding="utf-8")
    run("add", "--all")
    run("commit", "--quiet", "--no-verify", "--message=change")
    step = _decision()
    subprocess.run(  # noqa: S603 - the workflow's own script
        [bash, "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=repository,
        check=True,
        env={
            **os.environ,
            "EVENT": event,
            "MEASURED": step["env"]["MEASURED"],
            "GITHUB_OUTPUT": str(output),
        },
    )
    assert output.read_text(encoding="utf-8") == ("run=true\n" if measures else "")


def test_the_tests_jobs_two_shards_divide_the_tests_on_kind_between_them() -> None:
    job = _jobs()["kubernetes"]
    shards = {s["shard"]: s["select"] for s in job["strategy"]["matrix"]["include"]}
    scaling = shards["scaling"]
    # The one is all that the other is not, so that no test falls between them,
    # and a new module's tests run in the first; but the gateway's are in
    # neither, having a job of their own.
    assert shards == {
        "workloads": f"not ({scaling}) and not test_kind_gateway",
        "scaling": scaling,
    }
    for module in scaling.split(" or "):
        assert (ROOT / "deploy" / "tests" / f"{module}.py").is_file(), module
    # Each shard reports though the other fails.
    assert job["strategy"]["fail-fast"] is False
    assert job["env"]["PYTEST_ADDOPTS"].endswith(' -k "${{ matrix.select }}"')
