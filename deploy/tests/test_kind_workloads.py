"""The API, the worker and the engine on kind (task 9.4 of
``plans/milestone-09-kubernetes.md``). Run with ``just kind-test``, after
``just kind-up``, ``just kind-secrets`` and ``just kind-deploy``. KEDA's
scaling is paused while they run, so that each sets the replicas it needs by
hand (``test_kind_scaling.py`` tests the scaling).

Every test ends by checking that the job store refused no program's user (C98).
"""

import contextlib
import functools
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import httpx
import pytest

from kind_jobs import (
    api_client,
    drained,
    finished_job,
    four_pages,
    holder,
    log_lines,
    logged,
    one_pod,
    pod_of,
    repeated_pages,
    seconds,
    submit,
    two_pages,
)
from kind_support import (
    IN,
    apply,
    assert_no_program_was_refused,
    engine_client,
    engine_requests,
    following,
    get,
    in_pod,
    is_ready,
    kubectl,
    pending_entries,
    pod,
    pods,
    port_forward,
    reset_refusals,
    sampling,
    scale,
    slow_engine,
    unfinished,
    valkey_cli,
    wait_until,
)
from large_documents import blank_png
from slm_kube import OVERLAYS, ROOT, cluster, manifests, registries, tools
from slm_ocr_contract.suite.documents import MULTIPART, document_part, multipart

pytestmark = pytest.mark.kubernetes

SUITE = ROOT / "contract-suite" / "src" / "slm_ocr_contract" / "suite"
# The UID each program runs as (C104).
USERS = {"api": 10001, "worker": 10001, "engine": 65532, "valkey": 999}


@pytest.fixture(scope="module", autouse=True)
def one_of_each(scaled_by_hand: None) -> None:
    """One API, one engine and one worker, ready. The engine first: a worker is
    not ready without one, and KEDA leaves it at none on an idle cluster."""
    for app in ("api", "engine", "worker"):
        scale(f"deployment/{app}", 1)


@pytest.fixture(autouse=True)
def refused_nothing() -> Iterator[None]:
    """No job is left over from the test before, and the job store refuses no
    program during this one."""
    wait_until("the job stream to be empty", drained, 600)
    reset_refusals()
    yield
    assert_no_program_was_refused()


def _read_pod(name: str) -> Any:
    return get("pod", name, IN)


def _is_gone(name: str) -> bool | None:
    found = kubectl("get", "pod", name, IN, "--ignore-not-found", "--output=name")
    return True if not found.stdout.strip() else None


def _restarts(name: str) -> int:
    [status] = _read_pod(name)["status"]["containerStatuses"]
    return status["restartCount"]


def _rolled_out(app: str) -> None:
    """The deployment's rollout is done, and no pod of another template is
    left."""
    kubectl("rollout", "status", f"deployment/{app}", IN, "--timeout=300s")
    replicas = get("deployment", app, IN)["spec"]["replicas"]

    def only_the_new() -> bool | None:
        selector = f"--selector=app.kubernetes.io/name={app}"
        found = get("pods", IN, selector)["items"]
        return True if len(found) == replicas else None

    wait_until(f"the old pods of {app} to be gone", only_the_new, 120)


# The contract, as the client of a cluster sees it.


