"""What the bodies of the Modal target's functions do with their containers
(C172-C174, C178, C181), with the fake Dict and stand-ins for ``parse``'s
handle. Nothing here contacts Modal."""

import asyncio
import json
import logging
import pickle
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
import modal
import pytest

from delivery_support import Call, Parse
from fake_dict import FakeDict
from parse_program_support import answers_with_the_example
from slm_ocr.engine import EngineClient
from slm_ocr_contract.suite.documents import fixture
from slm_ocr_modal.apps.target import Options
from slm_ocr_modal.target import functions
from slm_ocr_modal.target.delivery import ParseCallError
from slm_ocr_modal.target.jobs import JobStatus
from slm_ocr_modal.target.store import JOB_TTL, Store
from slm_ocr_worker import logs as worker_logs

JOB = "0b6a3f0e-8f53-4f43-9c1e-2a1f0f6d9d11"
DOCUMENT = fixture("one-page.pdf")
# Far ahead of the clock of the machine that runs these, which ``api`` reads: a
# deadline that has passed would have it take no document.
NOW = datetime(2100, 1, 1, 12, 0, tzinfo=UTC)
STOP_AT = NOW + timedelta(minutes=27)
ENGINE_URL = "https://workspace--app-serve.modal.run"
TOKEN = "planted-proxy-token"  # noqa: S105 - a planted value
SECRET = f"Modal-Key: {TOKEN}\nModal-Secret: {TOKEN}"
REPOSITORY = Path(__file__).parents[3]


def environment(engine: str = "vllm-glm-ocr", **more: str) -> dict[str, str]:
    """A function's environment, as the app gives it."""
    options = Options(engine, "slm-ocr-target-jobs-1", STOP_AT)
    return options.environment() | {"SLM_OCR_ENGINE_HEADERS": SECRET} | more


@pytest.fixture
def dictionary(monkeypatch: pytest.MonkeyPatch) -> FakeDict:
    """The session's Dict, as a function opens it."""
    fake = FakeDict()
    opened: list[str] = []

    def jobs_dictionary(name: str) -> FakeDict:
        opened.append(name)
        assert name == "slm-ocr-target-jobs-1"
        return fake

    monkeypatch.setattr(functions, "jobs_dictionary", jobs_dictionary)
    return fake


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> Iterator[StringIO]:
    """What the functions log once they have configured their logs, which is
    checked and then left to the tests'."""
    stream = StringIO()
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    configured = worker_logs.configure

    def configure() -> None:
        configured(stream)

    monkeypatch.setattr(worker_logs, "configure", configure)
    yield stream
    root.handlers[:] = handlers
    root.setLevel(level)


async def engine_url() -> str:
    """The engine's web URL, as its handle answers it."""
    return ENGINE_URL


def queued(fake: FakeDict, at: datetime = NOW) -> Store:
    store = Store(fake, clock=lambda: at)
    store.create(JOB)
    store.write_document(JOB, DOCUMENT)
    return store


@pytest.fixture
def parse_program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A parse program on ``PATH``; the file of what it was given."""
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    return answers_with_the_example(tmp_path)


def ready(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The engine answers ready, without being there; the URLs it was asked
    at."""
    asked: list[str] = []

    async def wait_until_ready(client: Any, *, timeout: float, interval: float) -> None:
        asked.append(str(client._http.base_url).rstrip("/"))  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(EngineClient, "wait_until_ready", wait_until_ready)
    return asked


