"""The gateway on kind (task 12.2 of ``plans/milestone-12-gateway.md``). Run with
``just kind-test``, after ``just kind-up``, ``just kind-secrets`` and ``just
kind-deploy``. Each test reaches the proxies through ``kubectl port-forward`` to
their Service, over TLS with the authority that ``just kind-secrets`` made.

``echo`` is a test pod that answers with what it received, after as long as it is
asked to wait: a short script run in the worker's image, so that no other image
is needed, behind a route and an ingress policy of its own that each test that
uses it adds, as the namespace denies all it does not name (C108).
"""

import json
import socket
import ssl
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from kind_jobs import drained, run_contract_suite
from kind_support import (
    IN,
    apply,
    get,
    is_ready,
    kubectl,
    pods,
    port_forward,
    scale,
    unfinished,
    wait_until,
)
from slm_kube import OVERLAYS, cluster, gateway, kind_secrets, manifests, registries
from slm_kube import tools as kube_tools

pytestmark = pytest.mark.kubernetes

CA = kind_secrets.DIRECTORY / kind_secrets.AUTHORITY
GATEWAY_NAMESPACE = f"--namespace={gateway.NAMESPACE}"
_OWNED = ",".join(
    f"{name}={value}"
    for name, value in gateway.PROXY_LABELS.items()
    if name.startswith("gateway.envoyproxy.io/")
)


@pytest.fixture(scope="module", autouse=True)
def one_of_each(scaled_by_hand: None) -> None:
    """One API, one engine and one worker, ready, as the contract suite needs."""
    for app in ("api", "engine", "worker"):
        scale(f"deployment/{app}", 1)


def _proxies() -> list[Any]:
    selector = f"--selector={_OWNED}"
    found = get("pods", GATEWAY_NAMESPACE, selector)["items"]
    return [p for p in found if "deletionTimestamp" not in p["metadata"]]


def _service() -> Any:
    [service] = get("services", GATEWAY_NAMESPACE, f"--selector={_OWNED}")["items"]
    return service


@contextmanager
def forwarded(port: int = 443) -> Generator[str]:
    """The ``https`` base URL of a port forwarded to the gateway."""
    name = f"service/{_service()['metadata']['name']}"
    with port_forward(name, port, namespace=gateway.NAMESPACE, scheme="https") as url:
        yield url


@contextmanager
def client() -> Generator[httpx.Client]:
    """A client of the gateway that trusts the authority alone."""
    trusted = ssl.create_default_context(cafile=CA)
    with (
        forwarded() as url,
        httpx.Client(base_url=url, verify=trusted, timeout=90) as made,
    ):
        yield made


def test_the_gateway_is_programmed_and_its_proxies_run_as_c104_says() -> None:
    conditions = get("gateway", gateway.NAME, IN)["status"]["conditions"]
    found = {c["type"]: c["status"] for c in conditions}
    assert found["Accepted"] == found["Programmed"] == "True"
    # Its TLS minimum is taken: Envoy's own is the same, so nothing else on kind
    # would show a rejected policy.
    policy = get("clienttrafficpolicy", gateway.NAME, IN)
    [ancestor] = policy["status"]["ancestors"]
    accepted = {c["type"]: c["status"] for c in ancestor["conditions"]}
    assert accepted["Accepted"] == "True", ancestor

    [proxy] = _proxies()
    assert is_ready(proxy)
    assert proxy["spec"]["nodeName"] == cluster.cpu_node()
    assert gateway.PROXY_LABELS.items() <= proxy["metadata"]["labels"].items()
    spec = proxy["spec"]
    containers = {c["name"] for c in spec["containers"]}
    assert containers == {"envoy", "shutdown-manager"}
    assert manifests.security_problems(spec) == []
    assert not [v for v in spec["volumes"] if "projected" in v]
    [status] = [s for s in proxy["status"]["containerStatuses"] if s["name"] == "envoy"]
    node = spec["nodeName"]
    inspected = registries.docker(
        "exec",
        node,
        "crictl",
        "inspect",
        status["containerID"].removeprefix("containerd://"),
    )
    runtime = json.loads(inspected)["info"]["runtimeSpec"]
    assert runtime["process"]["user"]["uid"] == 65532
    assert runtime["root"]["readonly"] is True

    # Its Service listens for TLS alone.
    assert [p["port"] for p in _service()["spec"]["ports"]] == [443]


def test_the_contract_suite_passes_through_the_gateway_over_tls() -> None:
    with forwarded() as url:
        began = time.monotonic()
        # HTTPX builds its TLS context from SSL_CERT_FILE.
        run_contract_suite(url, {"SSL_CERT_FILE": str(CA)})
    wait_until("the worker to finish the suite's jobs", drained, 600)
    print(f"the suite, and its jobs, took {time.monotonic() - began:.0f} s")
    assert unfinished() == (0, 0)