def test_the_contract_suite_passes_against_the_api_in_the_cluster() -> None:
    worker = one_pod("worker")
    with port_forward("service/api", 8080) as url:
        began = time.monotonic()
        ran = subprocess.run(  # noqa: S603 - this interpreter, on the suite
            [
                sys.executable,
                "-m",
                "pytest",
                str(SUITE),
                "--no-cov",
                "-p",
                "no:cacheprovider",
                f"--base-url={url}",
                "--expect-outcome=succeeded",
                "--page-limit=500",
                "--require-unfinished",
                "--poll-interval=0.5",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
    print(ran.stdout[-20_000:])
    assert ran.returncode == 0, ran.stderr
    wait_until("the worker to finish the suite's jobs", drained, 600)
    print(f"the suite, and its jobs, took {time.monotonic() - began:.0f} s")
    assert unfinished() == (0, 0)
    # The suite's PDF of 500 pages, which the API accepts, fails at once.
    lines = log_lines(kubectl("logs", worker, IN).stdout)
    assert [line for line in lines if line.get("code") == "too_many_pages"]


def test_no_process_is_left_a_zombie() -> None:
    with api_client() as client:
        assert (
            finished_job(client, submit(client, two_pages()))["status"] == "succeeded"
        )
    zombies = (
        "import pathlib\n"
        "print([p.parent.name for p in pathlib.Path('/proc').glob('[0-9]*/stat') "
        "if p.read_text().rpartition(')')[2].split()[0] == 'Z'])"
    )
    # The worker waits for every parse process, the API for every checker.
    for app in ("worker", "api"):
        assert in_pod(one_pod(app), zombies).strip() == "[]", app


# Where the pods run, and as whom.


def test_the_engine_runs_on_the_gpu_node_and_the_rest_on_the_cpu_node() -> None:
    gpu, cpu = cluster.gpu_node(), cluster.cpu_node()
    for app in ("api", "worker"):
        assert [p["spec"]["nodeName"] for p in pods(app)] == [cpu], app
    assert _read_pod("valkey-0")["spec"]["nodeName"] == cpu
    [engine] = pods("engine")
    assert engine["spec"]["nodeName"] == gpu
    [container] = engine["spec"]["containers"]
    assert container["resources"]["limits"]["nvidia.com/gpu"] == "1"

    kubectl("scale", "deployment/engine", IN, "--replicas=3")
    try:

        def two_placed_and_one_refused() -> str | None:
            found = pods("engine")
            placed = [p for p in found if p["spec"].get("nodeName")]
            refused = [
                condition["message"]
                for p in found
                for condition in p["status"].get("conditions", [])
                if condition["type"] == "PodScheduled" and condition["status"] != "True"
            ]
            if len(placed) == 2 and len(refused) == 1:
                assert {p["spec"]["nodeName"] for p in placed} == {gpu}
                return refused[0]
            return None

        message = wait_until("a third engine to be refused", two_placed_and_one_refused)
        assert "Insufficient nvidia.com/gpu" in message
    finally:
        scale("deployment/engine", 1)


def test_every_pod_runs_as_its_user_with_no_service_account_token() -> None:
    """As the container runtime started each container, whatever its image
    says."""
    checked: set[str] = set()
    for app, user in USERS.items():
        for found in pods(app):
            node = found["spec"]["nodeName"]
            for status in found["status"]["containerStatuses"]:
                container = status["containerID"].removeprefix("containerd://")
                inspected = registries.docker(
                    "exec", node, "crictl", "inspect", container
                )
                spec = json.loads(inspected)["info"]["runtimeSpec"]
                assert spec["process"]["user"]["uid"] == user, app
                assert not [
                    mount["destination"]
                    for mount in spec["mounts"]
                    if "serviceaccount" in mount["destination"]
                ], app
                checked.add(app)
    assert checked == set(USERS)


def test_the_namespace_refuses_a_pod_that_runs_as_root() -> None:
    manifest = pod("root")
    security = manifest["spec"]["containers"][0]["securityContext"]  # type: ignore[index]
    security["runAsNonRoot"], security["runAsUser"] = False, 0  # type: ignore[index]
    ran = kubectl("apply", "--filename=-", stdin=json.dumps(manifest), check=False)
    assert ran.returncode != 0
    assert 'violates PodSecurity "restricted:latest"' in ran.stderr


# The production overlay, which nothing applies.

# A namespace of its own, without the kind overlay's StatefulSet, whose volume
# claim template cannot change to production's.
PRODUCTION_CHECK = "slm-ocr-production-check"


def _production() -> list[manifests.Object]:
    objects = manifests.render(OVERLAYS / "production", str(tools.kubectl())).objects
    for object_ in objects:
        metadata = object_["metadata"]
        key = "name" if object_["kind"] == "Namespace" else "namespace"
        metadata[key] = PRODUCTION_CHECK
    return objects


def _dry_run(objects: list[manifests.Object]) -> subprocess.CompletedProcess[str]:
    return kubectl(
        "apply",
        "--dry-run=server",
        "--warnings-as-errors",
        "--filename=-",
        stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}),
        check=False,
    )


