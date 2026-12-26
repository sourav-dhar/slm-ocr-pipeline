"""The Modal target's app, ``slm-ocr-target`` (C172): ``api``, ``parse``, the
**engine** and ``sweep``.

``target_app`` builds it, from what one **session** fixes, ``Options``. Modal
imports this module in the containers of ``api``, ``parse``, ``sweep`` and the
simulator, where it builds the same functions again, from the variables each one
is given, so that Modal can find their handles. In the engine's container Modal
imports ``apps.engine`` alone.

Like that module, this one and everything it imports at the top use the standard
library and ``modal`` only: the simulator's image holds nothing else. A body
imports what it needs when it runs.
"""

import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol, Self, cast

import modal

from slm_ocr_modal import engines
from slm_ocr_modal.apps import engine as engine_apps
from slm_ocr_modal.target import images
from slm_ocr_modal.target.settings import (
    ENGINE_VARIABLE,
    EXTRA_HEADERS_VARIABLE,
    JOBS_DICT_VARIABLE,
    STOP_AT_VARIABLE,
    Settings,
    SettingsError,
)

if TYPE_CHECKING:
    from starlette.applications import Starlette

    from slm_ocr_modal.target.delivery import ParseFunction

APP_NAME = "slm-ocr-target"

SIMULATOR = "simulator"
ENGINE_CHOICES = (engines.VLLM_GLM_OCR.name, SIMULATOR)
"""What the app can be built with: the real engine, or the **simulator**, for
the runs that need no recognition (C183)."""

SECRET_NAME = "slm-ocr-engine-proxy"  # noqa: S105 - a Secret's name, not one
SECRET_KEY = "SLM_OCR_ENGINE_HEADERS"  # noqa: S105 - a variable's name
# The variable of the pipeline that a session may give its parse (C183).
MAX_TOKENS_VARIABLE = "SLM_OCR_MAX_TOKENS"

SIMULATOR_COMMAND = (images.SIMULATOR_PROGRAM, "--config", images.SIMULATOR_CONFIG)

# C172's sizes, and C177's: no container kept warm, and each scales down after
# Modal's default of 60 s.
API = engines.Container(
    gpu=None,
    cpu=(1.0, 2.0),
    memory_mib=(2048, 4096),
    min_containers=None,
    buffer_containers=0,
    max_containers=1,
    scaledown_window=60,
    timeout=300,
    startup_timeout=None,
    max_inputs=32,
    requires_proxy_auth=True,
)
PARSE = engines.Container(
    gpu=None,
    cpu=(4.0, 4.0),
    memory_mib=(8192, 8192),
    min_containers=None,
    buffer_containers=0,
    # Each takes one job at a time, and two fill the engine's inputs (C56).
    max_containers=2,
    scaledown_window=60,
    timeout=7200,
    startup_timeout=None,
    max_inputs=1,
    requires_proxy_auth=False,
)
SIMULATOR_CONTAINER = engines.Container(
    gpu=None,
    cpu=(1.0, 1.0),
    memory_mib=(1024, 1024),
    min_containers=None,
    buffer_containers=0,
    max_containers=1,
    scaledown_window=60,
    timeout=300,
    startup_timeout=60,
    # As many requests at once as the engine it stands in for.
    max_inputs=engines.CONTAINER.max_inputs,
    requires_proxy_auth=True,
)
SWEEP = engines.Container(
    gpu=None,
    cpu=(0.25, 0.25),
    memory_mib=(256, 512),
    min_containers=None,
    buffer_containers=0,
    max_containers=1,
    scaledown_window=60,
    timeout=300,
    startup_timeout=None,
    max_inputs=1,
    requires_proxy_auth=False,
)


def containers(engine: str) -> Mapping[str, engines.Container]:
    """What each function of the app built with ``engine`` is given, by its
    name: what the app is built from and what the guard prices."""
    served = (
        SIMULATOR_CONTAINER if engine == SIMULATOR else engines.VLLM_GLM_OCR.container
    )
    return {
        "api": API,
        "parse": PARSE,
        engines.FUNCTION_NAME: served,
        "sweep": SWEEP,
    }


