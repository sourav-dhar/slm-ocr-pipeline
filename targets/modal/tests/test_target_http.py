"""The Modal target's HTTP application (C173, C175, C181, C188), over ASGI, with
the fake Dict and a delivery that answers as it is told.

The contract suite covers the contract over real HTTP, in CI's
``contract-modal-local`` job; here is what it cannot set up."""

import asyncio
import json
import logging
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, MutableMapping
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from modal.exception import ConnectionError as ModalConnectionError
from starlette.applications import Starlette

from asgi_support import send
from fake_dict import FakeDict
from slm_ocr_contract.suite.checks import check_response
from slm_ocr_contract.suite.documents import (
    BODY_ALLOWANCE,
    DOCUMENT_LIMIT,
    MULTIPART,
    Part,
    document_part,
    fixture,
    multipart,
    png_of_size,
)
from slm_ocr_modal.target.checker import Checker, NoVerdictError
from slm_ocr_modal.target.http import create_app
from slm_ocr_modal.target.jobs import JobStatus
from slm_ocr_modal.target.settings import Settings
from slm_ocr_modal.target.store import Store
from slm_ocr_worker.logs import JsonFormatter

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
DOCUMENT = fixture("one-page.pdf")
SUBMISSION = multipart(document_part(DOCUMENT))
RESULT = b'{"a result": "as parse wrote it"}'
EXAMPLES = Path(__file__).resolve().parents[3] / "contracts" / "examples" / "http"
STAND_IN = Path(__file__).with_name("stand_in_checker.py")
posix = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no signals")


class Delivery:
    """A delivery that answers as it is told, and records what it was asked."""

    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.polled: list[str] = []
        self.waiting = 0
        # Whether a call has ended.
        self.ended = False
        # What an operation raises, by its name.
        self.failures: dict[str, Exception] = {}
        # Called in `spawn`, before it answers.
        self.on_spawn: Callable[[str], None] = lambda job_id: None

    def _fail(self, operation: str) -> None:
        if operation in self.failures:
            raise self.failures[operation]

    def spawn(self, job_id: str) -> str:
        self._fail("spawn")
        self.on_spawn(job_id)
        self.spawned.append(job_id)
        return f"fc-{job_id}"

    def call_ended(self, call_id: str) -> bool:
        self.polled.append(call_id)
        self._fail("call_ended")
        return self.ended

    def unfinished(self) -> int:
        self._fail("unfinished")
        return self.waiting


