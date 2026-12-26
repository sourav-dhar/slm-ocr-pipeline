"""The gateway in front of the API as ``kubectl kustomize`` renders it (C131,
C132 and C135 of ``plans/milestone-12-gateway.md``), and Envoy Gateway's install
on kind. No cluster: CI's Python job runs these."""

import copy
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from kind_jobs import run_contract_suite
from render_support import require_kubectl
from slm_kube import PLATFORM, gateway, manifests, pins, tools
from slm_kube.manifests import Manifests

ROOT = Path(__file__).resolve().parents[2]
OVERLAYS = ("kind", "production")
ROUTE_KINDS = ("HTTPRoute", "GRPCRoute", "TCPRoute", "TLSRoute", "UDPRoute")


@pytest.fixture(params=OVERLAYS)
def overlay(
    request: pytest.FixtureRequest, rendered: dict[str, Manifests]
) -> Manifests:
    return rendered[request.param]


def _of_kind(objects: Manifests, kind: str) -> list[dict[str, Any]]:
    return [o for o in objects.objects if o["kind"] == kind]


# The gateway.


def test_there_is_one_gateway_of_the_class_slm_ocr(overlay: Manifests) -> None:
    [class_] = _of_kind(overlay, "GatewayClass")
    assert class_["metadata"]["name"] == "slm-ocr"
    assert class_["spec"]["controllerName"] == (
        "gateway.envoyproxy.io/gatewayclass-controller"
    )
    [found] = _of_kind(overlay, "Gateway")
    assert found["metadata"]["name"] == "slm-ocr"
    assert found["spec"]["gatewayClassName"] == "slm-ocr"


def test_every_listener_serves_tls(overlay: Manifests) -> None:
    [listener] = overlay.one("Gateway", "slm-ocr")["spec"]["listeners"]
    assert listener["port"] == 443
    assert gateway.listeners_without_tls(overlay) == []
    assert listener["tls"]["certificateRefs"] == [
        {"kind": "Secret", "name": "gateway-tls"}
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"protocol": "HTTP"},
        {"tls": {"mode": "Passthrough"}},
        {"tls": {"mode": "Terminate", "certificateRefs": []}},
    ],
    ids=["plain-http", "passthrough", "no-certificate"],
)
def test_the_listener_check_fails_a_listener_that_does_not_end_tls(
    rendered: dict[str, Manifests], change: dict[str, object]
) -> None:
    broken = copy.deepcopy(rendered["kind"])
    [listener] = broken.one("Gateway", "slm-ocr")["spec"]["listeners"]
    listener.update(change)
    assert gateway.listeners_without_tls(broken) == ["slm-ocr/https"]


def test_the_listener_asks_for_tls_1_2_at_least(overlay: Manifests) -> None:
    [policy] = _of_kind(overlay, "ClientTrafficPolicy")
    assert policy["spec"]["targetRefs"] == [
        {
            "group": "gateway.networking.k8s.io",
            "kind": "Gateway",
            "name": "slm-ocr",
        }
    ]
    assert policy["spec"]["tls"]["minVersion"] == "1.2"


def test_only_v1_jobs_is_routed_to_the_api(overlay: Manifests) -> None:
    routes = [o for o in overlay.objects if o["kind"] in ROUTE_KINDS]
    [route] = routes
    assert route["kind"] == "HTTPRoute"
    assert route["spec"]["parentRefs"] == [{"name": "slm-ocr"}]
    [rule] = route["spec"]["rules"]
    assert rule["matches"] == [{"path": {"type": "PathPrefix", "value": "/v1/jobs"}}]
    assert rule["backendRefs"] == [{"name": "api", "port": 8080}]


# The route's timeout (C132).


def test_the_routes_timeout_is_above_the_apis_time_after_the_last_byte(
    overlay: Manifests,
) -> None:
    # C132's figure, 55 s: 10 s for a turn, 5 s for a connection, 10 s for the
    # check and 30 s for one of the job store's answers (docs/kubernetes.md says
    # what it leaves out).
    assert gateway.api_time_after_the_last_byte(overlay) == 55
    assert gateway.route_timeout(overlay) == 90
    assert gateway.route_timeout_problem(overlay) is None


