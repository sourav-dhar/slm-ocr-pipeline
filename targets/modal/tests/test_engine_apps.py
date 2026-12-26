"""One Modal app for each engine specification, built with no Modal to talk to
(C52, C54-C58). Nothing here contacts Modal: ``conftest.py`` points the client at
a closed port."""

import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

import modal
import modal.image
import pytest

from app_support import settings
from slm_ocr_modal import engines, timeline, weights
from slm_ocr_modal.apps import engine as apps
from slm_ocr_modal.budget import engine_resources, session_ceiling
from slm_ocr_modal.engines import ENGINES, EngineSpec
from slm_ocr_modal.session import ModalApp

EVERY = tuple(ENGINES.values())


@pytest.fixture(autouse=True)
def builder_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building an app sets the image builder's version for the whole process:
    put back after each test what was there before it."""
    monkeypatch.setenv("MODAL_IMAGE_BUILDER_VERSION", "2024.10")


@dataclass
class Built:
    """What Modal was asked for while an app was built."""

    app: modal.App | None = None
    functions: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    bodies: list[Callable[[], None]] = field(default_factory=list[Callable[[], None]])
    handles: list[Any] = field(default_factory=list[Any])
    web_servers: list[tuple[int, dict[str, Any]]] = field(
        default_factory=list[tuple[int, dict[str, Any]]]
    )
    volumes: list[tuple[str, dict[str, Any]]] = field(
        default_factory=list[tuple[str, dict[str, Any]]]
    )
    layers: list[Callable[[str], Any]] = field(
        default_factory=list[Callable[[str], Any]]
    )

    def commands(self, builder_version: str) -> list[str]:
        """The Dockerfile lines of every layer of the image, as Modal would
        build them."""
        return [
            line
            for layer in self.layers
            for line in layer(builder_version).commands
            if line != "FROM base"
        ]


def build(spec: EngineSpec, monkeypatch: pytest.MonkeyPatch) -> Built:
    """``spec``'s app, built, with what each call to Modal was given."""
    built = Built()
    real_function = modal.App.function
    real_web_server = cast("Any", modal).web_server
    real_from_name = modal.Volume.from_name
    real_from_args = cast("Any", modal.image)._Image._from_args
    real_body = {name: apps.BODIES[name] for name in apps.BODIES}

    def function(app: modal.App, **options: Any) -> Callable[[Any], Any]:
        decorate = cast("Any", real_function)(app, **options)

        def decorated(body: Any) -> Any:
            built.functions.append(options)
            built.handles.append(decorate(body))
            return built.handles[-1]

        return decorated

    def web_server(port: int, **options: Any) -> Callable[[Any], Any]:
        built.web_servers.append((port, options))
        decorate = real_web_server(port, **options)

        def decorated(body: Callable[[], None]) -> Any:
            built.bodies.append(body)
            return decorate(body)

        return decorated

    def from_name(name: str, **options: Any) -> modal.Volume:
        built.volumes.append((name, options))
        return real_from_name(name, **options)

    def from_args(**options: Any) -> Any:
        if (layer := options.get("dockerfile_function")) is not None:
            built.layers.append(layer)
        return real_from_args(**options)

    assert set(real_body) == set(ENGINES)
    with monkeypatch.context() as patched:
        patched.setattr(modal.App, "function", function)
        patched.setattr(modal, "web_server", web_server)
        patched.setattr(modal.Volume, "from_name", from_name)
        patched.setattr(cast("Any", modal.image)._Image, "_from_args", from_args)
        built.app = apps.engine_app(spec)
    return built


@pytest.fixture(params=EVERY, ids=lambda spec: spec.name)
def spec(request: pytest.FixtureRequest) -> EngineSpec:
    return cast("EngineSpec", request.param)