def test_the_health_paths_and_what_is_outside_v1_jobs_are_not_routed() -> None:
    with port_forward("service/api", 8080) as url:
        assert httpx.get(f"{url}/healthz").status_code == 200
    with client() as gate:
        for path in ("/healthz", "/readyz", "/metrics", "/v1", "/v1/jobsx", "/"):
            answer = gate.get(path)
            # The gateway's own 404 is empty; the API's carries a contract error.
            assert (answer.status_code, answer.content) == (404, b""), path
        routed = gate.get("/v1/jobs/no-such-job")
        assert routed.status_code == 404
        assert routed.json()["code"] == "job_not_found"


def test_a_plain_http_request_is_not_answered() -> None:
    with forwarded() as url:
        host, port = url.removeprefix("https://").split(":")
        received = b""
        with socket.create_connection((host, int(port)), timeout=30) as plain:
            plain.sendall(b"GET /v1/jobs/x HTTP/1.1\r\nHost: localhost\r\n\r\n")
            try:
                while chunk := plain.recv(4096):
                    received += chunk
            except ConnectionResetError:
                pass
    print(f"a plain-HTTP request was answered with {received!r}")
    assert b"HTTP/" not in received


# The route's timeout, where it acts (C132).

_ECHO = """
import json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class Echo(BaseHTTPRequestHandler):
    def answer(self):
        if self.headers.get("transfer-encoding"):
            self.send_error(411)
            return
        self.rfile.read(int(self.headers.get("content-length", 0)))
        query = parse_qs(urlsplit(self.path).query)
        time.sleep(float(query.get("wait", ["0"])[0]))
        body = json.dumps({"headers": dict(self.headers.items())}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = answer


ThreadingHTTPServer(("0.0.0.0", 8080), Echo).serve_forever()
"""
_ECHO_LABELS = {"app.kubernetes.io/name": "echo"}


def _named(kind: str, name: str, version: str, spec: object) -> dict[str, object]:
    return {
        "apiVersion": version,
        "kind": kind,
        "metadata": {"name": name, "namespace": "slm-ocr"},
        "spec": spec,
    }


def _echo_pod() -> dict[str, object]:
    worker = get("deployment", "worker", IN)["spec"]["template"]["spec"]
    [container] = worker["containers"]
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "echo", "namespace": "slm-ocr", "labels": _ECHO_LABELS},
        "spec": {
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "restartPolicy": "Never",
            "terminationGracePeriodSeconds": 1,
            "nodeSelector": {"slm-ocr.dev/pool": "cpu"},
            "containers": [
                {
                    "name": "echo",
                    "image": container["image"],
                    "imagePullPolicy": "Never",
                    "command": ["python", "-c", _ECHO],
                    "readinessProbe": {"tcpSocket": {"port": 8080}},
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 10001,
                        "runAsGroup": 10001,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                        "readOnlyRootFilesystem": True,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                }
            ],
        },
    }


def _route(name: str, prefix: str, timeouts: object | None) -> dict[str, object]:
    rule: dict[str, object] = {
        "matches": [{"path": {"type": "PathPrefix", "value": prefix}}],
        "backendRefs": [{"name": "echo", "port": 8080}],
    }
    if timeouts is not None:
        rule["timeouts"] = timeouts
    return _named(
        "HTTPRoute",
        name,
        "gateway.networking.k8s.io/v1",
        {"parentRefs": [{"name": gateway.NAME}], "rules": [rule]},
    )


def _admit_the_proxies() -> dict[str, object]:
    proxies: dict[str, object] = {
        "namespaceSelector": {
            "matchLabels": {"kubernetes.io/metadata.name": gateway.NAMESPACE}
        },
        "podSelector": {"matchLabels": gateway.PROXY_LABELS},
    }
    return _named(
        "NetworkPolicy",
        "echo-from-the-gateway",
        "networking.k8s.io/v1",
        {
            "podSelector": {"matchLabels": _ECHO_LABELS},
            "policyTypes": ["Ingress"],
            "ingress": [{"from": [proxies], "ports": [{"port": 8080}]}],
        },
    )


def _delete(*what: str) -> None:
    kubectl("delete", *what, IN, "--ignore-not-found", "--wait", "--timeout=120s")


