"""The Modal target's two images (C189), built with Docker from the steps Modal
would be given and run without Modal. `just test-modal-images` runs these, after
`just modal-images`; elsewhere they are skipped."""

import json
import os
import subprocess
import time
import uuid
from collections.abc import Generator
from pathlib import Path

import httpx
import pytest

import modal_images
from slm_ocr_modal.apps.target import SIMULATOR_COMMAND
from slm_ocr_modal.target.checker import ADDRESS_SPACE
from slm_ocr_modal.target.images import SIMULATOR_PROGRAM

ROOT = Path(__file__).resolve().parents[2]
DOCUMENT = ROOT / "contracts" / "examples" / "documents" / "one-page.pdf"
TARGET = modal_images.TAGS[modal_images.TARGET]
SIMULATOR = modal_images.TAGS[modal_images.SIMULATOR]

pytestmark = pytest.mark.skipif(
    not os.environ.get("SLM_OCR_TEST_MODAL_IMAGES"),
    reason="needs the built images: just modal-images, then just test-modal-images",
)


def _docker(*arguments: str, stdin: bytes | None = None) -> bytes:
    ran = subprocess.run(  # noqa: S603 - docker, on arguments from these tests
        ["docker", *arguments],  # noqa: S607 - whichever docker is installed
        input=stdin,
        capture_output=True,
        check=False,
        timeout=600,
    )
    if ran.returncode:
        pytest.fail(f"docker {' '.join(arguments)}: {ran.stderr.decode()}")
    return ran.stdout


def _run(
    image: str, *command: str, stdin: bytes | None = None, environment: str = ""
) -> bytes:
    """``command`` in a container of ``image``, with no network. ``environment``
    is one ``NAME=value`` a word."""
    variables = [word for each in environment.split() for word in ("--env", each)]
    return _docker(
        "run", "--rm", "--pull", "never", "--network", "none", "--interactive",
        *variables, image, *command,
        stdin=stdin,
    )  # fmt: skip


def test_the_checker_runs_in_the_target_s_image() -> None:
    answer = _run(
        TARGET,
        "slm-ocr-check-document",
        *("--page-limit", "500", "--cpu-seconds", "10"),
        *("--address-space", str(ADDRESS_SPACE)),
        stdin=DOCUMENT.read_bytes(),
    )

    assert json.loads(answer) == {"verdict": "accepted", "pages": 1}


def test_the_parse_process_passes_its_check_in_the_target_s_image() -> None:
    answer = _run(
        TARGET,
        "slm-ocr-parse-job",
        "--check-config",
        environment=(
            "SLM_OCR_ENGINE_URL=http://engine:8000 "
            "SLM_OCR_MODEL=test/recogniser SLM_OCR_PROFILE=glm-ocr"
        ),
    )

    assert json.loads(answer) == {"outcome": "ready"}


@pytest.fixture
def simulator() -> Generator[str]:
    """The simulator running in its image, as its function starts it; its URL."""
    name = f"slm-ocr-modal-simulator-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "--detach", "--pull", "never", "--name", name,
        "--publish", "127.0.0.1::8000", SIMULATOR, *SIMULATOR_COMMAND,
    )  # fmt: skip
    try:
        port = _docker("port", name, "8000/tcp").decode().split()[0]
        yield f"http://{port}"
    finally:
        _docker("rm", "--force", name)


def test_the_simulator_answers_in_its_image(simulator: str) -> None:
    deadline = time.monotonic() + 60
    while True:
        try:
            status = httpx.get(f"{simulator}/health", timeout=5).status_code
        except httpx.HTTPError:
            status = None
        if status == 200 or time.monotonic() > deadline:
            break
        time.sleep(0.2)

    assert status == 200
    models = httpx.get(f"{simulator}/v1/models", timeout=5).json()
    assert [model["id"] for model in models["data"]] == ["test/recogniser"]


def test_the_simulator_s_program_holds_the_modules_notice_lists() -> None:
    program = _run(SIMULATOR, "cat", SIMULATOR_PROGRAM)
    noticed = modal_images.noticed_modules(
        (ROOT / "NOTICE").read_text(encoding="utf-8")
    )

    listed = [module for modules in noticed.values() for module in modules]

    assert sorted(modal_images.go_modules(program)) == sorted(listed)
