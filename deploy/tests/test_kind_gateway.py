"""The gateway on kind (tasks 12.2 and 12.3 of ``plans/milestone-12-gateway.md``).
Run with
``just kind-test``, after ``just kind-up``, ``just kind-secrets`` and ``just
kind-deploy``. Each test reaches the proxies through ``kubectl port-forward`` to
their Service, over TLS with the authority that ``just kind-secrets`` made, and
with an API key that it wrote too. The tests that add keys to the Secret take
them out again.

``echo`` is a test pod that answers with what it received, after as long as it is
asked to wait: a short script run in the worker's image, so that no other image
is needed, behind a route and an ingress policy of its own that each test that
uses it adds, as the namespace denies all it does not name (C108).
"""

import base64
import json
import socket
import ssl
import subprocess
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from kind_jobs import drained, log_lines, one_pod, run_contract_suite, two_pages
from kind_support import (
    IN,
    apply,
    get,
    is_ready,
    kubectl,
    pods,
    port_forward,
    sampling,
    scale,
    unfinished,
    wait_until,
)
from slm_kube import (
    OVERLAYS,
    api_keys,
    cluster,
    gateway,
    kind_secrets,
    manifests,
    registries,
)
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


def _key(name: str = "contract") -> str:
    """The API key that ``just kind-secrets`` wrote for the client ``name``."""
    return kind_secrets.api_key(name)


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@contextmanager
def client(name: str | None = "contract") -> Generator[httpx.Client]:
    """A client of the gateway that trusts the authority alone and sends the key
    of the client ``name``, or none."""
    trusted = ssl.create_default_context(cafile=CA)
    with (
        forwarded() as url,
        httpx.Client(
            base_url=url,
            verify=trusted,
            timeout=90,
            headers=_bearer(_key(name)) if name else {},
        ) as made,
    ):
        yield made


# A job that is not there: 404 from the API means the gateway let the call by.
_NOWHERE = "/v1/jobs/no-such-job"


def _status(gate: httpx.Client, key: str | None) -> int:
    """The status of a call of a job that is not there, with ``key``; 0 for the
    gateway's own 404, which is empty, as of a route it has lost."""
    headers = _bearer(key) if key else {}
    answer = gate.get(_NOWHERE, headers=headers)
    if answer.status_code == 404 and not answer.content:
        return 0
    return answer.status_code


def _seconds_until(
    gate: httpx.Client,
    key: str,
    status: int,
    change: Callable[[], None] = lambda: None,
) -> float:
    """The seconds from ``change`` until the gateway answers a call with ``key``
    with ``status``."""
    began = time.monotonic()
    change()

    def answered() -> bool | None:
        return True if _status(gate, key) == status else None

    wait_until(f"the gateway to answer {status}", answered, 120, every=0.1)
    return time.monotonic() - began


@pytest.fixture(scope="module", autouse=True)
def keys_in_force(one_of_each: None) -> None:
    """The gateway asks for a key, and takes the contract client's."""
    with client(None) as gate:

        def in_force() -> bool | None:
            answers = _status(gate, None), _status(gate, _key())
            return True if answers == (401, 404) else None

        wait_until("the gateway to ask for a key and take one", in_force, 180)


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
        run_contract_suite(url, {"SSL_CERT_FILE": str(CA)}, key=_key())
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
        routed = gate.get(_NOWHERE)
        assert routed.status_code == 404
        assert routed.json()["code"] == "job_not_found"
    # What is not routed is not there with no key either.
    with client(None) as gate:
        assert gate.get("/healthz").status_code == 404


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
        body = json.dumps({"headers": self.headers.items()}).encode()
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


# API keys (C133).


def test_the_gateways_policy_is_accepted() -> None:
    [ancestor] = get("securitypolicy", gateway.NAME, IN)["status"]["ancestors"]
    conditions = {c["type"]: c["status"] for c in ancestor["conditions"]}
    assert conditions["Accepted"] == "True", ancestor