class Target:
    """The application and what stands behind it."""

    def __init__(self, checker: Checker | None = None, **settings: Any) -> None:
        self.now = NOW
        self.dictionary = FakeDict()
        self.store = Store(self.dictionary, clock=lambda: self.now)
        self.delivery = Delivery()
        self.app = create_app(
            self.store,
            self.delivery,
            Settings(**settings),
            checker=checker,
            clock=lambda: self.now,
        )

    def send(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return send(self.app, method, path, body, headers)

    def submit(self, body: bytes = SUBMISSION) -> httpx.Response:
        return self.send("POST", "/v1/jobs", body, {"content-type": MULTIPART})

    def accepted(self) -> str:
        response = self.submit()
        assert response.status_code == 202, response.text
        return response.json()["job_id"]

    def read(self, job_id: str) -> httpx.Response:
        return self.send("GET", f"/v1/jobs/{job_id}")

    def result(self, job_id: str) -> httpx.Response:
        return self.send("GET", f"/v1/jobs/{job_id}/result")


def assert_problem(
    response: httpx.Response, method: str, path: str, status: int, code: str
) -> None:
    body = check_response(response, method, path)
    assert (response.status_code, body["code"]) == (status, code), body


def assert_not_accepted(response: httpx.Response, status: int, code: str) -> None:
    assert_problem(response, "post", "/v1/jobs", status, code)


@pytest.fixture
def logs() -> Iterator[StringIO]:
    """Every line logged, at any level, as the target writes it."""
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield stream
    root.removeHandler(handler)
    root.setLevel(level)


def lines(logs: StringIO) -> list[dict[str, Any]]:
    """The target's own lines: the test's client writes lines too."""
    written = [json.loads(line) for line in logs.getvalue().splitlines()]
    return [line for line in written if line["target"].startswith("slm_ocr_modal")]


# Submitting.


def test_an_accepted_document_is_queued_stored_and_spawned() -> None:
    target = Target()
    held: list[bytes | None] = []
    # The document is there for the job's function before it is spawned.
    target.delivery.on_spawn = lambda job_id: held.append(
        target.store.read_document(job_id)
    )

    response = target.submit()

    body = check_response(response, "post", "/v1/jobs")
    job_id = body["job_id"]
    assert (response.status_code, body["status"]) == (202, "queued")
    assert response.headers["location"] == f"jobs/{job_id}"
    assert held == [DOCUMENT]
    assert target.delivery.spawned == [job_id]
    assert target.store.read_call(job_id) == f"fc-{job_id}"
    assert target.dictionary.written == [
        f"job:{job_id}",
        f"document:{job_id}",
        f"call:{job_id}",
    ]


def test_each_job_gets_a_random_uuid() -> None:
    target = Target()

    first, second = target.accepted(), target.accepted()

    assert first != second
    assert [len(job_id.split("-")) for job_id in (first, second)] == [5, 5]


def test_a_body_over_the_allowance_is_refused_without_its_fields_being_read() -> None:
    target = Target()
    # Read, its two documents would be 400.
    body = multipart(
        document_part(bytes(BODY_ALLOWANCE)), document_part(b"a second one")
    )

    response = target.submit(body)

    assert_not_accepted(response, 413, "document_too_large")
    assert target.dictionary.written == []


def test_a_body_of_the_allowance_is_judged_by_its_fields() -> None:
    target = Target()
    document = document_part(png_of_size(DOCUMENT_LIMIT))
    padding = BODY_ALLOWANCE - len(multipart(Part("padding", b""), document))
    body = multipart(Part("padding", b"x" * padding), document)
    assert len(body) == 10_551_296

    assert target.submit(body).status_code == 202


# Without coverage, whose tracer slows the parser's loop over each byte some fifty
# times, so that the bound would measure the tracer. Other tests cover the lines.
@pytest.mark.no_cover
def test_a_body_of_many_small_parts_does_not_hold_up_a_status_read() -> None:
    target = Target()
    job_id = target.accepted()
    # About 190,000 empty fields, as many as the allowance holds, then a document.
    field = b'--b\r\nContent-Disposition: form-data; name="a"\r\n\r\n\r\n'
    end = (
        b'--b\r\nContent-Disposition: form-data; name="document"; filename="a"'
        b"\r\n\r\n" + DOCUMENT + b"\r\n--b--\r\n"
    )
    count = (BODY_ALLOWANCE - len(end)) // len(field)
    body = field * count + end
    assert count > 150_000
    headers = {"content-type": "multipart/form-data; boundary=b"}

    async def run() -> tuple[int, list[float]]:
        transport = httpx.ASGITransport(target.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            submission = asyncio.create_task(
                c.post("/v1/jobs", content=body, headers=headers)
            )
            waits: list[float] = []
            while not submission.done():
                asked = time.perf_counter()
                assert (await c.get(f"/v1/jobs/{job_id}")).status_code == 200
                waits.append(time.perf_counter() - asked)
            return (await submission).status_code, waits

    status, waits = asyncio.run(run())

    assert status == 202
    # Parsed in one go, the body holds the event loop for well over a second.
    assert max(waits) < 0.5


@pytest.mark.parametrize(
    ("body", "content_type", "code"),
    [
        (multipart(), MULTIPART, "missing_document"),
        (multipart(Part("file", DOCUMENT, "a.pdf")), MULTIPART, "missing_document"),
        (multipart(Part("document", DOCUMENT)), MULTIPART, "missing_document"),
        (SUBMISSION, "application/pdf", "missing_document"),
        (SUBMISSION, "multipart/form-data", "missing_document"),
        (b"not multipart at all", MULTIPART, "missing_document"),
        # The document part is whole, but the body never ends.
        (
            multipart(document_part(DOCUMENT), Part("note", b"n"))[:-60],
            MULTIPART,
            "missing_document",
        ),
        (
            multipart(document_part(DOCUMENT), Part("document", b"a field")),
            MULTIPART,
            "multiple_documents",
        ),
    ],
    ids=[
        "no-parts",
        "other-name",
        "a-field",
        "not-multipart",
        "no-boundary",
        "malformed",
        "cut-off",
        "two-documents",
    ],
)
def test_a_request_that_does_not_carry_one_document_is_refused(
    body: bytes, content_type: str, code: str
) -> None:
    target = Target()

    response = target.send("POST", "/v1/jobs", body, {"content-type": content_type})

    assert_not_accepted(response, 400, code)
    assert target.dictionary.written == []


# The API's rule: its parser reads no part header that holds a control character
# other than the tab (docs/api.md, "Submitting a document").
@pytest.mark.parametrize(
    "parts",
    [
        (Part("document", DOCUMENT, "a\x00.pdf"),),
        (Part("document", DOCUMENT, "a\x01.pdf"),),
        (Part("document", DOCUMENT, "a\x7f.pdf"),),
        (Part("document", DOCUMENT, "a\n.pdf"),),
        (Part("note\x1f", b"n"), document_part(DOCUMENT)),
        (document_part(DOCUMENT), Part("note", b"n", media_type="text/\x0b")),
    ],
    ids=["nul", "soh", "del", "line-feed", "another-parts-name", "another-header"],
)
def test_a_part_header_with_a_control_character_is_refused(
    parts: tuple[Part, ...],
) -> None:
    target = Target()

    response = target.submit(multipart(*parts))

    assert_not_accepted(response, 400, "missing_document")
    assert target.dictionary.written == []


def test_a_part_header_may_hold_a_tab() -> None:
    part = Part("document", DOCUMENT, "a\tb.pdf")

    assert Target().submit(multipart(part)).status_code == 202


def test_a_request_with_no_content_type_is_missing_a_document() -> None:
    assert_not_accepted(
        Target().send("POST", "/v1/jobs", SUBMISSION), 400, "missing_document"
    )


def test_a_document_of_the_limit_is_never_written_to_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What a spooled file does when it moves from memory to disk.
    rolled: list[object] = []
    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover", rolled.append)

    response = Target().submit(multipart(document_part(png_of_size(DOCUMENT_LIMIT))))

    assert response.status_code == 202
    assert rolled == []


def test_a_document_over_10_mib_is_too_large_before_it_is_checked() -> None:
    target = Target(Checker(page_limit=1, command=("no-such-checker",)))

    response = target.submit(multipart(document_part(bytes(DOCUMENT_LIMIT + 1))))

    assert_not_accepted(response, 413, "document_too_large")


def _verdict(code: str) -> str:
    return f'answer={{"verdict": "{code}", "message": "why"}}'


# Each ending of a check, as docs/api.md maps it ("Document checks").
@pytest.mark.parametrize(
    ("ending", "status", "code"),
    [
        (_verdict("document_too_large"), 413, "document_too_large"),
        (_verdict("unsupported_document_type"), 415, "unsupported_document_type"),
        # Among them an allocation over the address-space cap.
        (_verdict("unreadable_document"), 422, "unreadable_document"),
        (_verdict("too_many_pages"), 422, "too_many_pages"),
        ("wait=/nowhere/at/all", 503, "service_unavailable"),
        ("exit=1", 503, "service_unavailable"),
        ("answer=something else", 503, "service_unavailable"),
        pytest.param("signal=SIGXCPU", 422, "unreadable_document", marks=posix),
        pytest.param("signal=SIGSEGV", 422, "unreadable_document", marks=posix),
        pytest.param("signal=SIGBUS", 422, "unreadable_document", marks=posix),
        pytest.param("signal=SIGABRT", 422, "unreadable_document", marks=posix),
        pytest.param("signal=SIGFPE", 422, "unreadable_document", marks=posix),
        pytest.param("signal=SIGILL", 422, "unreadable_document", marks=posix),
        pytest.param("signal=SIGTRAP", 422, "unreadable_document", marks=posix),
        pytest.param("signal=SIGKILL", 503, "service_unavailable", marks=posix),
    ],
)
def test_the_checkers_ending_decides_the_answer(
    ending: str, status: int, code: str
) -> None:
    checker = Checker(page_limit=1, command=(sys.executable, str(STAND_IN), ending))
    target = Target(checker)

    response = target.submit()

    assert_not_accepted(response, status, code)
    assert target.dictionary.written == []
    assert target.delivery.spawned == []


def test_no_answer_within_the_time_limit_is_an_unreadable_document(
    tmp_path: Path,
) -> None:
    command = (sys.executable, str(STAND_IN), f"wait={tmp_path}")
    target = Target(Checker(page_limit=1, command=command, time_limit=0.2))

    assert_not_accepted(target.submit(), 422, "unreadable_document")


def test_a_checker_that_cannot_be_started_is_unavailable(logs: StringIO) -> None:
    target = Target(Checker(page_limit=1, command=("no-such-checker",)))

    assert_not_accepted(target.submit(), 503, "service_unavailable")
    assert [line["level"] for line in lines(logs)] == ["ERROR"]


@pytest.mark.parametrize(
    ("name", "status", "code"),
    [
        ("text-named.pdf", 415, "unsupported_document_type"),
        ("encrypted.pdf", 422, "unreadable_document"),
        ("two-page-text.pdf", 422, "too_many_pages"),
    ],
)
def test_the_real_checker_judges_with_the_targets_page_limit(
    name: str, status: int, code: str
) -> None:
    target = Target(page_limit=1)

    response = target.submit(multipart(document_part(fixture(name))))

    assert_not_accepted(response, status, code)


@pytest.mark.parametrize(
    ("document", "example"),
    [
        (bytes(DOCUMENT_LIMIT + 1), "problem-document-too-large.json"),
        (fixture("encrypted.pdf"), "problem-unreadable-document.json"),
    ],
    ids=["413", "422"],
)
def test_a_refusal_has_the_title_the_contracts_examples_give_it(
    document: bytes, example: str
) -> None:
    response = Target().submit(multipart(document_part(document)))

    expected = json.loads((EXAMPLES / example).read_bytes())
    assert (response.status_code, response.json()["title"]) == (
        expected["status"],
        expected["title"],
    )


@pytest.mark.parametrize(("waiting", "status"), [(1, 202), (2, 503), (3, 503)])
def test_at_the_limit_of_unfinished_jobs_a_submission_is_refused(
    waiting: int, status: int
) -> None:
    target = Target(max_unfinished=2)
    target.delivery.waiting = waiting

    response = target.submit()

    assert response.status_code == status
    check_response(response, "post", "/v1/jobs")
    assert bool(target.dictionary.written) == (status == 202)


def test_submissions_at_once_do_not_pass_the_limit_together() -> None:
    target = Target(max_unfinished=1)
    second: list[int] = []
    spawning = threading.Event()
    answered = threading.Event()

    def hold(job_id: str) -> None:
        spawning.set()
        assert answered.wait(30)

    target.delivery.on_spawn = hold

    async def run() -> int:
        transport = httpx.ASGITransport(target.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            headers = {"content-type": MULTIPART}
            first = asyncio.create_task(
                c.post("/v1/jobs", content=SUBMISSION, headers=headers)
            )
            assert await asyncio.to_thread(spawning.wait, 30)
            # The delivery does not count the first yet.
            second.append(
                (
                    await c.post("/v1/jobs", content=SUBMISSION, headers=headers)
                ).status_code
            )
            answered.set()
            return (await first).status_code

    assert asyncio.run(run()) == 202
    assert second == [503]
    # Its turn is given back.
    target.delivery.on_spawn = lambda job_id: None
    assert target.submit().status_code == 202


class SlowCount(Delivery):
    """Counts what was spawned. The count the second submission asks for is taken
    while the first is being written, and comes back after it was answered."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = 0
        self.asking = threading.Lock()
        self.second_counted = threading.Event()
        self.first_answered = threading.Event()

    def unfinished(self) -> int:
        with self.asking:
            self.asked += 1
            turn, count = self.asked, len(self.spawned)
        if turn == 1:
            assert self.second_counted.wait(30)
        if turn == 2:
            self.second_counted.set()
            assert self.first_answered.wait(30)
        return count


def test_a_count_taken_before_a_job_was_spawned_does_not_miss_it() -> None:
    delivery = SlowCount()
    app = create_app(
        Store(FakeDict()), delivery, Settings(max_unfinished=1), clock=lambda: NOW
    )

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            headers = {"content-type": MULTIPART}
            submissions = [
                asyncio.create_task(
                    c.post("/v1/jobs", content=SUBMISSION, headers=headers)
                )
                for _ in range(2)
            ]
            await asyncio.wait(submissions, return_when=asyncio.FIRST_COMPLETED)
            delivery.first_answered.set()
            return sorted([(await each).status_code for each in submissions])

    assert asyncio.run(run()) == [202, 503]
    assert len(delivery.spawned) == 1


@pytest.mark.parametrize(
    ("after", "status"), [(timedelta(seconds=-1), 202), (timedelta(0), 503)]
)
def test_past_the_deadline_a_submission_is_refused_and_writes_nothing(
    after: timedelta, status: int
) -> None:
    target = Target(stop_at=NOW - after)

    response = target.submit()

    assert response.status_code == status
    check_response(response, "post", "/v1/jobs")
    assert bool(target.dictionary.written) == (status == 202)


# The contract's order: the request and its document are judged before the
# service says whether it takes documents now.
@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        (multipart(), 400, "missing_document"),
        (
            multipart(document_part(bytes(DOCUMENT_LIMIT + 1))),
            413,
            "document_too_large",
        ),
        (multipart(document_part(b"text")), 415, "unsupported_document_type"),
        (
            multipart(document_part(fixture("encrypted.pdf"))),
            422,
            "unreadable_document",
        ),
    ],
    ids=["400", "413", "415", "422"],
)
def test_a_bad_submission_gets_its_own_refusal_at_the_limit_and_past_the_deadline(
    body: bytes, status: int, code: str
) -> None:
    target = Target(max_unfinished=1, stop_at=NOW)
    target.delivery.waiting = 1

    assert_not_accepted(target.submit(body), status, code)


def test_a_count_that_fails_is_unavailable_and_writes_nothing() -> None:
    target = Target()
    target.delivery.failures["unfinished"] = ModalConnectionError("no")

    assert_not_accepted(target.submit(), 503, "service_unavailable")
    assert target.dictionary.written == []


@pytest.mark.parametrize("key", ["job:", "document:", "call:"])
def test_a_store_that_fails_is_unavailable_and_leaves_no_key(key: str) -> None:
    target = Target()

    def fail(written: str) -> None:
        if written.startswith(key):
            raise ModalConnectionError("no")

    target.dictionary.before_put = fail

    assert_not_accepted(target.submit(), 503, "service_unavailable")
    assert target.dictionary.values == {}


def test_a_spawn_that_fails_is_unavailable_and_leaves_no_key() -> None:
    target = Target()
    target.delivery.failures["spawn"] = ModalConnectionError("no")

    assert_not_accepted(target.submit(), 503, "service_unavailable")
    assert target.dictionary.values == {}


def test_keys_that_cannot_be_removed_are_logged_and_it_is_still_unavailable(
    logs: StringIO,
) -> None:
    target = Target()

    def fail(job_id: str) -> None:
        target.dictionary.failure = ModalConnectionError("no")
        raise ModalConnectionError("no")

    target.delivery.on_spawn = fail

    assert_not_accepted(target.submit(), 503, "service_unavailable")
    messages = [line["message"] for line in lines(logs) if "job_id" in line]
    assert messages == [
        "its keys were not removed",
        "the job was not accepted",
    ]


def test_an_id_that_names_a_job_already_is_unavailable_and_leaves_it() -> None:
    target = Target()
    taken: list[str] = []

    def take(key: str) -> None:
        taken.append(key)
        target.dictionary.values[key] = "another job's record"

    target.dictionary.before_put = take

    assert_not_accepted(target.submit(), 503, "service_unavailable")
    assert target.dictionary.values == {taken[0]: "another job's record"}
    assert target.delivery.spawned == []


# Reading.


def test_a_queued_job_is_read_from_its_record() -> None:
    target = Target()
    job_id = target.accepted()

    response = target.read(job_id)

    assert check_response(response, "get", "/v1/jobs/{job_id}") == {
        "job_id": job_id,
        "status": "queued",
        "created_at": "2026-12-26T12:00:00Z",
    }
    assert_problem(
        target.result(job_id),
        "get",
        "/v1/jobs/{job_id}/result",
        409,
        "job_not_finished",
    )


def test_a_running_job_has_no_result_yet() -> None:
    target = Target()
    job_id = target.accepted()
    target.store.write_attempts(job_id, 1)

    body = check_response(target.read(job_id), "get", "/v1/jobs/{job_id}")

    # Not the attempts or the expiry, which are the target's own.
    assert body == {
        "job_id": job_id,
        "status": "running",
        "created_at": "2026-12-26T12:00:00Z",
        "started_at": "2026-12-26T12:00:00Z",
    }
    assert_problem(
        target.result(job_id),
        "get",
        "/v1/jobs/{job_id}/result",
        409,
        "job_not_finished",
    )


@pytest.mark.parametrize("status", [JobStatus.SUCCEEDED, JobStatus.PARTIAL])
def test_a_finished_job_has_its_result_as_it_was_written(status: JobStatus) -> None:
    target = Target()
    job_id = target.accepted()
    target.store.write_attempts(job_id, 1)
    assert status in (JobStatus.SUCCEEDED, JobStatus.PARTIAL)
    target.store.finish_with_result(job_id, status, RESULT)

    body = check_response(target.read(job_id), "get", "/v1/jobs/{job_id}")
    result = target.result(job_id)

    assert body["status"] == status
    assert body["finished_at"] == "2026-12-26T12:00:00Z"
    assert (result.status_code, result.content) == (200, RESULT)
    assert result.headers["content-type"] == "application/json"


def test_a_failed_job_says_why_and_has_no_result() -> None:
    target = Target()
    job_id = target.accepted()
    target.store.fail(job_id, "The document could not be parsed.")

    body = check_response(target.read(job_id), "get", "/v1/jobs/{job_id}")

    assert body["error"] == {
        "code": "processing_failed",
        "message": "The document could not be parsed.",
    }
    assert_problem(
        target.result(job_id), "get", "/v1/jobs/{job_id}/result", 409, "job_failed"
    )


def test_a_status_read_reads_no_document_or_result() -> None:
    target = Target()
    job_id = target.accepted()

    target.dictionary.read.clear()
    target.read(job_id)
    assert target.dictionary.read == [
        f"job:{job_id}",
        f"ending:{job_id}",
        f"call:{job_id}",
    ]

    target.store.write_attempts(job_id, 1)
    target.store.finish_with_result(job_id, JobStatus.SUCCEEDED, RESULT)
    target.dictionary.read.clear()
    target.read(job_id)
    assert target.dictionary.read == [f"job:{job_id}"]
    # And a job that has finished is not polled.
    assert target.delivery.polled == [f"fc-{job_id}"]


@pytest.mark.parametrize(
    ("path", "operation"),
    [
        ("/v1/jobs/{job_id}", "/v1/jobs/{job_id}"),
        ("/v1/jobs/{job_id}/result", "/v1/jobs/{job_id}/result"),
    ],
)
def test_a_job_that_is_not_there_is_not_found(path: str, operation: str) -> None:
    response = Target().send("GET", path.format(job_id="no-such-job"))

    assert_problem(response, "get", operation, 404, "job_not_found")


@pytest.mark.parametrize("job_id", ["a.b", "job%3A1", "a%20b", "a%0A"])
def test_an_id_that_cannot_be_a_jobs_is_not_looked_up(job_id: str) -> None:
    target = Target()

    response = target.read(job_id)

    assert_problem(response, "get", "/v1/jobs/{job_id}", 404, "job_not_found")
    assert target.dictionary.read == []


def test_a_job_past_its_expiry_is_gone() -> None:
    target = Target()
    job_id = target.accepted()
    target.store.fail(job_id, "no")
    target.now += timedelta(hours=25)

    assert target.read(job_id).status_code == 404
    assert target.dictionary.values == {}


def test_a_finished_job_whose_result_is_gone_is_not_found(logs: StringIO) -> None:
    target = Target()
    job_id = target.accepted()
    target.store.write_attempts(job_id, 1)
    target.store.finish_with_result(job_id, JobStatus.SUCCEEDED, RESULT)
    del target.dictionary.values[f"result:{job_id}"]

    response = target.result(job_id)

    assert_problem(response, "get", "/v1/jobs/{job_id}/result", 404, "job_not_found")
    assert lines(logs)[-1]["job_id"] == job_id


# The backstop.


def test_a_call_that_ended_without_an_outcome_ends_its_job_failed() -> None:
    target = Target()
    job_id = target.accepted()
    target.store.write_attempts(job_id, 1)
    target.delivery.ended = True
    target.now += timedelta(minutes=1)

    first = check_response(target.read(job_id), "get", "/v1/jobs/{job_id}")
    target.now += timedelta(minutes=1)
    second = target.read(job_id).json()

    assert first["status"] == "failed"
    assert first["finished_at"] == "2026-12-26T12:01:00Z"
    assert first["error"]["code"] == "processing_failed"
    assert second == first
    assert target.store.read_document(job_id) is None
    assert_problem(
        target.result(job_id), "get", "/v1/jobs/{job_id}/result", 409, "job_failed"
    )


def test_the_result_read_of_such_a_job_ends_it_too() -> None:
    target = Target()
    job_id = target.accepted()
    target.delivery.ended = True

    assert_problem(
        target.result(job_id), "get", "/v1/jobs/{job_id}/result", 409, "job_failed"
    )


def test_an_ending_already_claimed_stands_without_a_poll() -> None:
    target = Target()
    job_id = target.accepted()
    target.delivery.ended = True
    target.now += timedelta(minutes=1)
    record = target.dictionary.values[f"job:{job_id}"]
    first = target.read(job_id).json()
    # As a reader that claimed the ending and did not copy it would leave it.
    target.dictionary.values[f"job:{job_id}"] = record
    target.delivery.failures["call_ended"] = ModalConnectionError("no")
    target.delivery.polled.clear()

    assert target.read(job_id).json() == first
    assert target.delivery.polled == []


@pytest.mark.parametrize(
    "failure",
    [None, ModalConnectionError("no"), RuntimeError("an error of no kind expected")],
    ids=["unfinished", "not-reached", "unexpected"],
)
def test_a_call_not_seen_to_have_ended_leaves_its_job_as_it_is(
    failure: Exception | None, logs: StringIO
) -> None:
    target = Target()
    job_id = target.accepted()
    target.delivery.ended = False
    if failure is not None:
        target.delivery.failures["call_ended"] = failure

    assert target.read(job_id).json()["status"] == "queued"
    assert f"ending:{job_id}" not in target.dictionary.values
    warned = [line for line in lines(logs) if line["level"] == "WARN"]
    assert [line["job_id"] for line in warned] == ([job_id] if failure else [])


def test_a_job_with_no_call_is_read_as_its_record_says() -> None:
    target = Target()
    job_id = target.accepted()
    del target.dictionary.values[f"call:{job_id}"]
    target.delivery.ended = True

    assert target.read(job_id).json()["status"] == "queued"
    assert target.delivery.polled == []


# Failures.


@pytest.mark.parametrize("path", ["/v1/jobs/{job_id}", "/v1/jobs/{job_id}/result"])
def test_a_store_that_does_not_answer_a_read_is_unavailable(
    path: str, logs: StringIO
) -> None:
    target = Target()
    target.dictionary.failure = ModalConnectionError("no")

    response = target.send("GET", path.format(job_id="a-job"))

    assert_problem(response, "get", path, 503, "service_unavailable")
    assert lines(logs)[-1]["job_id"] == "a-job"


@pytest.mark.parametrize("path", ["/v1/jobs/{job_id}", "/v1/jobs/{job_id}/result"])
def test_a_record_that_cannot_be_read_is_an_internal_error(
    path: str, logs: StringIO
) -> None:
    target = Target()
    target.dictionary.values["job:a-job"] = "not a record"

    response = target.send("GET", path.format(job_id="a-job"))

    assert_problem(response, "get", path, 500, "internal_error")
    assert lines(logs)[-1]["job_id"] == "a-job"


def test_an_unexpected_failure_is_an_internal_error_that_says_nothing_of_it(
    logs: StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Target()
    # Not written where it is raised: a traceback quotes the line.
    secret = "-".join(["secret", "detail"])

    def fail(job_id: str) -> None:
        raise RuntimeError(secret)

    # Not a failure of the store's own kinds.
    monkeypatch.setattr(target.store, "read", fail)

    response = target.read("a-job")

    assert_problem(response, "get", "/v1/jobs/{job_id}", 500, "internal_error")
    assert secret not in response.text + logs.getvalue()
    (line,) = lines(logs)
    assert (line["level"], line["error"]) == ("ERROR", "RuntimeError")


@pytest.mark.parametrize("path", ["/", "/v1", "/v1/jobs/", "/v1/jobs/j1/unknown"])
def test_an_unknown_path_is_a_problem_detail_and_no_redirect(path: str) -> None:
    response = Target().send("POST", path)

    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert "code" not in response.json()


def test_a_wrong_method_is_a_problem_detail_that_names_the_right_one() -> None:
    response = Target().send("DELETE", "/v1/jobs")

    assert (response.status_code, response.headers["allow"]) == (405, "POST")
    assert "code" not in response.json()


def test_a_client_that_leaves_before_its_body_is_whole_is_missing_a_document() -> None:
    target = Target()
    sent: list[MutableMapping[str, Any]] = []
    messages = [
        {"type": "http.request", "body": SUBMISSION[:100], "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive() -> dict[str, Any]:
        return messages.pop(0)

    async def answer(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/jobs",
        "query_string": b"",
        "headers": [(b"content-type", MULTIPART.encode())],
    }
    asyncio.run(target.app(scope, receive, answer))

    assert sent[0]["status"] == 400


def lifespan(app: Starlette, sent: list[str]) -> None:
    """Starts the application and stops it, as its server would."""
    received = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

    async def receive() -> dict[str, Any]:
        return received.pop(0)

    async def answer(message: MutableMapping[str, Any]) -> None:
        sent.append(message["type"])

    asyncio.run(app({"type": "lifespan"}, receive, answer))


def test_the_application_starts_with_a_checker_that_works() -> None:
    sent: list[str] = []

    lifespan(Target().app, sent)

    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


@pytest.mark.parametrize(
    "command",
    [
        ("no-such-checker",),
        (sys.executable, str(STAND_IN), "exit=1"),
        (sys.executable, str(STAND_IN), _verdict("unreadable_document")),
    ],
    ids=["cannot-be-started", "fails", "refuses-a-sound-pdf"],
)
def test_the_application_does_not_start_with_a_checker_that_cannot_work(
    command: tuple[str, ...], logs: StringIO
) -> None:
    sent: list[str] = []
    target = Target(Checker(page_limit=1, command=command))

    with pytest.raises(NoVerdictError):
        lifespan(target.app, sent)

    assert sent == ["lifespan.startup.failed"]
    (line,) = [line for line in lines(logs) if line["level"] == "ERROR"]
    assert line["message"].startswith("the checker does not work: ")


# Logs.


def test_lines_about_a_job_hold_its_id_and_nothing_of_its_document(
    logs: StringIO,
) -> None:
    target = Target()

    job_id = target.accepted()

    assert [line["job_id"] for line in lines(logs) if "job_id" in line] == [job_id]
    assert "%PDF" not in logs.getvalue()


def test_a_token_in_a_requests_headers_appears_in_no_log_line(
    logs: StringIO,
) -> None:
    # What a perimeter's header would hold, and no line may.
    planted = "planted-in-a-header"
    headers = {
        "authorization": f"Bearer {planted}",
        "modal-key": planted,
        "modal-secret": planted,
        "cookie": f"session={planted}",
        "user-agent": planted,
        "x-request-id": planted,
    }
    target = Target()

    def submit(body: bytes, content_type: str = MULTIPART) -> int:
        sent = headers | {"content-type": content_type}
        return target.send("POST", "/v1/jobs", body, sent).status_code

    statuses = [
        submit(SUBMISSION),
        # The boundary is in a header, and the parser logs what it cannot read.
        submit(SUBMISSION, f"multipart/form-data; boundary={planted}"),
        submit(
            b"--" + planted.encode() + b"x", f"multipart/form-data; boundary={planted}"
        ),
        submit(multipart(document_part(b"text"))),
        target.send("GET", "/v1/jobs/no-such-job", headers=headers).status_code,
        target.send("PUT", "/v1/jobs", headers=headers).status_code,
    ]
    target.delivery.failures["spawn"] = RuntimeError(f"refused Bearer {planted}")
    statuses.append(submit(SUBMISSION))
    del target.delivery.failures["spawn"]
    job_id = target.store.create("a-job") and "a-job"
    target.store.write_call("a-job", "fc-a-job")
    target.delivery.failures["call_ended"] = RuntimeError(planted)
    statuses.append(
        target.send("GET", f"/v1/jobs/{job_id}", headers=headers).status_code
    )
    target.dictionary.failure = ModalConnectionError(planted)
    statuses.append(
        target.send("GET", f"/v1/jobs/{job_id}", headers=headers).status_code
    )

    assert statuses == [202, 400, 400, 415, 404, 405, 503, 200, 503]
    assert len(lines(logs)) >= 4
    assert planted not in logs.getvalue()