@pytest.mark.parametrize("timeout", ["55s", "15s", "0s"])
def test_the_timeout_check_fails_a_route_not_above_it(
    rendered: dict[str, Manifests], timeout: str
) -> None:
    broken = copy.deepcopy(rendered["kind"])
    [rule] = broken.one("HTTPRoute", "api")["spec"]["rules"]
    rule["timeouts"]["request"] = timeout
    assert gateway.route_timeout_problem(broken)


def test_the_timeout_check_reads_the_overlays_settings(
    rendered: dict[str, Manifests],
) -> None:
    changed = copy.deepcopy(rendered["kind"])
    changed.one("ConfigMap", "api-config")["data"] |= {"API_CHECK_TIMEOUT": "60"}
    assert gateway.api_time_after_the_last_byte(changed) == 105
    assert gateway.route_timeout_problem(changed)


def test_the_defaults_it_reads_are_those_of_the_apis_code() -> None:
    assert gateway.api_defaults() == {
        "API_SUBMISSION_WAIT": 10,
        "API_REDIS_POOL_TIMEOUT": 5,
        "API_CHECK_TIMEOUT": 10,
    }
    assert gateway.job_store_response_timeout() == 30


# The proxies (C131).


def _proxy(overlay: Manifests) -> dict[str, Any]:
    return overlay.one("EnvoyProxy", "slm-ocr")["spec"]["provider"]["kubernetes"]


def test_the_gateway_names_its_proxies_settings(overlay: Manifests) -> None:
    spec = overlay.one("Gateway", "slm-ocr")["spec"]
    assert spec["infrastructure"]["parametersRef"] == {
        "group": "gateway.envoyproxy.io",
        "kind": "EnvoyProxy",
        "name": "slm-ocr",
    }


@pytest.mark.parametrize(
    ("name", "replicas", "service"),
    # Production's is ClusterIP until 12.3 asks a key, then LoadBalancer.
    [("kind", 1, "ClusterIP"), ("production", 2, "ClusterIP")],
)
def test_the_proxies_have_the_overlays_replicas_and_service(
    rendered: dict[str, Manifests], name: str, replicas: int, service: str
) -> None:
    proxy = _proxy(rendered[name])
    assert proxy["envoyDeployment"]["replicas"] == replicas
    assert proxy["envoyService"]["type"] == service


def test_the_proxies_run_the_pinned_image_on_the_cpu_pool(
    overlay: Manifests,
) -> None:
    deployment = _proxy(overlay)["envoyDeployment"]
    assert deployment["pod"]["nodeSelector"] == {"slm-ocr.dev/pool": "cpu"}
    assert deployment["container"]["image"] == (
        "docker.io/envoyproxy/envoy:distroless-v1.40.2@sha256:"
        "09ca6f2140a61ad8df11779a4a30d52b48433d444466328494f9188c9c35eded"
    )


def test_the_proxies_containers_have_a_read_only_root(overlay: Manifests) -> None:
    # The rest of C104 is what Envoy Gateway sets by default, which the tests on
    # kind read from the running pods.
    deployment = _proxy(overlay)["envoyDeployment"]
    assert deployment["container"]["securityContext"] == {
        "readOnlyRootFilesystem": True
    }


def test_every_image_of_the_gateway_is_pinned(overlay: Manifests) -> None:
    assert gateway.images(overlay)
    assert [
        problem
        for image in gateway.images(overlay)
        if (problem := manifests.image_problem({"image": image}))
    ] == []


# Envoy Gateway's install on kind.


@pytest.fixture(scope="module")
def installed() -> Manifests:
    require_kubectl()
    tools.fetch(
        pins.ENVOY_GATEWAY.url,
        pins.ENVOY_GATEWAY.sha256,
        PLATFORM / pins.ENVOY_GATEWAY.path,
    )
    return manifests.render(PLATFORM / "envoy-gateway")


def _config(installed: Manifests) -> dict[str, Any]:
    text = installed.one("ConfigMap", "envoy-gateway-config")["data"]
    return yaml.safe_load(text["envoy-gateway.yaml"])