def _set_key(client_id: str, key: str | None) -> None:
    """Put the client's key in the Secret, or with ``None`` delete it. The patch
    goes to kubectl's standard input, so that no key is among its arguments."""
    patch = {"stringData": {client_id: key}} if key else {"data": {client_id: None}}
    kubectl(
        "patch",
        "secret",
        api_keys.SECRET,
        IN,
        "--type=merge",
        "--patch-file=/dev/stdin",
        stdin=json.dumps(patch),
    )


@pytest.fixture
def added() -> Iterator[list[str]]:
    """The client IDs a test adds to the Secret, which are deleted after it."""
    client_ids: list[str] = []
    yield client_ids
    for client_id in client_ids:
        _set_key(client_id, None)


def _api_requests() -> float:
    """The requests the API has counted (C105), but for the kubelet's probes of
    its health."""
    with port_forward(f"pod/{one_pod('api')}", 8082) as url:
        text = httpx.get(f"{url}/metrics", timeout=30).text
    return sum(
        float(line.rsplit(" ", 1)[1])
        for line in text.splitlines()
        if line.startswith("slm_ocr_api_request_seconds_count{")
        and 'operation="healthz"' not in line
        and 'operation="readyz"' not in line
    )


def _gateway_restarts() -> dict[str, int]:
    """How often the containers of each pod of the gateway, the proxies and the
    controller, have restarted."""
    return {
        p["metadata"]["name"]: _restarts(p)
        for p in get("pods", GATEWAY_NAMESPACE)["items"]
        if "deletionTimestamp" not in p["metadata"]
    }


def test_a_call_without_a_valid_key_is_401_and_never_reaches_the_api(
    added: list[str],
) -> None:
    deleted = api_keys.new_key()
    with client(None) as gate:
        added.append("deleted")
        _seconds_until(gate, deleted, 404, lambda: _set_key("deleted", deleted))
        _seconds_until(gate, deleted, 401, lambda: _set_key("deleted", None))
        contract = _key()
        calls: dict[str, dict[str, Any]] = {
            "no Authorization header": {},
            "a wrong key": {"headers": _bearer(api_keys.new_key())},
            "a key in a query parameter": {
                "params": {"api_key": contract, "Authorization": f"Bearer {contract}"}
            },
            "a key under another header": {"headers": {"X-API-Key": contract}},
            "a deleted key": {"headers": _bearer(deleted)},
        }
    restarts = _gateway_restarts()
    before = _api_requests()
    document = {"document": ("document", b"%PDF-1.7")}
    for what, sent in calls.items():
        # A port forward for each: kubectl ends one in which a connection fails,
        # and after a refused submission CI has found it gone at the next call.
        with client(None) as gate:
            read = gate.get(_NOWHERE, **sent)
            assert read.status_code == 401, what
            submitted = gate.post("/v1/jobs", files=document, **sent)
            assert submitted.status_code == 401, what
    assert _api_requests() == before
    # And the count does move for a call that the gateway lets by.
    with client(None) as gate:
        assert _status(gate, contract) == 404
    assert _api_requests() == before + 1
    # No proxy and no controller fell over on a refused upload.
    assert _gateway_restarts() == restarts


@pytest.mark.parametrize("name", ["contract", "mcp"])
def test_the_api_gets_the_clients_id_and_no_authorization_header(
    echo: None, name: str
) -> None:
    with client(name) as gate:
        _ready_to_answer(gate, "/echo")
        # A client cannot choose the ID it is counted by.
        answer = gate.get(
            "/echo",
            headers=[
                ("x-slm-ocr-client", "someone-else"),
                ("X-SLM-OCR-Client", "another"),
            ],
        )
    assert answer.status_code == 200, answer.text
    received = [(header.lower(), value) for header, value in answer.json()["headers"]]
    assert [value for header, value in received if header == "x-slm-ocr-client"] == [
        name
    ]
    assert "authorization" not in dict(received)
    assert _key(name) not in answer.text


