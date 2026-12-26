"""One Modal app for each **engine** specification (C52, C54 to C58).

Modal imports this module inside the engine's container, on the image's own
Python, so it and everything it imports use the standard library and ``modal``
only (C58).

Each function's body is a module-level function, and the function made of it is
not assigned back to its name. In a container, Modal then calls the body itself,
so one body serves whichever app it was added to, such as the Modal target's.
"""

import os
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any, Protocol, cast

import modal

from slm_ocr_modal import engines, timeline, weights
from slm_ocr_modal.engines import EngineSpec

IMAGE_BUILDER_VERSION = "2026.10"
"""Modal's image builder of 2024.10 and older installs the client's packages
into an image, which would change the engine's (ADR 0005). Later ones mount them
when a container starts."""


Body = Callable[[], None]

BuiltFunction = modal.Function[..., Any, Any]
"""A function of an app, whose own parameters the client's types leave open."""


class _Images(Protocol):
    """What is used of ``modal.Image``, whose own types are incomplete."""

    def from_registry(self, tag: str) -> modal.Image: ...


class _Decorators(Protocol):
    """What is used of ``modal`` itself, likewise."""

    def web_server(
        self, port: int, *, startup_timeout: float | None, requires_proxy_auth: bool
    ) -> Callable[[Body], Body]: ...


def serve_vllm_glm_ocr() -> None:
    timeline.serve(engines.VLLM_GLM_OCR)


def serve_vllm_qwen3_5_4b() -> None:
    timeline.serve(engines.VLLM_QWEN3_5_4B)


def serve_sglang_glm_ocr() -> None:
    timeline.serve(engines.SGLANG_GLM_OCR)


BODIES: Mapping[str, Body] = MappingProxyType(
    {
        engines.VLLM_GLM_OCR.name: serve_vllm_glm_ocr,
        engines.VLLM_QWEN3_5_4B.name: serve_vllm_qwen3_5_4b,
        engines.SGLANG_GLM_OCR.name: serve_sglang_glm_ocr,
    }
)
"""The body of each engine's function, by the specification's name."""


def image(spec: EngineSpec) -> modal.Image:
    """``spec``'s pinned image with its environment, and no entrypoint of its own
    before the function's."""
    registry = cast("_Images", modal.Image).from_registry(spec.image.reference)
    if spec.image.setup:
        registry = registry.dockerfile_commands(list(spec.image.setup))
    return registry.entrypoint([]).env(dict(spec.environment))


def add_engine(
    app: modal.App, spec: EngineSpec, *, env: Mapping[str, str] | None = None
) -> BuiltFunction:
    """Add to ``app`` the function that serves ``spec``, behind Modal's proxy,
    with ``env`` in its environment beside the image's, and answer it.

    Sets ``MODAL_IMAGE_BUILDER_VERSION`` to ``IMAGE_BUILDER_VERSION`` for the
    whole process, and leaves it set: Modal reads it when it builds an image,
    after this returns, so every other image the process builds gets it too.
    """
    os.environ["MODAL_IMAGE_BUILDER_VERSION"] = IMAGE_BUILDER_VERSION
    container = spec.container
    weights_volume = modal.Volume.from_name(
        weights.VOLUME_NAME, create_if_missing=True, version=2
    )
    cache_volume = modal.Volume.from_name(
        engines.CACHE_VOLUME_NAME, create_if_missing=True, version=2
    )
    serve = modal.concurrent(max_inputs=container.max_inputs)(
        cast("_Decorators", modal).web_server(
            engines.PORT,
            startup_timeout=container.startup_timeout,
            requires_proxy_auth=container.requires_proxy_auth,
        )(BODIES[spec.name])
    )
    function = app.function(
        name=engines.FUNCTION_NAME,
        env=None if env is None else dict(env),
        image=image(spec),
        gpu=container.gpu,
        cpu=container.cpu,
        memory=container.memory_mib,
        timeout=container.timeout,
        min_containers=container.min_containers,
        buffer_containers=container.buffer_containers,
        max_containers=container.max_containers,
        scaledown_window=container.scaledown_window,
        volumes={
            engines.WEIGHTS_MOUNT: weights_volume.with_mount_options(read_only=True),
            engines.CACHE_MOUNT: cache_volume,
        },
    )(serve)
    return cast("BuiltFunction", function)


def engine_app(spec: EngineSpec) -> modal.App:
    """``spec``'s own app, ``slm-ocr-<engine>``, as the launcher runs it."""
    app = modal.App(f"slm-ocr-{spec.name}")
    add_engine(app, spec)
    return app
