"""What the bodies of ``api``, ``parse`` and ``sweep`` do in their containers
(C172): the Modal target's parts over the session's Dict and the handles of the
app's functions, with the logs of the worker.

The bodies in ``apps.target`` import this module when they run.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from typing import cast

import modal
from starlette.applications import Starlette

from slm_ocr_modal import engines
from slm_ocr_modal.apps.target import SIMULATOR, Options
from slm_ocr_modal.target.backstop import sweep
from slm_ocr_modal.target.delivery import (
    Call,
    ModalDelivery,
    ParseCallError,
    ParseFunction,
)
from slm_ocr_modal.target.http import create_app
from slm_ocr_modal.target.parse import parse_body
from slm_ocr_modal.target.settings import Settings
from slm_ocr_modal.target.store import Dictionary, Store
from slm_ocr_worker import logs

# What the simulator serves (``simulator/config.yaml``), and the recogniser
# profile its requests are made with, as for ``just worker``.
SIMULATOR_MODEL = "test/recogniser"
SIMULATOR_PROFILE = "glm-ocr"

_logger = logging.getLogger("slm_ocr_modal.target.functions")


def jobs_dictionary(name: str) -> Dictionary:
    """The session's Dict, which the launcher creates before the app runs."""
    return cast("Dictionary", modal.Dict.from_name(name))


def api_app(environ: Mapping[str, str], *, parse: ParseFunction) -> Starlette:
    """The application of ``api``. Expired jobs are swept once it starts, as a
    container that starts may be the first in a long while (C174)."""
    logs.configure()
    store = Store(jobs_dictionary(Options.from_env(environ).jobs_dict))
    delivery = ModalDelivery(parse)
    return create_app(
        store,
        delivery,
        Settings.from_env(environ),
        on_start=partial(sweep, store, delivery),
    )


async def parse_job(
    job_id: str,
    environ: Mapping[str, str],
    *,
    engine_url: Callable[[], Awaitable[str | None]],
) -> None:
    """The job ``job_id``, to its ending, with the engine at the web URL that
    ``engine_url`` answers.

    The one error it lets out names only the type of what failed: the poll reads
    it as a call that ended (C173), and a failure's message may name the engine's
    URL, which is not to leave the container (C179).
    """
    logs.configure()
    try:
        options = Options.from_env(environ)
        simulator = options.engine == SIMULATOR
        spec = engines.VLLM_GLM_OCR
        environment = dict(environ) | {
            "SLM_OCR_ENGINE_URL": await engine_url() or "",
            "SLM_OCR_MODEL": SIMULATOR_MODEL if simulator else spec.weights.repository,
            "SLM_OCR_PROFILE": SIMULATOR_PROFILE if simulator else spec.profile,
        }
        store = Store(jobs_dictionary(options.jobs_dict))
        async with parse_body(
            environment, store, simulator=simulator, stop_at=options.stop_at
        ) as body:
            await body.run(job_id)
    except Exception as error:
        failure = type(error).__name__
        _logger.error(
            "the parse ended in an error", extra={"job_id": job_id, "error": failure}
        )
        raise ParseCallError(failure) from None


def _now() -> datetime:
    return datetime.now(UTC)


def sweep_jobs(
    environ: Mapping[str, str],
    *,
    parse: ParseFunction,
    stop_app: Callable[[], object],
    calls: Callable[[str], Call] | None = None,
    clock: Callable[[], datetime] = _now,
) -> None:
    """Delete the expired jobs, and, from the session's deadline on, stop the
    app: one that is deployed outlives a launcher that dies (C181)."""
    logs.configure()
    options = Options.from_env(environ)
    store = Store(jobs_dictionary(options.jobs_dict), clock=clock)
    delivery = ModalDelivery(parse) if calls is None else ModalDelivery(parse, calls)
    sweep(store, delivery)
    if clock() < options.stop_at:
        return
    _logger.warning("the session's deadline has passed: stopping the app")
    try:
        stop_app()
    except Exception as error:
        _logger.error(
            "the app could not be stopped", extra={"error": type(error).__name__}
        )