def _pods_of_the_gateway_and_api() -> list[Any]:
    found = get("pods", GATEWAY_NAMESPACE)["items"]
    return [p for p in found if "deletionTimestamp" not in p["metadata"]] + pods("api")


def _restarts(found: Any) -> int:
    return sum(s["restartCount"] for s in found["status"].get("containerStatuses", []))


def _running_as() -> dict[str, tuple[str, int]]:
    """Each pod of the gateway's namespace and of the API, by name, with its UID
    and, for the proxies and the API, how often its containers have restarted.
    The controller restarts when the API server is too slow to renew its leader
    lease, which is nothing of the keys'."""
    return {
        p["metadata"]["name"]: (
            p["metadata"]["uid"],
            0
            if p["metadata"]["labels"].get("control-plane") == "envoy-gateway"
            else _restarts(p),
        )
        for p in _pods_of_the_gateway_and_api()
    }


def test_a_key_added_and_deleted_takes_effect_with_no_restart_and_no_gap(
    added: list[str],
) -> None:
    """A rotation: the client's new key under a new ID, then its old one deleted
    (C133). The key that stays is taken throughout each change."""
    before = _running_as()
    old, new = api_keys.new_key(), api_keys.new_key()
    added += ["rotating", "rotating.new"]
    with client(None) as gate, client(None) as beside:
        _seconds_until(gate, old, 404, lambda: _set_key("rotating", old))
        with sampling(lambda: _status(beside, old), every=0.05) as kept_old:
            accepted = _seconds_until(
                gate, new, 404, lambda: _set_key("rotating.new", new)
            )
        with sampling(lambda: _status(beside, new), every=0.05) as kept_new:
            refused = _seconds_until(gate, old, 401, lambda: _set_key("rotating", None))
    print(f"a key added was taken after {accepted:.2f} s")
    print(f"a key deleted was refused after {refused:.2f} s")
    print(f"meanwhile the other key: {len(kept_old)} and {len(kept_new)} calls")
    assert set(kept_old) == set(kept_new) == {404}
    assert _running_as() == before


def _asks_for(missing: str) -> None:
    """Have the SecurityPolicy read the keys from the Secret ``missing``."""
    patch = {"spec": {"apiKeyAuth": {"credentialRefs": [{"name": missing}]}}}
    kubectl(
        "patch",
        "securitypolicy",
        gateway.NAME,
        IN,
        "--type=merge",
        f"--patch={json.dumps(patch)}",
    )


def _assert_serves_nothing(gate: httpx.Client, key: str) -> None:
    before = _api_requests()
    assert [_status(gate, key), _status(gate, None)] == [500, 500]
    assert _api_requests() == before


def test_keys_the_gateway_cannot_use_serve_no_route(added: list[str]) -> None:
    """Without its Secret, or with one key under two clients, the gateway answers
    every call 500 and passes none on: it is never open (C133)."""
    contract = _key()
    added.append("twin")
    with client(None) as gate:
        try:
            _seconds_until(gate, contract, 500, lambda: _asks_for("no-such-secret"))
            _assert_serves_nothing(gate, contract)
        finally:
            _asks_for(api_keys.SECRET)
        _seconds_until(gate, contract, 404)
        _seconds_until(gate, contract, 500, lambda: _set_key("twin", contract))
        _assert_serves_nothing(gate, contract)
        _seconds_until(gate, contract, 404, lambda: _set_key("twin", None))


# What the keys' Secret may hold (C133).

_KEYS_POLICY = "slm-ocr-gateway-api-keys"


def _patch_keys(
    data: dict[str, str], *options: str
) -> subprocess.CompletedProcess[str]:
    """A patch of the Secret's data, which is base64, that may be refused."""
    return kubectl(
        "patch",
        "secret",
        api_keys.SECRET,
        IN,
        "--type=merge",
        "--patch-file=/dev/stdin",
        *options,
        stdin=json.dumps({"data": data}),
        check=False,
    )