def test_the_production_overlay_passes_the_dry_run_and_a_root_copy_fails_it() -> None:
    objects = _production()
    [namespace] = [o for o in objects if o["kind"] == "Namespace"]
    # The server dry-runs an object only in a namespace that is there.
    apply(namespace)
    try:
        passed = _dry_run(objects)
        assert passed.returncode == 0, passed.stderr
        assert "deployment.apps/worker created (server dry run)" in passed.stdout

        for name in ("api", "worker", "engine", "valkey"):
            root = _production()
            [workload] = [
                o
                for o in root
                if o["metadata"]["name"] == name
                and o["kind"] in ("Deployment", "StatefulSet")
            ]
            [container] = workload["spec"]["template"]["spec"]["containers"]
            container["securityContext"] |= {"runAsNonRoot": False, "runAsUser": 0}
            refused = _dry_run(root)
            assert refused.returncode != 0, name
            assert "would violate PodSecurity" in refused.stderr, refused.stderr
    finally:
        kubectl("delete", "namespace", PRODUCTION_CHECK, "--ignore-not-found")


def test_applying_the_overlay_again_leaves_the_replicas_scaled_by_hand() -> None:
    scale("deployment/worker", 2)
    scale("deployment/engine", 2)
    try:
        for _ in range(2):
            cluster.apply_overlay()
            replicas = {
                name: get("deployment", name, IN)["spec"]["replicas"]
                for name in ("worker", "engine", "api")
            }
            assert replicas == {"worker": 2, "engine": 2, "api": 1}
    finally:
        scale("deployment/worker", 1)
        scale("deployment/engine", 1)


@contextmanager
def _patched(
    app: str,
    *,
    environment: dict[str, str],
    resources: Mapping[str, object] | None = None,
) -> Generator[None]:
    """The deployment of ``app`` with these variables, and these resources, rolled
    out; undone after."""
    container: dict[str, object] = {"name": app}
    if resources:
        container["resources"] = resources
    if environment:
        container["env"] = [
            {"name": name, "value": value} for name, value in environment.items()
        ]
    patch = {"spec": {"template": {"spec": {"containers": [container]}}}}
    kubectl("patch", "deployment", app, IN, "--patch", json.dumps(patch))
    try:
        _rolled_out(app)
        yield
    finally:
        kubectl("rollout", "undo", f"deployment/{app}", IN)
        _rolled_out(app)


# Probes and shutdown.


def _readyz(worker: str) -> str:
    """What the worker's ``/readyz`` answers, asked in its pod."""
    program = (
        "import http.client\n"
        "c = http.client.HTTPConnection('127.0.0.1', 8081, timeout=5)\n"
        "c.request('GET', '/readyz')\n"
        "answer = c.getresponse()\n"
        "print(answer.status, answer.read().decode().strip())"
    )
    return in_pod(worker, program).strip()


def _pod_readiness(name: str, ready: bool) -> bool | None:
    return True if is_ready(_read_pod(name)) is ready else None


def test_readiness_follows_the_engine_and_the_job_store() -> None:
    worker, api = one_pod("worker"), one_pod("api")
    assert _readyz(worker) == "200 OK"

    scale("deployment/engine", 0)
    try:
        wait_until(
            "the worker to be unready", lambda: _pod_readiness(worker, False), 60
        )
        assert _readyz(worker) == "503 not ready: the engine is not ready"
    finally:
        scale("deployment/engine", 1)
    wait_until("the worker to be ready", lambda: _pod_readiness(worker, True), 60)
    assert _readyz(worker) == "200 OK"

    # A restart of the job store forgets what it refused, so it is asked before.
    assert_no_program_was_refused()
    with port_forward(f"pod/{api}", 8080) as url, httpx.Client(base_url=url) as client:

        def answers(status: int) -> bool | None:
            return True if client.get("/readyz").status_code == status else None

        assert client.get("/readyz").status_code == 200
        kubectl("scale", "statefulset/valkey", IN, "--replicas=0")
        try:
            wait_until("the API to be unready", lambda: answers(503), 60)
            wait_until(
                "the API's pod to be unready", lambda: _pod_readiness(api, False), 60
            )
            assert client.get("/healthz").status_code == 200
        finally:
            scale("statefulset/valkey", 1)
        wait_until("the API to be ready", lambda: answers(200), 120)
    wait_until("the API's pod to be ready", lambda: _pod_readiness(api, True), 60)
    wait_until("the worker to be ready", lambda: _pod_readiness(worker, True), 60)
    assert (_restarts(api), _restarts(worker)) == (0, 0)