@dataclass(frozen=True)
class Options:
    """What one session fixes when it builds the app (C174, C181, C183)."""

    engine: str
    jobs_dict: str
    """The session's Dict, which the launcher creates before the app runs."""

    stop_at: datetime
    """The session's deadline, with its time zone."""

    extra_engine_headers: str | None = None
    """Test-only headers for the engine, for the simulator alone (C176)."""

    max_tokens: int | None = None
    """The most a response may have, for the simulator alone (C183)."""

    def __post_init__(self) -> None:
        if self.engine not in ENGINE_CHOICES:
            raise SettingsError(
                f"{ENGINE_VARIABLE}: the app is built with "
                f"{' or '.join(ENGINE_CHOICES)}"
            )
        if self.engine == SIMULATOR:
            return
        for variable, value in (
            (EXTRA_HEADERS_VARIABLE, self.extra_engine_headers),
            # The context length of a real engine is sized for the profile's.
            (MAX_TOKENS_VARIABLE, self.max_tokens),
        ):
            if value is not None:
                raise SettingsError(
                    f"{variable}: is refused unless the engine is the simulator"
                )

    def environment(self) -> dict[str, str]:
        """What every function of the app is told."""
        return {
            ENGINE_VARIABLE: self.engine,
            JOBS_DICT_VARIABLE: self.jobs_dict,
            STOP_AT_VARIABLE: self.stop_at.isoformat(),
        }

    def parse_environment(self) -> dict[str, str]:
        """What ``parse`` alone is told beside that."""
        environment: dict[str, str] = {}
        if self.extra_engine_headers is not None:
            environment[EXTRA_HEADERS_VARIABLE] = self.extra_engine_headers
        if self.max_tokens is not None:
            environment[MAX_TOKENS_VARIABLE] = str(self.max_tokens)
        return environment

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        """The options that a function's environment holds."""
        stop_at = Settings.from_env(environ).stop_at
        jobs_dict = environ.get(JOBS_DICT_VARIABLE)
        if not jobs_dict or stop_at is None:
            raise SettingsError(
                f"{JOBS_DICT_VARIABLE} and {STOP_AT_VARIABLE}: are both required"
            )
        max_tokens = environ.get(MAX_TOKENS_VARIABLE)
        return cls(
            environ.get(ENGINE_VARIABLE, ""),
            jobs_dict,
            stop_at,
            environ.get(EXTRA_HEADERS_VARIABLE) or None,
            int(max_tokens) if max_tokens else None,
        )


@dataclass(frozen=True)
class TargetApp:
    """The built app and the handles of its functions."""

    app: modal.App
    api: engine_apps.BuiltFunction
    parse: engine_apps.BuiltFunction
    engine: engine_apps.BuiltFunction
    sweep: engine_apps.BuiltFunction


class _Stoppable(Protocol):
    """What is used of ``modal.App``, whose own types are incomplete."""

    def stop(self) -> None: ...


def serve_api() -> "Starlette":
    """The body of ``api``: the application that serves the contract."""
    from slm_ocr_modal.target import functions

    return functions.api_app(os.environ, parse=cast("ParseFunction", built().parse))


async def run_parse(job_id: str) -> None:
    """The body of ``parse``: one job, to its ending (C178)."""
    from slm_ocr_modal.target import functions

    await functions.parse_job(
        job_id, os.environ, engine_url=built().engine.get_web_url.aio
    )


def run_sweep() -> None:
    """The body of ``sweep`` (C174, C181)."""
    from slm_ocr_modal.target import functions

    target = built()
    functions.sweep_jobs(
        os.environ,
        parse=cast("ParseFunction", target.parse),
        stop_app=cast("_Stoppable", target.app).stop,
    )


def serve_simulator() -> None:
    """The body of the simulator's function: it starts the simulator, which Modal
    then reaches on its port."""
    subprocess.Popen(SIMULATOR_COMMAND)  # noqa: S603 - a fixed command