def _data(value: bytes) -> str:
    return base64.b64encode(value).decode()


def _refused(ran: subprocess.CompletedProcess[str]) -> bool:
    return ran.returncode != 0 and _KEYS_POLICY in ran.stderr


def _refuses_an_empty_value() -> bool:
    return _refused(_patch_keys({"probe": ""}, "--dry-run=server"))


def _wait_for_the_policy(bound: bool) -> None:
    """Until the API server holds the Secret to the policy, or no longer does."""

    def as_asked() -> bool | None:
        return True if _refuses_an_empty_value() == bound else None

    wait_until(f"the policy to be {'in' if bound else 'out of'} force", as_asked, 120)


def test_a_value_the_gateway_cannot_read_is_refused_and_revocation_holds(
    added: list[str],
) -> None:
    """An empty value or one that is not text would stop the gateway taking any
    later change of the keys, so it is never stored."""
    doomed = api_keys.new_key()
    added += ["doomed", "bad"]
    _wait_for_the_policy(True)
    values = {"empty": b"", "binary": b"\xff\xfe", "not ASCII": "\u00e9".encode()}
    with client(None) as gate:
        _seconds_until(gate, doomed, 404, lambda: _set_key("doomed", doomed))
        for what, value in values.items():
            # A new entry, and an old one blanked so as to revoke it.
            for client_id in ("bad", "doomed"):
                assert _refused(_patch_keys({client_id: _data(value)})), what
        created = kubectl(
            "create",
            "secret",
            "generic",
            api_keys.SECRET,
            IN,
            "--from-literal=bad=",
            "--dry-run=server",
            check=False,
        )
        assert _refused(created), created.stderr
        _seconds_until(gate, doomed, 401, lambda: _set_key("doomed", None))
        assert _status(gate, _key()) == 404


def test_a_bad_value_stored_before_the_policy_can_be_found_and_removed(
    added: list[str],
) -> None:
    """With such a value the gateway keeps the keys it had, a deleted one among
    them, until the value is removed."""
    leaked = api_keys.new_key()
    # The bad entry first: while it is there, no other change is taken.
    added += ["early", "leaked"]
    _wait_for_the_policy(True)
    with client(None) as gate:
        _seconds_until(gate, leaked, 404, lambda: _set_key("leaked", leaked))
        binding = get("validatingadmissionpolicybinding", _KEYS_POLICY)
        try:
            kubectl("delete", "validatingadmissionpolicybinding", _KEYS_POLICY)
            _wait_for_the_policy(False)
            assert _patch_keys({"early": ""}).returncode == 0
            _set_key("leaked", None)
            # Far longer than a change takes to reach the proxies.
            time.sleep(10)
            assert _status(gate, leaked) == 404
        finally:
            apply(
                {
                    "apiVersion": binding["apiVersion"],
                    "kind": binding["kind"],
                    "metadata": {"name": _KEYS_POLICY},
                    "spec": binding["spec"],
                }
            )
        _wait_for_the_policy(True)
        # The check that docs/kubernetes.md gives: it names the bad entry.
        checked = kubectl(
            "annotate",
            "secret",
            api_keys.SECRET,
            IN,
            "slm-ocr/check=1",
            "--overwrite",
            "--dry-run=server",
            check=False,
        )
        assert _refused(checked), checked.stderr
        assert "early" in checked.stderr
        # No write that leaves it is taken, and the one that removes it is.
        assert _refused(_patch_keys({"other": _data(api_keys.new_key().encode())}))
        _seconds_until(gate, leaked, 401, lambda: _set_key("early", None))


def _traces(key: str) -> tuple[str, ...]:
    """The forms in which a key could be written: whole, without its prefix, and
    in base64, as a Secret's data is."""
    return (
        key,
        key.removeprefix(api_keys.PREFIX),
        base64.b64encode(key.encode()).decode(),
    )