def test_every_image_of_the_install_is_pinned(installed: Manifests) -> None:
    images = gateway.images(installed)
    # The controller, its certificate job and the proxies' shutdown manager.
    assert len(images) == 3
    assert set(images) == {
        "envoyproxy/gateway:v1.10.1@sha256:"
        "2a44052a88f02ae07e693543b19f88a8b800e6487433b9ec63d3eefff05cf9fd"
    }


def test_the_installs_configuration_names_no_rate_limit_image(
    installed: Manifests,
) -> None:
    config = _config(installed)
    assert "rateLimitDeployment" not in config["provider"]["kubernetes"]
    text = yaml.safe_dump(installed.objects)
    assert "envoyproxy/ratelimit" not in text
    # What else the publisher sets is kept.
    assert config["gateway"]["controllerName"] == (
        "gateway.envoyproxy.io/gatewayclass-controller"
    )


def test_notice_names_both_images_by_digest(
    installed: Manifests, rendered: dict[str, Manifests]
) -> None:
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    images = set(gateway.images(installed)) | set(gateway.images(rendered["kind"]))
    assert len(images) == 2
    for image in images:
        name, _, digest = image.partition("@")
        assert digest in notice, image
        assert name.removeprefix("docker.io/").partition(":")[0] in notice, image


def test_the_install_manifest_is_pinned_by_version_and_checksum() -> None:
    assert pins.ENVOY_GATEWAY.url.endswith("/v1.10.1/install.yaml")
    assert re.fullmatch("[0-9a-f]{64}", pins.ENVOY_GATEWAY.sha256)
    assert pins.ENVOY_GATEWAY.sha256.startswith("fee298f4")
    assert pins.ENVOY_GATEWAY in pins.MANIFESTS


# CI: the gateway's tests on kind run in a job of their own, beside `kubernetes`,
# which ran past milestone 12's 25 minutes with them ("What it costs").


def _jobs() -> dict[str, Any]:
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"]


def _selections() -> dict[str, str]:
    """What ``-k`` each run of ``just kind-test`` in CI is given, by its job, or
    by its job and shard."""
    found: dict[str, str] = {}
    for name, job in _jobs().items():
        if "just kind-test" not in [step.get("run") for step in job["steps"]]:
            continue
        given = job["env"]["PYTEST_ADDOPTS"].partition(" -k ")[2]
        if shards := job.get("strategy", {}).get("matrix", {}).get("include"):
            assert given == '"${{ matrix.select }}"', name
            found |= {f"{name} ({s['shard']})": s["select"] for s in shards}
        else:
            found[name] = given
    return found


def test_each_kind_job_runs_its_own_tests() -> None:
    assert _selections() == {
        "kubernetes (workloads)": (
            "not (test_kind_scaling or test_kind_monitoring) and not test_kind_gateway"
        ),
        "kubernetes (scaling)": "test_kind_scaling or test_kind_monitoring",
        "kubernetes-gateway": "test_kind_gateway",
    }


def test_ci_ok_needs_every_kind_job() -> None:
    needed = set(_jobs()["ci-ok"]["needs"])
    assert {"kubernetes", "kubernetes-gateway", "kubernetes-measure"} <= needed


def test_a_jobs_selection_of_tests_does_not_reach_the_contract_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The suite runs in a pytest of its own, which would read the job's
    ``PYTEST_ADDOPTS`` and, with its ``-k``, run none of its tests."""
    given: dict[str, str] = {}

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        given.update(options["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_kind_gateway")
    monkeypatch.setattr(subprocess, "run", run)
    run_contract_suite("http://target.invalid", {"SSL_CERT_FILE": "ca.crt"})
    assert "PYTEST_ADDOPTS" not in given
    assert given["SSL_CERT_FILE"] == "ca.crt"


@pytest.mark.parametrize(
    ("required", "outcome"),
    [("1", pytest.fail.Exception), ("", pytest.skip.Exception)],
    ids=["required", "not-required"],
)
def test_without_kubectl_a_render_test_fails_where_it_is_required(
    monkeypatch: pytest.MonkeyPatch, required: str, outcome: type[BaseException]
) -> None:
    monkeypatch.setattr(tools, "find_kubectl", lambda: None)
    monkeypatch.setenv("SLM_OCR_REQUIRE_KUBECTL", required)
    with pytest.raises(outcome):
        require_kubectl()
