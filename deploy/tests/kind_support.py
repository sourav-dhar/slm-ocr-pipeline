"""The kind cluster as the tests reach it, only ever through its own kubeconfig
and context."""

import itertools
import json
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml

from slm_kube import CONTEXT, NAMESPACE, ROOT, cluster, kind_secrets, tools

# The job store's image, which the test of the overlays keeps equal to compose's.
VALKEY_IMAGE = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))[
    "services"
]["valkey"]["image"]

kubectl = cluster.kubectl


def get(*arguments: str) -> Any:
    return json.loads(kubectl("get", *arguments, "--output", "json").stdout)


@contextmanager
def sampling[T](read: Callable[[], T]) -> Generator[list[T]]:
    """What ``read`` answers, every second while the block runs."""
    samples: list[T] = []
    stop = threading.Event()

    def sample() -> None:
        while not stop.is_set():
            samples.append(read())
            stop.wait(1)

    sampler = threading.Thread(target=sample)
    sampler.start()
    try:
        yield samples
    finally:
        stop.set()
        sampler.join(timeout=60)


def wait_until[T](
    what: str,
    probe: Callable[[], T | None],
    timeout: float = 180,
    every: float = 1,
) -> T:
    deadline = time.monotonic() + timeout
    while True:
        if (found := probe()) is not None:
            return found
        if time.monotonic() > deadline:
            raise TimeoutError(what)
        time.sleep(every)


def valkey_cli(user: str | None, lines: Sequence[str]) -> str:
    """``valkey-cli`` in the server's pod, as ``user`` or as no user."""
    command = ["exec", "--stdin", "--namespace", NAMESPACE, "valkey-0", "--"]
    if user is None:
        command += ["env", "--unset=VALKEYCLI_AUTH", "valkey-cli"]
    else:
        password = kind_secrets.password(user)
        command += [
            "env",
            f"VALKEYCLI_AUTH={password}",
            "valkey-cli",
            "--user",
            user,
        ]
    ran = kubectl(*command, stdin="\n".join(lines) + "\n", check=False)
    return ran.stdout + ran.stderr


def pod(
    name: str,
    image: str = VALKEY_IMAGE,
    *,
    namespace: str = NAMESPACE,
    labels: Mapping[str, str] | None = None,
    **spec: object,
) -> dict[str, object]:
    """A pod that the namespace admits, running ``sleep``."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": dict(labels or {}),
        },
        "spec": {
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "terminationGracePeriodSeconds": 1,
            "containers": [
                {
                    "name": "c",
                    "image": image,
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["sleep", "3600"],
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 999,
                        "runAsGroup": 999,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                        "readOnlyRootFilesystem": True,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                }
            ],
            **spec,
        },
    }


def apply(manifest: dict[str, object]) -> None:
    kubectl("apply", "--filename=-", stdin=json.dumps(manifest))


def delete_pod(name: str) -> None:
    kubectl(
        "delete",
        "pod",
        name,
        "--namespace",
        NAMESPACE,
        "--ignore-not-found",
        "--wait",
        "--timeout=120s",
    )


def read_pod(name: str) -> Any:
    return get("pod", name, "--namespace", NAMESPACE)


IN = f"--namespace={NAMESPACE}"


def _against_the_cluster(*arguments: str) -> list[str]:
    """``kubectl`` as a command to start, for what runs beside a test."""
    return [
        str(tools.kubectl()),
        "--kubeconfig",
        str(cluster.KUBECONFIG),
        "--context",
        CONTEXT,
        *arguments,
    ]


@contextmanager
def _running(*arguments: str) -> Generator[tuple[subprocess.Popen[str], Path]]:
    """``kubectl`` running beside the test, and the file of what it prints."""
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "output"
        with output.open("w", encoding="utf-8") as written:
            process = subprocess.Popen(  # noqa: S603 - the pinned kubectl, no shell
                _against_the_cluster(*arguments),
                stdout=written,
                stderr=subprocess.STDOUT,
                text=True,
            )
        try:
            yield process, output
        finally:
            process.terminate()
            process.wait(timeout=30)


@contextmanager
def port_forward(
    resource: str, port: int, namespace: str = NAMESPACE
) -> Generator[str]:
    """The base URL of a local port forwarded to ``port`` of ``resource``, as
    ``service/api`` or ``pod/api-…``, in ``namespace``, the stack's unless
    given."""
    forward = ("port-forward", f"--namespace={namespace}", resource, f":{port}")
    with _running(*forward) as (process, output):

        def address() -> str | None:
            said = output.read_text(encoding="utf-8")
            if found := re.search(r"Forwarding from 127\.0\.0\.1:(\d+)", said):
                return f"http://127.0.0.1:{found[1]}"
            assert process.poll() is None, f"port-forward ended: {said}"
            return None

        yield wait_until(f"a port forwarded to {resource}", address, 60)


class Followed:
    """What ``kubectl`` has printed beside a test: as of each call, and after the
    block what it had printed when the block ended."""

    def __init__(self, process: subprocess.Popen[str], output: Path) -> None:
        self._process = process
        self._output = output
        self.heard: str | None = None

    def __call__(self) -> str:
        if self.heard is not None:
            return self.heard
        return self._output.read_text(encoding="utf-8")

    def to_its_end(self) -> None:
        """Wait until the program ends by itself, so that all of it is heard: a
        followed log, or a program run in a pod, ends with its container. Only
        for a pod that is deleted; any other never ends."""
        self._process.wait(timeout=30)


@contextmanager
def following(*arguments: str) -> Generator[Followed]:
    """``kubectl`` followed while the block runs: a pod's log, or a program run
    in one. It is ended with the block."""
    with _running(*arguments) as (process, output):
        followed = Followed(process, output)
        try:
            yield followed
        finally:
            followed.heard = followed()


def pods(app: str) -> list[Any]:
    """The pods of ``app`` that are not being deleted."""
    selector = f"--selector=app.kubernetes.io/name={app}"
    found = get("pods", IN, selector)["items"]
    return [p for p in found if "deletionTimestamp" not in p["metadata"]]


def restart_counts() -> dict[str, int]:
    """The restarts of every container in the namespace, by ``pod/container``."""
    return {
        f"{found['metadata']['name']}/{status['name']}": status["restartCount"]
        for found in get("pods", IN)["items"]
        for status in found["status"].get("containerStatuses", [])
    }


def is_ready(found: Any) -> bool:
    return any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in found["status"].get("conditions", [])
    )


def scale(workload: str, replicas: int) -> None:
    """Scale ``deployment/…`` or ``statefulset/…`` by hand, and wait until its
    pods are as many as asked, each ready, and no other is left."""
    app = workload.partition("/")[2]
    kubectl("scale", workload, IN, f"--replicas={replicas}")

    def settled() -> bool | None:
        selector = f"--selector=app.kubernetes.io/name={app}"
        found = get("pods", IN, selector)["items"]
        if len(found) != replicas or not all(map(is_ready, found)):
            return None
        return True

    wait_until(f"{workload} to have {replicas} replicas", settled, 300)


def in_pod(pod_name: str, program: str, *, check: bool = True) -> str:
    """What the Python ``program`` prints, run in a pod of the project's."""
    ran = kubectl("exec", IN, pod_name, "--", "python", "-c", program, check=check)
    return ran.stdout