def _config_dump() -> str:
    """Envoy's dump of its configuration, from its admin port, which it opens to
    its own pod alone."""
    [proxy] = _proxies()
    name = f"pod/{proxy['metadata']['name']}"
    with port_forward(name, 19000, namespace=gateway.NAMESPACE) as url:
        answer = httpx.get(f"{url}/config_dump", timeout=60)
    assert answer.status_code == 200
    return answer.text


def _logs() -> dict[str, str]:
    """The whole log of every container of the gateway's pods, the proxy's and
    the controller's among them, and of the API's, by pod."""
    found: dict[str, str] = {}
    for p in _pods_of_the_gateway_and_api():
        name, namespace = p["metadata"]["name"], p["metadata"]["namespace"]
        said = ["logs", f"--namespace={namespace}", name, "--all-containers"]
        found[name] = kubectl(*said, "--tail=-1").stdout
        if _restarts(p):
            before = kubectl(*said, "--tail=-1", "--previous", check=False)
            found[f"{name}, before its restart"] = before.stdout
    return found


def _access_log(path: str, lines: int) -> list[dict[str, Any]]:
    """The proxy's access log's lines of calls to ``path``, once there are
    ``lines`` of them: Envoy writes them every 10 s."""

    def written() -> list[dict[str, Any]] | None:
        [proxy] = _proxies()
        said = kubectl(
            "logs",
            GATEWAY_NAMESPACE,
            proxy["metadata"]["name"],
            "--container=envoy",
            "--tail=-1",
        ).stdout
        found = [
            line
            for line in log_lines(said)
            if str(line.get("x-envoy-origin-path", "")).startswith(path)
        ]
        return found if len(found) >= lines else None

    return wait_until(f"{lines} lines of {path} in the access log", written, 90)


def test_a_key_is_in_no_log_and_not_in_the_proxys_configuration_dump(
    added: list[str],
) -> None:
    canary = api_keys.new_key()
    added.append("canary")
    path = f"/v1/jobs/canary-{uuid.uuid4().hex}"
    in_the_query = {"api_key": canary, "Authorization": f"Bearer {canary}"}
    with client(None) as gate:
        _seconds_until(gate, canary, 404, lambda: _set_key("canary", canary))
        calls: list[tuple[int, dict[str, Any]]] = [
            (404, {"headers": _bearer(canary)}),
            (404, {"headers": _bearer(canary), "params": in_the_query}),
            (401, {"params": in_the_query}),
            (401, {"headers": {"X-API-Key": canary}}),
        ]
        for status, sent in calls:
            assert gate.get(path, **sent).status_code == status
        submitted = gate.post(
            "/v1/jobs",
            files={"document": ("document", two_pages())},
            headers=_bearer(canary),
            params=in_the_query,
        )
        assert submitted.status_code == 202
        dump = _config_dump()
        _seconds_until(gate, canary, 401, lambda: _set_key("canary", None))
        assert gate.get(path, headers=_bearer(canary)).status_code == 401
    wait_until("the worker to finish the canary's job", drained, 600)
    keys = [canary, *(_key(name) for name in kind_secrets.CLIENTS)]

    # The dump holds the credentials, redacted.
    assert "api_key_auth" in dump
    assert "[redacted]" in dump
    assert not any(trace in dump for key in keys for trace in _traces(key))

    # The access log has each call, with its path and without its query.
    lines = _access_log(path, 5)
    assert {line["x-envoy-origin-path"] for line in lines} == {path}
    answered = sorted(int(line["response_code"]) for line in lines)
    assert answered == [401, 401, 401, 404, 404]

    logs = _logs()
    # The proxy's, the controller's and the API's were read.
    for prefix in ("envoy-slm-ocr-", "envoy-gateway-", "api-"):
        assert any(n.startswith(prefix) and text for n, text in logs.items()), prefix
    leaked = [
        name
        for name, text in logs.items()
        if any(trace in text for key in keys for trace in _traces(key))
    ]
    assert leaked == []
    assert not [name for name, text in logs.items() if "api_key=" in text]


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
