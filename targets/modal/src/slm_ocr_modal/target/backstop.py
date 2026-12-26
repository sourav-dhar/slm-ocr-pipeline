"""The **backstop** of a job whose call ended without recording an outcome, and
the sweep of expired jobs (C173, C174, C188).

Both ask about a job's call before they end or delete an unfinished job, so that
no write of theirs races a ``parse`` that could still write it.
"""

import logging

from slm_ocr_modal.target.delivery import Delivery
from slm_ocr_modal.target.jobs import JobRecord
from slm_ocr_modal.target.store import Store, StoreError

_logger = logging.getLogger(__name__)

# What the client of a job reads when its call ended and recorded nothing.
NOT_RECORDED = "The job ended without an outcome. Submit the document again."


def current_record(store: Store, delivery: Delivery, job_id: str) -> JobRecord | None:
    """The job's record, or None when there is no such job. An unfinished job
    whose call is seen to have ended is ended first, or deleted if it is past its
    expiry. A call that cannot be asked about leaves the job as it is."""
    record = store.read(job_id)
    if record is None or record.status.finished:
        return record
    # An ending is claimed only for a call that was seen to have ended.
    if store.read_ending(job_id) is None:
        call_id = store.read_call(job_id)
        if call_id is None or not _ended(delivery, job_id, call_id):
            return record
    return store.claim_ending(job_id, NOT_RECORDED)


def _ended(delivery: Delivery, job_id: str, call_id: str) -> bool:
    try:
        return delivery.call_ended(call_id)
    except Exception as error:
        # The job is never ended for want of an answer.
        _logger.warning(
            "the job's call could not be asked about",
            extra={"job_id": job_id, "error": type(error).__name__},
        )
        return False


def sweep(store: Store, delivery: Delivery) -> None:
    """Delete the keys of every job past its expiry whose call, if it has one, is
    over (C174). What the store does not answer is left for the next sweep."""
    try:
        expired = store.expired()
    except StoreError as error:
        _logger.warning(
            "the expired jobs could not be listed",
            extra={"error": type(error).__name__},
        )
        return
    for job_id in expired:
        try:
            # Reading a finished job past its expiry deletes it, as ending an
            # unfinished one does.
            current_record(store, delivery, job_id)
        except StoreError as error:
            _logger.warning(
                "an expired job was not removed",
                extra={"job_id": job_id, "error": type(error).__name__},
            )
