"""The overlays rendered once, and the kind cluster for the tests marked
``kubernetes``.

The render tests need ``kubectl``; without it they are skipped, or fail with
``SLM_OCR_REQUIRE_KUBECTL=1``, as in CI. The tests on kind change the cluster's
job store, so they run only when asked for, with ``SLM_OCR_REQUIRE_KIND=1``
(``just kind-test``), and then fail rather than skip.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from kind_support import restart_counts
from render_support import require_kubectl
from slm_kube import kind_secrets, manifests, project_images, scaling
from slm_kube.manifests import Manifests

OVERLAYS = Path(__file__).resolve().parents[1] / "kubernetes" / "overlays"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if os.environ.get("SLM_OCR_REQUIRE_KIND") == "1":
        return
    skip = pytest.mark.skip(
        reason="changes the kind cluster's job store; run with just kind-test"
    )
    for item in items:
        if item.get_closest_marker("kubernetes"):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def restarts_seen() -> dict[str, int]:
    return {}


@pytest.fixture(autouse=True)
def no_container_restarted(
    request: pytest.FixtureRequest, restarts_seen: dict[str, int]
) -> Iterator[None]:
    """On kind, no container in the namespace has restarted: the job can still
    succeed after a restart, so nothing else would show it. Checked after every
    test, the last one being the end of the run, so that a restart is seen before
    a later test replaces its pod; the test that first sees it fails."""
    yield
    if not request.node.get_closest_marker("kubernetes"):
        return
    counts = restart_counts()
    print("restarts:", ", ".join(f"{name} {n}" for name, n in sorted(counts.items())))
    new = {name: n for name, n in counts.items() if n > restarts_seen.get(name, 0)}
    restarts_seen.update(new)
    assert not new, f"containers restarted: {new}"


@pytest.fixture(scope="module")
def scaled_by_hand() -> Iterator[None]:
    """KEDA's scaling paused while a module that sets the replicas itself runs."""
    with scaling.paused():
        yield


@pytest.fixture(scope="session")
def rendered() -> dict[str, Manifests]:
    """Both overlays, after writing the kind overlay's ignored files with the
    code that ``just kind-secrets`` and ``just kind-deploy`` run. A tag that
    ``just kind-deploy`` wrote is kept, so that the cluster's stays."""
    require_kubectl()
    kind_secrets.write(OVERLAYS / "kind" / "secrets")
    if not (project_images.DIRECTORY / "kustomization.yaml").is_file():
        project_images.write_tag("0123abc45678")
    return {name: manifests.render(OVERLAYS / name) for name in ("kind", "production")}
