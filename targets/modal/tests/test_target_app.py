"""The Modal target's app (C172, C176-C178, C181), built with no Modal to talk
to, for the real engine and for the simulator. Nothing here contacts Modal:
``conftest.py`` points the client at a closed port."""

import asyncio
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import modal
import pytest

from app_support import files, settings
from slm_ocr_modal import engines
from slm_ocr_modal.apps import engine as engine_apps
from slm_ocr_modal.apps import target as apps
from slm_ocr_modal.budget import session_ceiling, target_resources
from slm_ocr_modal.session import ModalApp
from slm_ocr_modal.target import functions
from slm_ocr_modal.target.delivery import AT_ONCE
from slm_ocr_modal.target.parse import CALL_TIMEOUT
from slm_ocr_modal.target.settings import SettingsError

STOP_AT = datetime(2026, 12, 26, 13, 0, tzinfo=UTC)
JOBS_DICT = "slm-ocr-target-jobs-7f3a"
EVERY = ("vllm-glm-ocr", "simulator")
FUNCTIONS = ["api", "parse", "serve", "sweep"]


@pytest.fixture(autouse=True)
def builder_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building an app sets the image builder's version for the whole process."""
    monkeypatch.setenv("MODAL_IMAGE_BUILDER_VERSION", "2024.10")


def options(engine: str, **changes: Any) -> apps.Options:
    return replace(apps.Options(engine, JOBS_DICT, STOP_AT), **changes)


@dataclass
class Built:
    """What Modal was asked for while the app was built."""

    target: apps.TargetApp
    functions: dict[str, dict[str, Any]]
    web: dict[str, tuple[str, dict[str, Any]]]
    secrets: list[str]


