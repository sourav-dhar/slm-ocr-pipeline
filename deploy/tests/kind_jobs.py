"""Jobs on the kind cluster, as the tests submit them and watch the workers take
them."""

import json
import os
import subprocess
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
from typing import Any

import httpx
from pypdf import PdfReader, PdfWriter

from kind_support import (
    Pending,
    pending_entries,
    pods,
    port_forward,
    unfinished,
    wait_until,
)
from slm_kube import ROOT

DOCUMENTS = ROOT / "contracts" / "examples" / "documents"
SUITE = ROOT / "contract-suite" / "src" / "slm_ocr_contract" / "suite"


def run_contract_suite(
    url: str,
    environment: Mapping[str, str] | None = None,
    key: str | None = None,
) -> None:
    """The contract suite against the target at ``url``, a kind cluster's, with
    ``environment`` added to this one; it fails unless every test passes. With
    ``key``, every request carries it as ``Authorization: Bearer``, as the
    gateway asks: the suite reads it from ``SLM_OCR_CONTRACT_HEADERS``, so it
    is on no command line, and hides it in what it prints. The options that this
    run's ``PYTEST_ADDOPTS`` adds, such as a CI job's selection of tests, are
    not passed on to it."""
    inherited = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    bearer = {"SLM_OCR_CONTRACT_HEADERS": f"Authorization: Bearer {key}"} if key else {}
    ran = subprocess.run(  # noqa: S603 - this interpreter, on the suite
        [
            sys.executable,
            "-m",
            "pytest",
            str(SUITE),
            "--no-cov",
            "--verbose",
            "-rP",
            "-p",
            "no:cacheprovider",
            f"--base-url={url}",
            "--expect-outcome=succeeded",
            "--page-limit=500",
            "--require-unfinished",
            "--poll-interval=0.5",
        ],
        cwd=ROOT,
        env=inherited | bearer | dict(environment or {}),
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    print(ran.stdout[-20_000:])
    assert ran.returncode == 0, ran.stderr


@contextmanager
def api_client() -> Generator[httpx.Client]:
    """A client of the API, through its Service."""
    with (
        port_forward("service/api", 8080) as url,
        httpx.Client(base_url=url, timeout=120) as client,
    ):
        yield client


def submit(client: httpx.Client, document: bytes) -> str:
    response = client.post("/v1/jobs", files={"document": ("document", document)})
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def finished_job(client: httpx.Client, job_id: str, timeout: float = 180) -> Any:
    """The job once it has ended."""

    def ended() -> Any:
        job = client.get(f"/v1/jobs/{job_id}").json()
        return job if job["status"] in ("succeeded", "partial", "failed") else None

    return wait_until(f"job {job_id} to finish", ended, timeout)


def seconds(job: Any) -> float:
    """How long the job ran, from the times of its record."""
    started, finished = (
        datetime.fromisoformat(job[name]) for name in ("started_at", "finished_at")
    )
    return (finished - started).total_seconds()


def two_pages() -> bytes:
    return (DOCUMENTS / "two-page-text.pdf").read_bytes()


def four_pages() -> bytes:
    """The two pages of text twice: 20 requests to the slowed engine, which takes
    two at once, so 15 s or more, and a result of about 1.6 MiB, within the 2 MiB
    that the kind workers keep (the simulator echoes each image back)."""
    pages = PdfReader(BytesIO(two_pages())).pages
    writer = PdfWriter()
    for _ in range(2):
        for page in pages:
            writer.add_page(page)
    written = BytesIO()
    writer.write(written)
    return written.getvalue()


def log_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


def logged(text: str, message: str, job_id: str) -> list[dict[str, Any]]:
    return [
        line
        for line in log_lines(text)
        if line.get("message") == message and line.get("job_id") == job_id
    ]


def drained() -> bool | None:
    """Whether the job stream holds no job."""
    return True if unfinished() == (0, 0) else None


def one_pod(app: str) -> str:
    [found] = pods(app)
    return found["metadata"]["name"]


def holder(timeout: float = 60) -> Pending:
    """The one job's entry, once a worker holds it."""

    def held() -> Pending | None:
        entries = pending_entries()
        return entries[0] if entries else None

    return wait_until("a worker to take the job", held, timeout, every=0.1)


def pod_of(consumer: str) -> str:
    """The pod of a worker's consumer name, ``<hostname>-<pid>-<8 hex>``."""
    return consumer.rsplit("-", 2)[0]