def inspect(command: str) -> list[str]:
    """The lines ``valkey-cli`` answers the user ``inspect``."""
    answer = valkey_cli("inspect", [command])
    assert not answer.startswith(("NOPERM", "ERR", "NOAUTH")), answer
    return answer.splitlines()


def unfinished() -> tuple[int, int]:
    """The job stream's length and its pending entries."""
    [length] = inspect("XLEN slm-ocr:jobs")
    return int(length), int(inspect("XPENDING slm-ocr:jobs workers")[0])


@dataclass(frozen=True)
class Pending:
    """An entry of the job stream that a worker holds, as ``XPENDING`` says."""

    entry: str
    consumer: str
    deliveries: int


def pending_entries() -> list[Pending]:
    lines = inspect("XPENDING slm-ocr:jobs workers - + 100")
    # Four lines an entry: its ID, consumer, idle time and delivery count.
    return [
        Pending(entry, consumer, int(deliveries))
        for entry, consumer, _, deliveries in itertools.batched(
            [line for line in lines if line], 4
        )
    ]


def reset_refusals() -> None:
    assert inspect("ACL LOG RESET") == ["OK"]


def assert_no_program_was_refused() -> None:
    """``ACL LOG`` holds no refusal of the API's, the worker's or the scaler's
    commands, as it would of a command their users lack (C98)."""
    lines = inspect("ACL LOG 128")
    refused = {lines[at + 1] for at, line in enumerate(lines) if line == "username"} & {
        "api",
        "worker",
        "keda",
    }
    assert not refused, "\n".join(lines)


class Prometheus:
    """The platform's Prometheus, asked over its HTTP API."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def _results(self, path: str, parameters: dict[str, Any]) -> list[Any]:
        response = self._client.get(path, params=parameters)
        body = response.json()
        assert body["status"] == "success", (parameters, body)
        return body["data"]["result"]

    def query(self, expr: str) -> list[Any]:
        """The series of ``expr`` now."""
        return self._results("/api/v1/query", {"query": expr})

    def query_range(self, expr: str, start: float, end: float) -> list[Any]:
        """The series of ``expr`` every 5 s from ``start`` to ``end``."""
        parameters = {"query": expr, "start": start, "end": end, "step": 5}
        return self._results("/api/v1/query_range", parameters)


@contextmanager
def prometheus() -> Generator[Prometheus]:
    with (
        port_forward("service/prometheus-operated", 9090, "monitoring") as url,
        httpx.Client(base_url=url, timeout=30) as client,
    ):
        yield Prometheus(client)


@contextmanager
def engine_client(pod_name: str) -> Generator[httpx.Client]:
    """A client of one engine, through a port forwarded to its pod. Not the API
    server's proxy: that connects from the control plane's node, which the
    network policies do not admit to a pod on another node."""
    with (
        port_forward(f"pod/{pod_name}", 8000) as url,
        httpx.Client(base_url=url, timeout=30) as client,
    ):
        yield client


def engine_requests(engine: httpx.Client) -> tuple[float, float] | None:
    """The requests waiting and running at one engine, read from the pod itself,
    or ``None`` if it cannot be read, as once it is told to stop."""
    try:
        response = engine.get("/metrics")
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    waiting, running = (
        sum(
            float(line.rsplit(" ", 1)[1])
            for line in response.text.splitlines()
            if line.startswith(f"vllm:num_requests_{state}{{")
        )
        for state in ("waiting", "running")
    )
    return waiting, running


def slow_engine(engine: httpx.Client, time_to_first_token: str) -> None:
    """Delay the first token of the engine's later answers, by ``2s`` for
    example, until its pod goes."""
    latencies = {"time-to-first-token": time_to_first_token}
    response = engine.post("/admin/config", json={"latencies": latencies})
    assert response.status_code == 200, response.text