def build(what: apps.Options, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Built:
    functions: dict[str, dict[str, Any]] = {}
    web: dict[str, tuple[str, dict[str, Any]]] = {}
    secrets: list[str] = []
    real_function = modal.App.function
    real_secret = modal.Secret.from_name

    def function(app: modal.App, **given: Any) -> Callable[[Any], Any]:
        decorate = cast("Any", real_function)(app, **given)
        functions[given["name"]] = given
        return decorate

    def recording(kind: str) -> Callable[..., Any]:
        real = getattr(cast("Any", modal), kind)

        def make(*args: Any, **given: Any) -> Callable[[Any], Any]:
            decorate = real(*args, **given)

            def decorated(body: Callable[..., Any]) -> Any:
                web[body.__name__] = (kind, given)
                return decorate(body)

            return decorated

        return make

    def secret(name: str, **given: Any) -> modal.Secret:
        secrets.append(name)
        return real_secret(name, **given)

    with monkeypatch.context() as patched:
        patched.setattr(modal.App, "function", function)
        patched.setattr(modal, "web_server", recording("web_server"))
        patched.setattr(modal, "asgi_app", recording("asgi_app"))
        patched.setattr(modal.Secret, "from_name", secret)
        target = apps.target_app(what, files(tmp_path))
    return Built(target, functions, web, secrets)


@pytest.fixture(params=EVERY)
def engine(request: pytest.FixtureRequest) -> str:
    return cast("str", request.param)


@pytest.fixture
def built(engine: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Built:
    return build(options(engine), monkeypatch, tmp_path)


def test_the_app_has_the_four_functions(built: Built) -> None:
    assert built.target.app.name == "slm-ocr-target"
    assert sorted(built.functions) == FUNCTIONS


def handle(built: Built, name: str) -> Any:
    app = built.target
    return {
        "api": app.api,
        "parse": app.parse,
        "serve": app.engine,
        "sweep": app.sweep,
    }[name]


# C172: the CPU and memory each function requests and is limited to, and its
# containers. The engine's are milestone 4's.
SHAPE = {
    "api": ((1.0, 2.0), (2048, 4096), 1),
    "parse": ((4.0, 4.0), (8192, 8192), 2),
    "sweep": ((0.25, 0.25), (256, 512), 1),
}
ENGINE_SHAPE = {
    "vllm-glm-ocr": ((4.0, 4.0), (16_384, 24_576), 1),
    "simulator": ((1.0, 1.0), (1024, 1024), 1),
}


@pytest.mark.parametrize("name", FUNCTIONS)
def test_every_function_is_sized_and_scales_to_zero(
    built: Built, engine: str, name: str
) -> None:
    cpu, memory, containers = ENGINE_SHAPE[engine] if name == "serve" else SHAPE[name]
    given = built.functions[name]
    info = settings(handle(built, name))

    assert info.cpu == cpu
    assert info.memory_mib == memory
    assert given["max_containers"] == containers
    assert given["min_containers"] is None
    assert given["buffer_containers"] == 0
    assert given["scaledown_window"] == 60
    assert not info.nonpreemptible
    assert info.regions is None
    assert "allow_pickle" not in given
    assert "retries" not in given


def test_the_parse_function_has_two_hours_and_one_job_at_a_time(built: Built) -> None:
    info = settings(built.target.parse)

    assert info.timeout == CALL_TIMEOUT == 7200
    assert built.functions["parse"]["max_containers"] == AT_ONCE
    assert info.concurrency_info is None
    assert built.functions["sweep"]["timeout"] == 300


def test_the_web_functions_are_behind_proxy_authentication(
    built: Built, engine: str
) -> None:
    assert built.web["serve_api"] == ("asgi_app", {"requires_proxy_auth": True})
    served = "serve_simulator" if engine == "simulator" else "serve_vllm_glm_ocr"
    kind, given = built.web[served]
    assert kind == "web_server"
    assert given["requires_proxy_auth"] is True
    for name in ("api", "serve"):
        web = settings(handle(built, name)).web_info
        assert web is not None
        assert not web.unauthenticated
    for name in ("parse", "sweep"):
        assert settings(handle(built, name)).web_info is None


def test_the_api_takes_32_requests_and_the_engine_64(built: Built) -> None:
    assert settings(built.target.api).concurrency_info.max_inputs == 32
    assert settings(built.target.engine).concurrency_info.max_inputs == 64


def test_the_secret_is_given_to_parse_only(built: Built) -> None:
    assert built.secrets == ["slm-ocr-engine-proxy"]
    assert len(built.functions["parse"]["secrets"]) == 1
    for name in ("api", "serve", "sweep"):
        assert not built.functions[name].get("secrets")


def test_every_function_is_told_the_session_s_dict_and_deadline(
    built: Built, engine: str
) -> None:
    for name in FUNCTIONS:
        env = built.functions[name]["env"]
        assert env["SLM_OCR_TARGET_JOBS_DICT"] == JOBS_DICT, name
        assert env["SLM_OCR_TARGET_STOP_AT"] == "2026-12-26T13:00:00+00:00"
        assert env["SLM_OCR_TARGET_ENGINE"] == engine
        assert None not in env.values()


def test_the_sweep_runs_hourly(built: Built) -> None:
    schedule = built.functions["sweep"]["schedule"]
    assert isinstance(schedule, modal.Period)
    assert schedule.proto_message == modal.Period(hours=1).proto_message
    for name in ("api", "parse", "serve"):
        assert "schedule" not in built.functions[name]


def test_the_extra_headers_are_given_to_parse_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    what = options("simulator", extra_engine_headers="X-Return-Error: 500")
    built = build(what, monkeypatch, tmp_path)

    variable = "SLM_OCR_TARGET_EXTRA_ENGINE_HEADERS"
    assert built.functions["parse"]["env"][variable] == "X-Return-Error: 500"
    for name in ("api", "serve", "sweep"):
        assert variable not in built.functions[name]["env"]


def test_the_parse_of_a_session_may_be_given_fewer_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built = build(options("simulator", max_tokens=2500), monkeypatch, tmp_path)

    assert built.functions["parse"]["env"]["SLM_OCR_MAX_TOKENS"] == "2500"
    assert "SLM_OCR_MAX_TOKENS" not in built.functions["api"]["env"]


@pytest.mark.parametrize(
    ("changes", "variable"),
    [
        ({"extra_engine_headers": "X-Return-Error: 500"}, "EXTRA_ENGINE_HEADERS"),
        ({"max_tokens": 2500}, "SLM_OCR_MAX_TOKENS"),
    ],
)
def test_the_real_engine_takes_no_test_setting(
    changes: dict[str, Any], variable: str
) -> None:
    with pytest.raises(SettingsError, match=variable):
        options("vllm-glm-ocr", **changes)


def test_an_engine_that_the_app_is_not_built_for_is_refused() -> None:
    with pytest.raises(SettingsError, match="SLM_OCR_TARGET_ENGINE"):
        options("sglang-glm-ocr")


def test_the_options_are_read_back_from_a_function_s_environment(engine: str) -> None:
    what = options(engine)

    assert apps.Options.from_env(what.environment()) == what
    if engine == "simulator":
        what = options(
            engine, extra_engine_headers="X-Return-Error: 500", max_tokens=2500
        )
        environ = what.environment() | what.parse_environment()
        assert apps.Options.from_env(environ) == what


def test_the_engine_is_built_as_milestone_4_builds_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built = build(options("vllm-glm-ocr"), monkeypatch, tmp_path)
    info = settings(built.target.engine)

    assert info.gpus == [("L4", 1)]
    assert info.timeout == 3600
    assert built.web["serve_vllm_glm_ocr"] == (
        "web_server",
        {"startup_timeout": 1200, "requires_proxy_auth": True},
    )
    assert {
        path: (volume.name, volume.read_only) for path, volume in info.volumes.items()
    } == {
        "/weights": ("slm-ocr-weights", True),
        "/cache": ("slm-ocr-engine-cache", False),
    }
    assert os.environ["MODAL_IMAGE_BUILDER_VERSION"] == "2026.10"


def test_a_simulator_s_app_sets_the_image_builder_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    build(options("simulator"), monkeypatch, tmp_path)

    assert os.environ["MODAL_IMAGE_BUILDER_VERSION"] == "2026.10"


# The guard (C53): the ceiling of a second of the app, from the app as built.
CEILINGS = {
    "vllm-glm-ocr": Decimal("0.000491465"),
    "simulator": Decimal("0.000195105"),
}


def test_the_guard_prices_the_built_app_as_c172_sizes_it(
    built: Built, engine: str
) -> None:
    app = ModalApp(built.target.app, target_resources(engine))

    assert session_ceiling(app.functions, timedelta(seconds=1)) == CEILINGS[engine]


def test_the_guard_is_given_what_each_function_declares(
    built: Built, engine: str
) -> None:
    for resources in target_resources(engine):
        given = built.functions[resources.name]
        info = settings(handle(built, resources.name))
        assert info.cpu is not None
        assert info.memory_mib is not None
        assert resources.cpu_limit == info.cpu[1]
        assert resources.memory_limit_mib == info.memory_mib[1]
        assert resources.max_containers == given["max_containers"]
        assert resources.scaledown_window == given["scaledown_window"]
        assert ([(resources.gpu, 1)] if resources.gpu else []) == info.gpus


def test_the_guard_s_figures_follow_the_app_s(monkeypatch: pytest.MonkeyPatch) -> None:
    bigger = replace(apps.PARSE, max_containers=3)
    monkeypatch.setattr(apps, "PARSE", bigger)

    parse = next(r for r in target_resources("simulator") if r.name == "parse")

    assert parse.max_containers == 3


def test_the_engine_the_guard_prices_is_the_spec_s() -> None:
    resources = {r.name: r for r in target_resources("vllm-glm-ocr")}

    assert resources["serve"].gpu == engines.VLLM_GLM_OCR.container.gpu


# In a container, Modal imports the module, and finds its functions' handles in
# the app it then builds (C172).

IN_A_CONTAINER = """
import sys

class Absent:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {absent!r}:
            raise ImportError(f"{{name}} is not in the simulator's image")

sys.meta_path.insert(0, Absent())
import modal
modal.is_local = lambda: False
import slm_ocr_modal.apps.target as target
built = target.built()
assert built.app.name == "slm-ocr-target"
# Where a container looks for the app of a function that names no handle: there
# must be one of that name.
from modal.app import _App
assert len(_App._all_apps["slm-ocr-target"]) == 1
print(sorted(built.app.registered_functions))
"""


@pytest.mark.parametrize("engine_name", EVERY)
def test_a_container_builds_the_same_functions_with_modal_and_the_stdlib_only(
    engine_name: str,
) -> None:
    """The simulator's image has Python and Modal's client, and nothing of this
    project's dependencies."""
    absent = (
        "slm_ocr",
        "slm_ocr_worker",
        "filelock",
        "pydantic",
        "httpx",
        "starlette",
        "uvicorn",
        "multipart",
    )
    code = IN_A_CONTAINER.format(absent=absent)
    env = os.environ | options(engine_name).environment()

    done = subprocess.run(  # noqa: S603 - this interpreter, on the code above
        [sys.executable, "-W", "ignore", "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == str(FUNCTIONS)


def test_no_app_is_built_where_the_module_is_imported_to_launch_it() -> None:
    with pytest.raises(RuntimeError, match="container"):
        apps.built()


def test_the_simulator_is_started_with_its_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", started.append)

    apps.serve_simulator()

    assert started == [
        (
            "/usr/local/bin/llm-d-inference-sim",
            "--config",
            "/etc/simulator/config.yaml",
        )
    ]


def test_each_body_is_what_modal_imports_by_its_name() -> None:
    for body in (apps.serve_api, apps.run_parse, apps.run_sweep, apps.serve_simulator):
        assert getattr(apps, body.__name__) is body
    assert engine_apps.BODIES["vllm-glm-ocr"] is engine_apps.serve_vllm_glm_ocr


@pytest.mark.parametrize(
    "missing", ["SLM_OCR_TARGET_JOBS_DICT", "SLM_OCR_TARGET_STOP_AT"]
)
def test_a_function_without_its_session_s_dict_or_deadline_is_refused(
    missing: str,
) -> None:
    environ = options("simulator").environment()
    del environ[missing]

    with pytest.raises(SettingsError, match=missing):
        apps.Options.from_env(environ)


# The bodies, which do their work in ``target.functions`` with the handles of the
# app that the container built.


class Handle:
    """A function's handle, as far as a body uses it."""

    def __init__(self, url: str) -> None:
        self.get_web_url = self
        self._url = url

    async def aio(self) -> str:
        return self._url


class BuiltInAContainer:
    def __init__(self) -> None:
        self.parse = Handle("")
        self.engine = Handle("https://engine.example")
        self.app = self
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


def test_each_body_gives_its_work_the_app_s_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = BuiltInAContainer()
    monkeypatch.setattr(apps, "_BUILT", container)
    given: dict[str, Any] = {}

    def api_app(environ: object, *, parse: object) -> str:
        given["api"] = parse
        return "the application"

    async def parse_job(job_id: str, environ: object, *, engine_url: Any) -> None:
        given["parse"] = (job_id, await engine_url())

    def sweep_jobs(environ: object, *, parse: object, stop_app: Any) -> None:
        stop_app()
        given["sweep"] = parse

    monkeypatch.setattr(functions, "api_app", api_app)
    monkeypatch.setattr(functions, "parse_job", parse_job)
    monkeypatch.setattr(functions, "sweep_jobs", sweep_jobs)

    assert cast("object", apps.serve_api()) == "the application"
    asyncio.run(apps.run_parse("a-job"))
    apps.run_sweep()

    assert given == {
        "api": container.parse,
        "parse": ("a-job", "https://engine.example"),
        "sweep": container.parse,
    }
    assert container.stopped