@pytest.fixture(scope="module")
def echo(one_of_each: None) -> Iterator[None]:
    """The echo pod behind a route of its own, with the ``/v1/jobs`` route's
    timeouts, and behind one that sets none; both admitted to it."""
    rendered = manifests.render(OVERLAYS / "kind", str(kube_tools.kubectl()))
    [rule] = rendered.one("HTTPRoute", "api")["spec"]["rules"]
    service = _named(
        "Service",
        "echo",
        "v1",
        {"selector": _ECHO_LABELS, "ports": [{"port": 8080}]},
    )
    try:
        apply(_echo_pod())
        apply(service)
        apply(_admit_the_proxies())
        apply(_route("echo", "/echo", rule["timeouts"]))
        apply(_route("echo-untimed", "/untimed", None))
        kubectl("wait", "pod/echo", IN, "--for=condition=Ready", "--timeout=180s")
        yield
    finally:
        _delete("httproute", "echo", "echo-untimed")
        _delete("networkpolicy", "echo-from-the-gateway")
        _delete("service", "echo")
        _delete("pod", "echo")


def _ready_to_answer(gate: httpx.Client, path: str) -> None:
    """Until the proxies have the route and reach the pod."""

    def answered() -> bool | None:
        return True if gate.get(path).status_code == 200 else None

    wait_until(f"the gateway to route {path}", answered, 120)


def _passes_a_late_answer(gate: httpx.Client) -> None:
    began = time.monotonic()
    answer = gate.post("/echo?wait=20", content=b"a small document")
    taken = time.monotonic() - began
    print(f"answered {answer.status_code} after {taken:.1f} s")
    assert answer.status_code == 200, answer.text
    assert taken >= 20


def test_an_answer_20_s_after_the_last_byte_is_passed_through(echo: None) -> None:
    with client() as gate:
        _ready_to_answer(gate, "/echo")
        _passes_a_late_answer(gate)
        # Without a timeout of its own, Envoy's default of 15 s applies.
        _ready_to_answer(gate, "/untimed")
        began = time.monotonic()
        cut = gate.post("/untimed?wait=20", content=b"a small document")
        taken = time.monotonic() - began
        print(f"with no timeout set, answered {cut.status_code} after {taken:.1f} s")
        assert cut.status_code == 504
        assert taken < 20


@pytest.fixture
def without_policies(echo: None) -> Iterator[None]:
    """The namespace as it was before 9.7's policies: a policy that allows
    everything, which adds up with them, and no policy of the test's own. The
    stack's own stay, so that a later test sees them made before the workloads."""
    anything: dict[str, object] = {}
    everything = _named(
        "NetworkPolicy",
        "allow-everything",
        "networking.k8s.io/v1",
        {
            "podSelector": {},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [anything],
            "egress": [anything],
        },
    )
    try:
        apply(everything)
        _delete("networkpolicy", "echo-from-the-gateway")
        yield
    finally:
        _delete("networkpolicy", "allow-everything")
        apply(_admit_the_proxies())


def test_a_late_answer_is_passed_through_without_the_policies_too(
    without_policies: None,
) -> None:
    with client() as gate:
        _ready_to_answer(gate, "/echo")
        _passes_a_late_answer(gate)


# What the gateway takes.


def _containers(selector: str) -> dict[str, tuple[str, Any]]:
    """The node and status of each running container of the gateway's pods that
    ``selector`` matches, by its name."""
    return {
        status["name"]: (running["spec"]["nodeName"], status)
        for running in get("pods", GATEWAY_NAMESPACE, selector)["items"]
        for status in running["status"]["containerStatuses"]
    }


def _memory(node: str, status: Any) -> float:
    """The working set, in MiB, of the running container of ``status``, as the
    node's runtime counts it."""
    said = registries.docker(
        "exec",
        node,
        "crictl",
        "stats",
        "--output",
        "json",
        "--id",
        status["containerID"].removeprefix("containerd://"),
    )
    [stat] = json.loads(said)["stats"]
    return int(stat["memory"]["workingSetBytes"]["value"]) / 1024**2


def test_the_memory_of_the_gateway_is_recorded() -> None:
    controller = _containers("--selector=control-plane=envoy-gateway")
    proxy = _containers(f"--selector={_OWNED}")
    taken = {
        name: _memory(node, status)
        for name, (node, status) in {**controller, **proxy}.items()
    }
    for name, (_, status) in {**controller, **proxy}.items():
        print(f"{name}: {taken[name]:.0f} MiB, restarts {status['restartCount']}")
    # Their limits on kind.
    assert taken["envoy-gateway"] < 1024
    assert taken["envoy"] < 512
    # The proxy has not restarted. The controller's count is only printed: it
    # restarts when the API server is too slow to renew its leader lease.
    assert [status["restartCount"] for _, status in proxy.values()] == [0, 0]
    # The stack's pods are as they were.
    assert [len(pods(app)) for app in ("api", "engine", "worker")] == [1, 1, 1]