# What a worker does when its pod is deleted while its job runs.

# Run in a worker's pod: it asks for the metrics as fast as it can, and prints
# each count of how the worker let go of an entry that it has not seen yet, so
# that what the worker counts as it shuts down is heard before it is gone.
_HEAR_ENDINGS = """
import socket
import threading

heard = set()


def ask():
    while True:
        try:
            with socket.create_connection(("127.0.0.1", 8081), timeout=1) as server:
                server.sendall(b"GET /metrics HTTP/1.1\\r\\n\\r\\n")
                answer = b""
                while chunk := server.recv(65536):
                    answer += chunk
        except OSError:
            continue
        for line in answer.decode().splitlines():
            if line.startswith("slm_ocr_worker_attempts_ended_total{"):
                if line not in heard:
                    heard.add(line)
                    print(line, flush=True)


for _ in range(8):
    threading.Thread(target=ask).start()
"""


@contextmanager
def _workers(replicas: int) -> Generator[None]:
    """That many workers while the block runs, then one again."""
    scale("deployment/worker", replicas)
    try:
        yield
    finally:
        scale("deployment/worker", 1)


@pytest.fixture
def two_workers() -> Iterator[None]:
    with _workers(2):
        yield


def _at(line: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(line["timestamp"])


@pytest.mark.usefixtures("two_workers")
def test_a_deleted_worker_hands_a_long_job_back_and_the_other_finishes_it() -> None:
    with api_client() as client:
        alone = finished_job(client, submit(client, four_pages()))
        assert alone["status"] == "succeeded", alone
        took = seconds(alone)
        print(f"the job of four pages took {took:.1f} s by itself")
        # Longer than the 5 s of WORKER_SHUTDOWN_TIMEOUT by far.
        assert took >= 15
        wait_until("the job stream to be empty", drained)

        workers = [p["metadata"]["name"] for p in pods("worker")]
        job_id = submit(client, four_pages())
        busy = pod_of(holder().consumer)
        [other] = [name for name in workers if name != busy]
        with (
            sampling(pending_entries) as samples,
            following("logs", "--follow", busy, IN) as log,
            following("exec", IN, busy, "--", "python", "-c", _HEAR_ENDINGS) as heard,
        ):
            wait_until("the metrics to be read", lambda: heard() or None, 30)
            # The deleted pod's replacement is started at once and could take
            # the job back before the other worker: kept unplaced, it cannot.
            kubectl("cordon", cluster.cpu_node())
            try:
                deleted = time.monotonic()
                kubectl("delete", "pod", busy, IN, "--wait=false")
                wait_until("the deleted pod to be gone", lambda: _is_gone(busy), 60)
                gone = time.monotonic() - deleted
                finished = finished_job(client, job_id)
            finally:
                kubectl("uncordon", cluster.cpu_node())
            log.to_its_end()
            heard.to_its_end()

    assert finished["status"] == "succeeded"
    # Within the grace period of 40 s, so no hand-back was cut short.
    print(f"the deleted pod was gone after {gone:.1f} s")
    assert gone < 40
    [stopping] = [
        line
        for line in log_lines(log())
        if line["message"] == "stopping: no more jobs are taken"
    ]
    [handed] = logged(log(), "the job was handed back", job_id)
    waited = (_at(handed) - _at(stopping)).total_seconds()
    print(f"the job was handed back {waited:.1f} s after the signal")
    assert 5 <= waited < 8
    assert 'slm_ocr_worker_attempts_ended_total{ending="handed_back"} 1.0' in heard()
    assert not logged(log(), "the job is succeeded", job_id)
    # Never a second delivery counted, and the other worker's in the end.
    entries = [entry for sample in samples for entry in sample]
    assert max(entry.deliveries for entry in entries) == 1
    assert pod_of(entries[-1].consumer) == other
    assert logged(kubectl("logs", other, IN).stdout, "the job is succeeded", job_id)


def test_a_deleted_worker_finishes_a_job_shorter_than_its_shutdown() -> None:
    # A job that runs for 7.5 s or more, 10 requests to the slowed engine at
    # 1.5 s each, two at a time, with 25 s to end it: it is still running when
    # the signal comes and ends well before the time is up, whatever the
    # runner's speed.
    with (
        _patched("worker", environment={"WORKER_SHUTDOWN_TIMEOUT": "25"}),
        _workers(2),
        api_client() as client,
    ):
        first, second = (p["metadata"]["name"] for p in pods("worker"))
        with (
            # Followed before the job is there, so that nothing delays the delete.
            following("logs", "--follow", first, IN) as first_log,
            following("logs", "--follow", second, IN) as second_log,
        ):
            job_id = submit(client, two_pages())
            busy = pod_of(holder().consumer)
            kubectl("delete", "pod", busy, IN, "--wait=false")
            finished = finished_job(client, job_id)
            wait_until("the deleted pod to be gone", lambda: _is_gone(busy), 60)
            followed = {first: first_log, second: second_log}[busy]
            followed.to_its_end()

    assert finished["status"] == "succeeded"
    print(f"the job took {seconds(finished):.1f} s")
    assert seconds(finished) >= 7
    log = followed()
    lines = log_lines(log)
    [stopping] = [
        at
        for at, line in enumerate(lines)
        if line["message"] == "stopping: no more jobs are taken"
    ]
    [succeeded] = [
        at
        for at, line in enumerate(lines)
        if line["message"] == "the job is succeeded" and line["job_id"] == job_id
    ]
    # The job was still running when the signal came, and this worker ended it.
    assert stopping < succeeded
    assert not logged(log, "the job was handed back", job_id)


def test_deleting_the_api_lets_a_submission_in_flight_finish() -> None:
    api = one_pod("api")
    body = multipart(document_part(two_pages()))
    size = len(body) // 10 + 1
    sending = threading.Event()

    def slowly() -> Iterator[bytes]:
        for start in range(0, len(body), size):
            yield body[start : start + size]
            sending.set()
            time.sleep(1)

    answers: list[httpx.Response] = []
    with (
        port_forward(f"pod/{api}", 8080) as url,
        following("logs", "--follow", api, IN) as log,
    ):

        def submit() -> None:
            headers = {"content-type": MULTIPART}
            answers.append(
                httpx.post(
                    f"{url}/v1/jobs", content=slowly(), headers=headers, timeout=60
                )
            )

        submission = threading.Thread(target=submit)
        submission.start()
        assert sending.wait(30)
        deleted = time.monotonic()
        kubectl("delete", "pod", api, IN, "--wait=false")
        submission.join(timeout=90)
        took = time.monotonic() - deleted
        wait_until("the deleted pod to be gone", lambda: _is_gone(api), 60)
        log.to_its_end()

    [answer] = answers
    assert answer.status_code == 202, answer.text
    # Past the preStop's 5 s, so the signal came while the body was arriving.
    assert took > 6
    messages = [line["message"] for line in log_lines(log())]
    assert "stopped" in messages
    assert "requests were still open at the drain deadline" not in messages
    _rolled_out("api")
    with api_client() as client:
        assert finished_job(client, answer.json()["job_id"])["status"] == "succeeded"


# Out of memory.


@functools.cache
def _large() -> bytes:
    """An image near the pixel limit, of 16 bits and four channels: a check of it
    holds about 1.75 GiB and a parse about 1.7 GiB (docs/api.md,
    docs/worker.md). Made when a test needs it, as it takes a while."""
    return blank_png(9_459, 9_459, 16, 6)


def _oom_kills(name: str) -> int:
    """The processes the kernel killed in the pod's container for want of
    memory."""
    events = in_pod(name, "print(open('/sys/fs/cgroup/memory.events').read())")
    return int(dict(line.split() for line in events.split("\n") if line)["oom_kill"])


@contextmanager
def _limited(app: str, memory: str, request: str, **environment: str) -> Generator[str]:
    """The one pod of ``app``, patched to a limit of ``memory``; undone after."""
    resources = {"requests": {"memory": request}, "limits": {"memory": memory}}
    with _patched(app, resources=resources, environment=environment):
        yield one_pod(app)


def test_over_its_memory_limit_a_worker_loses_its_parse_process_alone() -> None:
    with (
        _limited("worker", "1280Mi", "512Mi", WORKER_CLAIM_IDLE="30") as worker,
        api_client() as client,
    ):
        job_id = submit(client, _large())
        try:
            left = "the attempt failed, and the job is left to be taken back"

            def attempted() -> dict[str, Any] | None:
                found = logged(kubectl("logs", worker, IN).stdout, left, job_id)
                return found[0] if found else None

            line = wait_until("the parse process to be killed", attempted, 120)
            print(f"the attempt: {line['why']}, attempts {line['attempts']}")
            assert line["why"] == "the parse process was ended by SIGKILL"
            assert line["attempts"] == 1
            assert _oom_kills(worker) >= 1
            assert _restarts(worker) == 0

            def taken_back() -> bool | None:
                return (
                    True if [p.deliveries for p in pending_entries()] == [2] else None
                )

            # The attempt is counted: it is taken back as the second delivery.
            wait_until("the job to be taken back and counted", taken_back, 120)
            assert _restarts(worker) == 0
        finally:
            # So that no later test meets this job, or its dead letter.
            for pending in pending_entries():
                valkey_cli(
                    "worker",
                    [
                        f"XACK slm-ocr:jobs workers {pending.entry}",
                        f"XDEL slm-ocr:jobs {pending.entry}",
                        f"DEL slm-ocr:job:{job_id} slm-ocr:job:{job_id}:document",
                    ],
                )


def test_over_its_memory_limit_the_api_loses_its_checker_alone() -> None:
    with (
        _limited("api", "512Mi", "256Mi") as api,
        port_forward(f"pod/{api}", 8080) as url,
    ):
        response = httpx.post(
            f"{url}/v1/jobs", files={"document": ("large.png", _large())}, timeout=120
        )
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "service_unavailable"
        assert _oom_kills(api) >= 1
        assert _restarts(api) == 0
        wait_until(
            "the API to log the checker's end",
            lambda: "was ended by signal 9" in kubectl("logs", api, IN).stdout or None,
            30,
        )
    assert unfinished() == (0, 0)


# The engine's drain (C101), which a scale-down, a rollout and a node's drain all
# need: a removed engine finishes what it has, and what the workers send it
# meanwhile reaches the other (docs/kubernetes.md, "Scaling on the engine's
# queue").

_SIGTERM = "Shutdown signal received"
_DRAINING = "Waiting for all in-flight requests to finish"
_DRAINED = "HTTP server stopped"


def _queue_at_sigterm(
    engine: httpx.Client, log: Callable[[], str]
) -> tuple[float, float]:
    """The requests waiting and running at the engine at the last reading before
    it was told to stop, or at none if it was never read."""
    last = (0.0, 0.0)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        reading = engine_requests(engine)
        if reading is None or _SIGTERM in log():
            break
        last = reading
        time.sleep(0.2)
    return last


# Temporary, to take five samples in the pull request's CI: reverted before merge.
@pytest.mark.parametrize("sample", range(1, 6))
@pytest.mark.usefixtures("two_workers")
def test_an_engine_removed_with_a_deep_queue_drains_and_no_job_is_lost(
    sample: int,
) -> None:
    print(f"sample {sample}")
    # A worker keeps fewer requests in flight than its job has, so it goes on
    # sending while the removed engine drains, over the connections that engine's
    # answers have just left idle. Each attempt has connections of its own, so only
    # the two jobs running when the engine is removed can send to it, and its queue
    # stays deep only while they have requests left to send. Each is of 10 pages,
    # the most the kind workers take (SLM_OCR_MAX_PAGES), so 50 requests: with 10
    # in flight each and 1.6 answers a second between them, neither runs short for
    # about 50 s (calculated), against the few seconds from choosing the engine to
    # its SIGTERM, 5 of them its preStop. At most 20 requests then wait or run at
    # the removed engine, which answers them in at most 25 s, inside its 30 s drain.
    environment = {
        "SLM_OCR_CONCURRENCY": "10",
        # A result of these jobs is about 4 MB, over the overlay's 2 MiB.
        "WORKER_MAX_RESULT_BYTES": str(8 * 1024 * 1024),
    }
    with _patched("worker", environment=environment):
        try:
            scale("deployment/engine", 2)
            engines = [p["metadata"]["name"] for p in pods("engine")]
            with api_client() as client, contextlib.ExitStack() as follows:
                # A port forwarded to each engine, held while the test asks it.
                forwards = {
                    name: follows.enter_context(engine_client(name)) for name in engines
                }
                logs = {
                    name: follows.enter_context(following("logs", "--follow", name, IN))
                    for name in engines
                }
                for forward in forwards.values():
                    # So that the drain takes many times the resends' own waits.
                    slow_engine(forward, "2500ms")
                jobs = [submit(client, repeated_pages(5)) for _ in range(2)]
                # The most read waiting at each engine, and the readings that
                # failed, to say what was seen if no queue gets deep.
                highest = dict.fromkeys(engines, 0.0)
                unread = dict.fromkeys(engines, 0)

                def deepest() -> str | None:
                    waiting: dict[str, float] = {}
                    for name, forward in forwards.items():
                        queue = engine_requests(forward)
                        if queue is None:
                            unread[name] += 1
                            continue
                        waiting[name] = queue[0]
                        highest[name] = max(highest[name], queue[0])
                    if len(waiting) < 2 or min(waiting.values()) == 0:
                        return None
                    name = max(waiting, key=lambda n: waiting[n])
                    return name if waiting[name] >= 8 else None

                try:
                    removed = wait_until("a deep queue", deepest, 120, 0.5)
                except TimeoutError:
                    records = [client.get(f"/v1/jobs/{job}").json() for job in jobs]
                    pytest.fail(
                        "precondition not reached: in 120 s neither engine had 8 "
                        "requests waiting while the other had some. The most read "
                        f"waiting at each: {highest}; readings that failed: {unread}. "
                        f"The jobs: {records}"
                    )
                chosen = time.monotonic()
                # The one with the deeper queue is the one to go.
                cost = "controller.kubernetes.io/pod-deletion-cost=-1000"
                kubectl("annotate", "pod", removed, IN, cost)
                kubectl("scale", "deployment/engine", IN, "--replicas=1")
                waiting, running = _queue_at_sigterm(forwards[removed], logs[removed])
                print(
                    f"told to stop with {waiting:g} waiting and {running:g} running, "
                    f"{time.monotonic() - chosen:.0f} s after it was chosen"
                )
                wait_until(
                    "the removed engine to be gone", lambda: _is_gone(removed), 90
                )
                logs[removed].to_its_end()
                # The drain is over, so the rest of the jobs need not be slow.
                [kept] = [f for name, f in forwards.items() if name != removed]
                slow_engine(kept, "0s")
                ended = [finished_job(client, job_id, 400) for job_id in jobs]

            outcomes = [job["status"] for job in ended]
            print(f"the jobs ended {outcomes}")
            log = logs[removed]()
            for line in log.splitlines():
                if any(w in line for w in (_SIGTERM, _DRAINING, _DRAINED, "Drain")):
                    print(line)
            # The jobs first: one that did not succeed is a defect, however deep
            # the queue was.
            assert outcomes == ["succeeded"] * len(jobs), ended
            # Far more than one answer's time covers: two at once, and more than
            # four waiting, take over 7 s, longer than the resends' usual waits.
            # The gauge of those running can be wrong (docs/simulator.md).
            assert waiting > 4, (
                f"precondition not reached: {waiting:g} requests waited at the removed "
                "engine when it was told to stop, and more than 4 are needed. Every "
                "job succeeded, but this run shows nothing about a deep queue."
            )
            # Told to stop, it waited for its requests and then closed its server,
            # within its 30 s.
            for line in (_SIGTERM, _DRAINING, _DRAINED):
                assert line in log, line
            assert "Drain timed out" not in log
        finally:
            # New pods, at the overlay's own latency.
            scale("deployment/engine", 0)
            scale("deployment/engine", 1)
