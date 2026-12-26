"""The delivery over Modal's function calls (C173, C188), through stand-ins that
answer as ``modal`` 1.7.1 does (C180). Nothing here contacts Modal."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import modal
import pytest
from grpclib.exceptions import StreamTerminatedError
from modal.exception import (
    ConnectionError as ModalConnectionError,
)
from modal.exception import (
    ExecutionError,
    FunctionCallError,
    FunctionTimeoutError,
    InternalFailure,
    OutputExpiredError,
    RemoteError,
    ServiceError,
)

from asgi_support import send
from delivery_support import Call, Parse, Stats
from fake_dict import FakeDict
from slm_ocr_contract.suite.documents import (
    MULTIPART,
    document_part,
    fixture,
    multipart,
)
from slm_ocr_modal.target.backstop import current_record, sweep
from slm_ocr_modal.target.delivery import ModalDelivery, ParseCallError
from slm_ocr_modal.target.http import create_app
from slm_ocr_modal.target.jobs import JobStatus
from slm_ocr_modal.target.settings import Settings
from slm_ocr_modal.target.store import JOB_TTL, Store

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
DOCUMENT = fixture("one-page.pdf")
JOB = "0b6a3f0e-8f53-4f43-9c1e-2a1f0f6d9d11"


class Target:
    """The application over the store and the delivery over function calls."""

    def __init__(self) -> None:
        self.now = NOW
        self.dictionary = FakeDict()
        self.store = Store(self.dictionary, clock=lambda: self.now)
        self.parse = Parse()
        self.call = Call()
        self.asked: list[str] = []
        self.delivery = ModalDelivery(self.parse, self.calls)
        self.app = create_app(
            self.store, self.delivery, Settings(), clock=lambda: self.now
        )

    def calls(self, call_id: str) -> Call:
        self.asked.append(call_id)
        return self.call

    def submit(self) -> str:
        response = send(
            self.app,
            "POST",
            "/v1/jobs",
            multipart(document_part(DOCUMENT)),
            {"content-type": MULTIPART},
        )
        assert response.status_code == 202, response.text
        return response.json()["job_id"]

    def read(self, job_id: str) -> httpx.Response:
        return send(self.app, "GET", f"/v1/jobs/{job_id}")


def a_job(target: Target) -> str:
    """A job with its document and its call's ID, as ``api`` leaves it."""
    target.store.create(JOB)
    target.store.write_document(JOB, DOCUMENT)
    target.store.write_call(JOB, "fc-1")
    return JOB


def test_a_spawn_answers_the_call_s_id() -> None:
    parse = Parse()

    assert ModalDelivery(parse).spawn(JOB) == f"fc-{JOB}"
    assert parse.spawned == [JOB]


def test_the_unfinished_jobs_are_those_waiting_and_those_running() -> None:
    parse = Parse(Stats(backlog=3, num_running_inputs=2))

    assert ModalDelivery(parse).unfinished() == 5


def test_a_call_still_running_has_not_ended() -> None:
    target = Target()
    target.call.raises = TimeoutError()

    assert target.delivery.call_ended("fc-1") is False
    assert target.asked == ["fc-1"]
    # A poll, which does not wait.
    assert target.call.asked == [0]


ENDED = [
    None,
    OutputExpiredError(),
    FunctionTimeoutError("the timeout passed"),
    InternalFailure("lost"),
    FunctionCallError("raised"),
    RemoteError("raised"),
    ExecutionError("cannot be deserialised"),
    ParseCallError("StoreUnavailableError"),
]


@pytest.mark.parametrize("raised", ENDED, ids=lambda error: type(error).__name__)
def test_a_call_that_returned_or_failed_has_ended(
    raised: BaseException | None,
) -> None:
    target = Target()
    target.call.raises = raised

    assert target.delivery.call_ended("fc-1") is True


NOT_MADE = [
    ModalConnectionError("unreachable"),
    ServiceError("unavailable"),
    StreamTerminatedError("lost"),
    OSError("reset"),
]


@pytest.mark.parametrize("raised", NOT_MADE, ids=lambda error: type(error).__name__)
def test_a_poll_that_could_not_be_made_raises(raised: BaseException) -> None:
    target = Target()
    target.call.raises = raised

    with pytest.raises(type(raised)):
        target.delivery.call_ended("fc-1")


def test_a_job_whose_call_is_still_running_is_answered_as_recorded() -> None:
    target = Target()
    a_job(target)
    target.call.raises = TimeoutError()

    response = target.read(JOB)

    assert response.json()["status"] == "queued"


@pytest.mark.parametrize(
    "raised",
    [e for e in ENDED if e is not None],
    ids=lambda error: type(error).__name__,
)
def test_a_job_whose_call_ended_unrecorded_fails_without_internal_detail(
    raised: BaseException,
) -> None:
    target = Target()
    a_job(target)
    target.call.raises = raised

    body = target.read(JOB).json()

    assert body["status"] == "failed"
    assert body["error"] == {
        "code": "processing_failed",
        "message": "The job ended without an outcome. Submit the document again.",
    }
    assert str(raised) not in body["error"]["message"] or not str(raised)