def test_every_app_has_one_function_named_for_its_engine(
    spec: EngineSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build(spec, monkeypatch)

    assert built.app is not None
    assert built.app.name == f"slm-ocr-{spec.name}"
    assert [options["name"] for options in built.functions] == ["serve"]


def test_every_function_has_the_gpu_and_the_limits_of_c54(
    spec: EngineSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build(spec, monkeypatch)

    info = settings(built.handles[0])
    assert info.gpus == [("L4", 1)]
    assert built.functions[0]["gpu"] == "L4"
    assert info.cpu == (4, 4)
    assert info.memory_mib == (16_384, 24_576)
    assert info.timeout == 3600
    assert not info.nonpreemptible
    assert info.regions is None


def test_every_function_scales_to_zero(
    spec: EngineSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    options = build(spec, monkeypatch).functions[0]

    assert options["min_containers"] is None
    assert options["buffer_containers"] == 0
    assert options["max_containers"] == 1
    assert options["scaledown_window"] == 60


def test_every_engine_is_behind_proxy_authentication(
    spec: EngineSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build(spec, monkeypatch)

    assert built.web_servers == [
        (8000, {"startup_timeout": 1200, "requires_proxy_auth": True})
    ]
    info = settings(built.handles[0])
    assert info.web_info is not None
    assert not info.web_info.unauthenticated
    assert info.concurrency_info.max_inputs == 64


def test_the_weights_are_mounted_read_only_beside_the_compile_cache(
    spec: EngineSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build(spec, monkeypatch)

    mounts = settings(built.handles[0]).volumes
    assert {
        path: (volume.name, volume.read_only) for path, volume in mounts.items()
    } == {
        "/weights": ("slm-ocr-weights", True),
        "/cache": ("slm-ocr-engine-cache", False),
    }
    assert built.volumes == [
        ("slm-ocr-weights", {"create_if_missing": True, "version": 2}),
        ("slm-ocr-engine-cache", {"create_if_missing": True, "version": 2}),
    ]


def test_the_image_is_the_pinned_one_with_nothing_installed(
    spec: EngineSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build(spec, monkeypatch)

    lines = built.commands(os.environ["MODAL_IMAGE_BUILDER_VERSION"])
    env = [line for line in lines if line.startswith("ENV ")]
    rest = [line for line in lines if not line.startswith("ENV ")]
    assert rest == [
        f"FROM {spec.image.reference}",
        *spec.image.setup,
        "ENTRYPOINT []",
    ]
    assert "@sha256:" in rest[0]
    # C58's variables among them.
    for name in (
        "VLLM_NO_USAGE_STATS",
        "DO_NOT_TRACK",
        "HF_HUB_OFFLINE",
        "HF_HUB_DISABLE_TELEMETRY",
        "ORT_DISABLE_TELEMETRY",
    ):
        assert f"ENV {name}=1" in env
    assert env == [f"ENV {name}={value}" for name, value in spec.environment.items()]


def test_the_app_sets_an_image_builder_that_installs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = build(engines.SGLANG_GLM_OCR, monkeypatch)

    assert os.environ["MODAL_IMAGE_BUILDER_VERSION"] == "2026.10"
    # What the builder of 2024.10 and older would have done to the image.
    assert any("pip install" in line for line in built.commands("2024.10"))
    assert not any("pip install" in line for line in built.commands("2026.10"))


def test_each_apps_function_serves_its_own_engine(
    spec: EngineSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build(spec, monkeypatch)
    served: list[EngineSpec] = []
    monkeypatch.setattr(timeline, "serve", served.append)

    built.bodies[0]()

    assert served == [spec]
    # Modal imports the function by its name in this module.
    assert getattr(apps, built.bodies[0].__name__) is built.bodies[0]


# Unlike the shared container in every figure the guard prices.
OTHER_CONTAINER = replace(
    engines.CONTAINER,
    cpu=(2.0, 6.0),
    memory_mib=(8_192, 32_768),
    max_containers=3,
    scaledown_window=120,
)


@pytest.mark.parametrize(
    "container", [engines.CONTAINER, OTHER_CONTAINER], ids=["shared", "other"]
)
def test_the_guard_is_given_what_the_app_declares(
    spec: EngineSpec, container: engines.Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = replace(spec, container=container)
    built = build(spec, monkeypatch)
    [declared] = built.functions
    info = settings(built.handles[0])

    resources = engine_resources(spec)

    assert resources.name == declared["name"]
    assert info.gpus == [(resources.gpu, 1)]
    assert info.cpu is not None
    assert info.memory_mib is not None
    assert resources.cpu_limit == info.cpu[1]
    assert resources.memory_limit_mib == info.memory_mib[1]
    assert resources.max_containers == declared["max_containers"]
    assert resources.scaledown_window == declared["scaledown_window"]


def test_the_guard_prices_every_app(spec: EngineSpec) -> None:
    app = ModalApp(apps.engine_app(spec), [engine_resources(spec)])

    ceiling = session_ceiling(app.functions, timedelta(hours=1))

    # An L4 container at 4 cores and 24 GiB for an hour (docs/modal.md).
    assert ceiling == Decimal("1.122048")


def test_the_container_needs_nothing_the_engines_image_lacks() -> None:
    """The image has its own Python, without this project's packages (C58)."""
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
    code = f"""
import sys

class Absent:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {absent!r}:
            raise ImportError(f"{{name}} is not in the engine's image")

sys.meta_path.insert(0, Absent())
import slm_ocr_modal.apps.engine
"""

    done = subprocess.run(  # noqa: S603 - this interpreter, on the code above
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )

    assert done.returncode == 0, done.stderr


def test_the_weights_volume_is_the_one_the_download_writes() -> None:
    assert weights.VOLUME_NAME == "slm-ocr-weights"