class _Decorators(Protocol):
    """What is used of ``modal`` itself, whose own types are incomplete."""

    def web_server(
        self, port: int, *, startup_timeout: float, requires_proxy_auth: bool
    ) -> Callable[[Callable[..., Any]], object]: ...

    def asgi_app(
        self, *, requires_proxy_auth: bool
    ) -> Callable[[Callable[..., Any]], object]: ...

    def concurrent(self, *, max_inputs: int) -> Callable[[object], object]: ...


def _function(
    app: modal.App,
    name: str,
    container: engines.Container,
    body: object,
    *,
    env: dict[str, str | None],
    image: modal.Image | None,
    **options: Any,
) -> engine_apps.BuiltFunction:
    """``body`` added to ``app`` as the function ``name``, sized as
    ``container``."""
    decorate = cast(
        "Callable[[object], engine_apps.BuiltFunction]",
        app.function(
            name=name,
            image=image,
            env=env,
            cpu=container.cpu,
            memory=container.memory_mib,
            timeout=container.timeout,
            min_containers=container.min_containers,
            buffer_containers=container.buffer_containers,
            max_containers=container.max_containers,
            scaledown_window=container.scaledown_window,
            **options,
        ),
    )
    return decorate(body)


def _add_simulator(
    app: modal.App, env: dict[str, str | None], files: images.Files | None
) -> engine_apps.BuiltFunction:
    container = SIMULATOR_CONTAINER
    decorators = cast("_Decorators", modal)
    served = decorators.concurrent(max_inputs=container.max_inputs)(
        decorators.web_server(
            engines.PORT,
            startup_timeout=cast("int", container.startup_timeout),
            requires_proxy_auth=container.requires_proxy_auth,
        )(serve_simulator)
    )
    image = None if files is None else images.simulator_image(files)
    return _function(
        app, engines.FUNCTION_NAME, container, served, env=env, image=image
    )


def target_app(options: Options, files: images.Files | None) -> TargetApp:
    """The app of one session. ``files`` is what its images are built from,
    ``None`` in a container, where no image is built.

    Sets ``MODAL_IMAGE_BUILDER_VERSION`` for the whole process, as
    ``add_engine`` does.
    """
    os.environ["MODAL_IMAGE_BUILDER_VERSION"] = engine_apps.IMAGE_BUILDER_VERSION
    app = modal.App(APP_NAME)
    told = options.environment()
    env: dict[str, str | None] = dict(told)
    # The project's packages are installed in this image, so no source is mounted.
    image = None if files is None else images.target_image(files)
    decorators = cast("_Decorators", modal)
    api = _function(
        app,
        "api",
        API,
        decorators.concurrent(max_inputs=API.max_inputs)(
            decorators.asgi_app(requires_proxy_auth=API.requires_proxy_auth)(serve_api)
        ),
        env=env,
        image=image,
        include_source=False,
    )
    parse = _function(
        app,
        "parse",
        PARSE,
        run_parse,
        env=env | options.parse_environment(),
        image=image,
        include_source=False,
        secrets=[modal.Secret.from_name(SECRET_NAME, required_keys=[SECRET_KEY])],
    )
    if options.engine == SIMULATOR:
        engine = _add_simulator(app, env, files)
    else:
        engine = engine_apps.add_engine(app, engines.VLLM_GLM_OCR, env=told)
    sweep = _function(
        app,
        "sweep",
        SWEEP,
        run_sweep,
        env=env,
        image=image,
        include_source=False,
        schedule=modal.Period(hours=1),
    )
    return TargetApp(app, api, parse, engine, sweep)


def _in_a_container() -> TargetApp | None:
    if modal.is_local():
        return None
    return target_app(Options.from_env(os.environ), None)


_BUILT = _in_a_container()


def built() -> TargetApp:
    """The app that this container built."""
    if _BUILT is None:
        raise RuntimeError("the app's handles are a container's only")
    return _BUILT