@pytest.mark.parametrize("raised", NOT_MADE[:2], ids=lambda e: type(e).__name__)
def test_a_job_whose_poll_could_not_be_made_is_left_as_recorded(
    raised: BaseException,
) -> None:
    target = Target()
    a_job(target)
    target.call.raises = raised

    assert target.read(JOB).json()["status"] == "queued"
    assert target.store.read_ending(JOB) is None


def test_a_finished_job_is_answered_without_a_poll() -> None:
    target = Target()
    a_job(target)
    target.store.write_attempts(JOB, 1)
    target.store.finish_with_result(JOB, JobStatus.SUCCEEDED, b"{}")

    assert target.read(JOB).json()["status"] == "succeeded"
    assert target.asked == []


def test_a_parse_that_ends_the_job_before_the_call_s_id_is_written_stands() -> None:
    target = Target()

    def parse(job_id: str) -> None:
        target.store.write_attempts(job_id, 1)
        target.store.finish_with_result(job_id, JobStatus.SUCCEEDED, b"{}")

    target.parse.on_spawn = parse

    job_id = target.submit()

    record = target.store.read(job_id)
    assert record is not None
    assert (record.status, record.attempts) == (JobStatus.SUCCEEDED, 1)
    assert target.store.read_call(job_id) == f"fc-{job_id}"


def test_two_reads_of_an_ended_call_answer_one_ending() -> None:
    target = Target()
    a_job(target)
    target.call.raises = InternalFailure("lost")

    first = target.read(JOB).json()
    target.now += timedelta(seconds=10)
    second = target.read(JOB).json()

    assert first == second
    record = target.store.read(JOB)
    ending = target.store.read_ending(JOB)
    assert record == ending
    assert record is not None
    assert record.finished_at == NOW


# The sweep.


def a_delivery(ended: bool) -> ModalDelivery:
    return ModalDelivery(Parse(), lambda _: Call(None if ended else TimeoutError()))


def past_expiry(target: Target) -> None:
    target.now += JOB_TTL + timedelta(seconds=1)


def keys(target: Target) -> set[str]:
    return set(target.dictionary.values)


def test_the_sweep_deletes_every_expired_job_and_leaves_the_others() -> None:
    target = Target()
    target.store.create("done")
    target.store.fail("done", "no")
    target.store.create("never-spawned")
    past_expiry(target)
    target.store.create("new")

    sweep(target.store, a_delivery(ended=False))

    assert keys(target) == {"job:new"}


def test_the_sweep_leaves_an_expired_job_whose_call_runs() -> None:
    target = Target()
    a_job(target)
    past_expiry(target)

    sweep(target.store, a_delivery(ended=False))

    assert f"job:{JOB}" in keys(target)


def test_the_sweep_deletes_an_expired_job_whose_call_has_ended() -> None:
    target = Target()
    a_job(target)
    past_expiry(target)

    sweep(target.store, a_delivery(ended=True))

    assert keys(target) == set()


def test_the_sweep_goes_on_past_a_job_it_cannot_delete() -> None:
    target = Target()
    target.store.create("first")
    target.store.create("second")
    past_expiry(target)

    def fail_first(key: str) -> None:
        if key == "call:first":
            raise OSError("lost")

    target.dictionary.before_get = fail_first

    sweep(target.store, a_delivery(ended=True))

    assert keys(target) == {"job:first"}


def test_a_sweep_that_cannot_list_the_jobs_leaves_them_for_the_next() -> None:
    target = Target()
    target.store.create(JOB)
    past_expiry(target)
    target.dictionary.failure = OSError("lost")

    sweep(target.store, a_delivery(ended=True))

    target.dictionary.failure = None
    assert keys(target) == {f"job:{JOB}"}


def test_a_call_is_polled_by_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def from_id(call_id: str) -> Call:
        asked.append(call_id)
        return Call(TimeoutError())

    monkeypatch.setattr(modal.FunctionCall, "from_id", from_id)

    assert ModalDelivery(Parse()).call_ended("fc-1") is False
    assert asked == ["fc-1"]


def test_the_backstop_answers_none_for_a_job_that_is_not_there() -> None:
    target = Target()

    assert current_record(target.store, a_delivery(ended=True), "gone") is None


def test_work_at_the_start_that_fails_is_logged_and_the_application_starts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail() -> None:
        raise RuntimeError("https://engine.example")

    app = create_app(
        Store(FakeDict()), a_delivery(ended=True), Settings(), on_start=fail
    )

    async def start_and_stop() -> None:
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(start_and_stop())

    [record] = [r for r in caplog.records if r.message.startswith("the work")]
    assert vars(record)["error"] == "RuntimeError"
    assert "engine.example" not in caplog.text