@pytest.mark.skipif(not hasattr(__import__("os"), "killpg"), reason="needs POSIX")
@pytest.mark.parametrize(
    ("engine", "model"),
    [("vllm-glm-ocr", "zai-org/GLM-OCR"), ("simulator", "test/recogniser")],
)
def test_the_parse_is_pointed_at_the_engine_s_url_and_recogniser(
    engine: str,
    model: str,
    dictionary: FakeDict,
    parse_program: Path,
    logs: StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = ready(monkeypatch)
    store = queued(dictionary, datetime.now(UTC))
    environ = environment(engine, PATH=str(parse_program.parent)) | {
        "SLM_OCR_TARGET_STOP_AT": (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    }

    asyncio.run(functions.parse_job(JOB, environ, engine_url=engine_url))

    record = store.read(JOB)
    assert record is not None
    assert record.status is JobStatus.SUCCEEDED
    given = json.loads(parse_program.read_text())
    assert given["SLM_OCR_ENGINE_URL"] == ENGINE_URL
    assert given["SLM_OCR_MODEL"] == model
    assert given["SLM_OCR_PROFILE"] == "glm-ocr"
    assert given["SLM_OCR_ENGINE_HEADERS"] == SECRET
    assert asked == [ENGINE_URL]
    assert logs.getvalue()
    for line in logs.getvalue().splitlines():
        assert json.loads(line)["timestamp"]
        assert TOKEN not in line
        assert ENGINE_URL not in line


def test_a_parse_that_ends_in_an_error_raises_the_one_error_it_lets_out(
    dictionary: FakeDict, logs: StringIO
) -> None:
    dictionary.failure = OSError(f"lost, at {ENGINE_URL}")

    with pytest.raises(ParseCallError) as raised:
        asyncio.run(functions.parse_job(JOB, environment(), engine_url=engine_url))

    assert str(raised.value) == "StoreUnavailableError"
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    # What Modal pickles to hand it to the poll.
    assert str(pickle.loads(pickle.dumps(raised.value))) == str(raised.value)  # noqa: S301
    assert "StoreUnavailableError" in logs.getvalue()
    assert ENGINE_URL not in logs.getvalue()


def test_a_parse_with_settings_it_cannot_use_raises_the_same_error(
    dictionary: FakeDict, logs: StringIO
) -> None:
    environ = environment(SLM_OCR_TARGET_EXTRA_ENGINE_HEADERS="Authorization: x")
    environ["SLM_OCR_TARGET_ENGINE"] = "simulator"

    with pytest.raises(ParseCallError, match="SettingsError"):
        asyncio.run(functions.parse_job(JOB, environ, engine_url=engine_url))


def test_the_api_serves_the_jobs_of_the_session_s_dict(
    dictionary: FakeDict, logs: StringIO, tmp_path: Path
) -> None:
    parse = Parse()
    app = functions.api_app(environment(), parse=parse)

    async def submit() -> httpx.Response:
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://target"
        ) as client:
            return await client.post("/v1/jobs", files={"document": DOCUMENT})

    response = asyncio.run(submit())

    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert parse.spawned == [job_id]
    assert f"job:{job_id}" in dictionary.values
    assert logs.getvalue()


def test_the_api_sweeps_when_it_starts(dictionary: FakeDict, logs: StringIO) -> None:
    queued(dictionary, datetime.now(UTC) - JOB_TTL - timedelta(seconds=1))
    app = functions.api_app(environment(), parse=Parse())

    async def start_and_stop() -> None:
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(start_and_stop())

    assert dictionary.values == {}


def sweep_at(at: datetime, stopped: list[str]) -> None:
    functions.sweep_jobs(
        environment(),
        parse=Parse(),
        stop_app=lambda: stopped.append("stopped"),
        calls=lambda _: Call(TimeoutError()),
        clock=lambda: at,
    )


def test_the_sweep_leaves_the_app_running_before_the_deadline(
    dictionary: FakeDict, logs: StringIO
) -> None:
    stopped: list[str] = []
    queued(dictionary, NOW - JOB_TTL - timedelta(seconds=1))

    sweep_at(STOP_AT - timedelta(seconds=1), stopped)

    assert stopped == []
    assert dictionary.values == {}


def test_the_sweep_stops_the_app_from_the_deadline(
    dictionary: FakeDict, logs: StringIO
) -> None:
    stopped: list[str] = []

    sweep_at(STOP_AT, stopped)

    assert stopped == ["stopped"]


def test_a_stop_that_fails_is_logged_and_the_sweep_returns(
    dictionary: FakeDict, logs: StringIO
) -> None:
    def refused() -> None:
        raise PermissionError(f"not from in here, {TOKEN}")

    functions.sweep_jobs(
        environment(), parse=Parse(), stop_app=refused, clock=lambda: STOP_AT
    )

    assert "PermissionError" in logs.getvalue()
    assert TOKEN not in logs.getvalue()


def test_the_sweep_reads_the_clock_of_its_container(
    dictionary: FakeDict, logs: StringIO
) -> None:
    stopped: list[str] = []
    past = {"SLM_OCR_TARGET_STOP_AT": "2000-01-01T00:00:00+00:00"}

    functions.sweep_jobs(
        environment() | past,
        parse=Parse(),
        stop_app=lambda: stopped.append("stopped"),
    )

    assert stopped == ["stopped"]


def test_the_jobs_dictionary_is_the_session_s_named_dict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[tuple[str, dict[str, Any]]] = []
    fake = FakeDict()

    def from_name(name: str, **given: Any) -> FakeDict:
        opened.append((name, given))
        return fake

    monkeypatch.setattr(modal.Dict, "from_name", from_name)

    assert functions.jobs_dictionary("slm-ocr-target-jobs-1") is fake
    # Not created here: the launcher creates it before the app runs.
    assert opened == [("slm-ocr-target-jobs-1", {})]


def test_the_simulator_s_recogniser_is_the_one_it_serves() -> None:
    config = (REPOSITORY / "simulator" / "config.yaml").read_text()

    assert f"\nmodel: {functions.SIMULATOR_MODEL}\n" in config
