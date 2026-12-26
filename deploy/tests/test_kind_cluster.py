"""The cluster that ``just kind-up`` makes: its platform, the fake GPUs and the
images from the local registry. Run with ``just kind-test``, after
``just kind-up`` and ``just kind-deploy``."""

from collections.abc import Iterator
from typing import Any

import pytest

from kind_support import (
    apply,
    delete_pod,
    get,
    kubectl,
    pod,
    read_pod,
    scale,
    wait_until,
)
from slm_kube import NAMESPACE, cluster, manifests, registries

pytestmark = pytest.mark.kubernetes


@pytest.fixture(scope="module", autouse=True)
def one_engine(scaled_by_hand: None) -> None:
    """An engine running, which KEDA would leave at none on an idle cluster."""
    scale("deployment/engine", 1)


def _conditions(object_: Any) -> dict[str, str]:
    return {c["type"]: c["status"] for c in object_["status"].get("conditions", [])}


def test_keda_the_prometheus_operator_and_envoy_gateway_are_ready() -> None:
    for namespace in ("keda", "monitoring", "envoy-gateway-system"):
        deployments = get("deployments", "--namespace", namespace)["items"]
        assert deployments
        for deployment in deployments:
            assert _conditions(deployment)["Available"] == "True", deployment
    prometheus = get("prometheus", "slm-ocr", "--namespace", "monitoring")
    assert _conditions(prometheus)["Available"] == "True"


def test_every_kubelet_kills_only_the_process_over_its_limit() -> None:
    nodes = cluster.nodes()
    assert len(nodes) == 3
    for node in nodes:
        config = registries.docker("exec", node, "cat", "/var/lib/kubelet/config.yaml")
        assert "singleProcessOOMKill: true" in config, node


def test_the_gpu_node_advertises_its_gpus_and_is_tainted() -> None:
    node = get("node", cluster.gpu_node())
    assert node["status"]["allocatable"]["nvidia.com/gpu"] == "2"
    assert {
        "key": "nvidia.com/gpu",
        "value": "present",
        "effect": "NoSchedule",
    } in node["spec"]["taints"]


@pytest.fixture
def scratch() -> Iterator[list[str]]:
    """Pods the test makes, deleted after it."""
    names: list[str] = []
    try:
        yield names
    finally:
        for name in names:
            delete_pod(name)


def _condition(name: str, kind: str) -> dict[str, str] | None:
    conditions = read_pod(name)["status"].get("conditions", [])
    return next((c for c in conditions if c["type"] == kind), None)


def test_a_pod_without_the_toleration_is_not_placed_on_the_gpu_node(
    scratch: list[str],
) -> None:
    scratch.append("untolerated")
    apply(pod("untolerated", nodeSelector={"slm-ocr.dev/pool": "gpu"}))
    condition = wait_until(
        "the scheduler's verdict",
        lambda: _condition("untolerated", "PodScheduled"),
    )
    assert condition["status"] == "False"
    assert "untolerated taint" in condition["message"]


def test_a_pod_that_tolerates_the_taint_is_given_a_gpu(scratch: list[str]) -> None:
    scratch.append("tolerated")
    spec = pod(
        "tolerated",
        nodeSelector={"slm-ocr.dev/pool": "gpu"},
        tolerations=[{"key": "nvidia.com/gpu", "operator": "Exists"}],
    )
    spec["spec"]["containers"][0]["resources"] = {  # type: ignore[index]
        "limits": {"nvidia.com/gpu": "1"}
    }
    apply(spec)
    kubectl(
        "wait",
        "pod/tolerated",
        "--namespace",
        NAMESPACE,
        "--for=condition=Ready",
        "--timeout=180s",
    )
    assert read_pod("tolerated")["spec"]["nodeName"] == cluster.gpu_node()


def test_the_registry_holds_every_third_party_image_by_its_digest() -> None:
    images = cluster.third_party_images()
    assert {image.upstream for image in images} == set(registries.UPSTREAMS)
    assert [image.source for image in images if not registries.holds(image)] == []


def test_every_running_pod_runs_the_digest_its_manifest_names() -> None:
    checked: set[str] = set()
    for running in get("pods", "--all-namespaces")["items"]:
        namespace = running["metadata"]["namespace"]
        if running["status"]["phase"] != "Running":
            continue
        spec, status = running["spec"], running["status"]
        statuses = {
            s["name"]: s
            for s in [
                *status.get("initContainerStatuses", []),
                *status.get("containerStatuses", []),
            ]
        }
        for container in [*spec.get("initContainers", []), *spec["containers"]]:
            image, _, digest = container["image"].partition("@")
            if not digest:
                # kind's own pods, whose images are in its node image, and the
                # project's, loaded into the cluster and never pulled.
                if image.partition(":")[0] in manifests.PROJECT_IMAGES:
                    assert container["imagePullPolicy"] == "Never", image
                else:
                    assert namespace in ("kube-system", "local-path-storage"), image
                continue
            found = statuses[container["name"]]["imageID"]
            assert found.endswith(f"@{digest}"), (namespace, image, found)
            checked.add(container["name"])
    # The job store, the engine, KEDA's three, the operator, Prometheus and its
    # reloaders, Grafana, and the gateway's controller and proxies.
    assert {
        "valkey",
        "engine",
        "keda-operator",
        "keda-metrics-apiserver",
        "keda-admission-webhooks",
        "prometheus-operator",
        "prometheus",
        "config-reloader",
        "init-config-reloader",
        "grafana",
        "envoy-gateway",
        "envoy",
        "shutdown-manager",
    } <= checked


def _waiting(name: str) -> str | None:
    for status in read_pod(name)["status"].get("containerStatuses", []):
        waiting = status["state"].get("waiting", {})
        if waiting.get("reason") in ("ErrImagePull", "ImagePullBackOff"):
            return str(waiting.get("message", waiting["reason"]))
    return None


# Public images that the local registry does not hold: one of each mirrored
# upstream, and one of each of two registries that are not mirrored.
@pytest.mark.parametrize(
    ("name", "image"),
    [
        ("absent-docker", "docker.io/valkey/valkey:9.2.1"),
        ("absent-ghcr", "ghcr.io/kedacore/keda:2.20.0"),
        ("absent-quay", "quay.io/prometheus/prometheus:v3.16.0"),
        ("absent-k8s", "registry.k8s.io/pause:3.8"),
        ("absent-ecr", "public.ecr.aws/docker/library/busybox:1.36.1"),
    ],
)
def test_an_image_the_registry_does_not_hold_is_pulled_from_nowhere(
    scratch: list[str], name: str, image: str
) -> None:
    upstream, _, reference = image.partition("/")
    repository, _, tag = reference.rpartition(":")
    scratch.append(name)
    apply(pod(name, image))
    message = wait_until(f"{image} to fail", lambda: _waiting(name))
    assert "not found" in message or "Back-off" in message
    # The node's containerd asked a local registry in the upstream's place, and
    # was answered 404.
    asked = registries.container(registries.mirror(upstream))
    log = registries.docker("logs", "--tail", "500", asked)
    request = f'"HEAD /v2/{repository}/manifests/{tag}?ns={upstream} HTTP/1.1" 404 '
    assert request in log
