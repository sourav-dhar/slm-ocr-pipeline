"""The two images of the Modal target (C189), both on the worker's base, and
neither published: the target's, of ``api``, ``parse`` and ``sweep``, and the
simulator's.

Every third-party package is one of ``targets/modal/requirements.txt``, an
export of ``uv.lock`` with hashes, and every ``FROM`` and ``COPY --from`` names a
digest. Each step is Modal's own, so CI builds the same images with Docker from
the steps (``scripts/modal_images.py``).

The standard library and ``modal`` only: the app's module, which a container
imports, imports this one.
"""

import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

import modal

from slm_ocr_modal import engines

# The worker's base and uv, pinned as in ``services/worker/Dockerfile``.
BASE_IMAGE = (
    "python:3.12-slim-trixie@sha256:"
    "df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"
)
UV_VERSION = (
    "0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f"
)
# The simulator, pinned as in ``compose.yaml``.
SIMULATOR_IMAGE = (
    "ghcr.io/llm-d/llm-d-inference-sim:v1.1.0@sha256:"
    "d7d53cae99338eee030d79dd511ad1874916e0700d14b9860c39c7dfe7c7f617"
)
SIMULATOR_PROGRAM = "/usr/local/bin/llm-d-inference-sim"
SIMULATOR_CONFIG = "/etc/simulator/config.yaml"
MODELS_DIR = "/opt/models"
WHEELS_DIR = "/wheels"
PACKAGES = ("slm-ocr", "slm-ocr-worker", "slm-ocr-modal")
"""The workspace's packages in the target's image."""

# The checkout, where these are read from to build an image. In a container,
# which builds none, the paths name nothing.
_CHECKOUT = Path(__file__).resolve().parent.parent.parent.parent.parent.parent
REQUIREMENTS = _CHECKOUT / "targets" / "modal" / "requirements.txt"
SIMULATOR_CONFIG_SOURCE = _CHECKOUT / "simulator" / "config.yaml"

EXPORT = (
    "uv",
    "export",
    "--frozen",
    "--package",
    "slm-ocr-modal",
    "--no-emit-workspace",
    "--no-dev",
    # Modal mounts its own client into each container.
    "--no-emit-package",
    "modal",
    "--no-header",
)


@dataclass(frozen=True)
class Files:
    """What of the checkout the images are built from."""

    requirements: Path
    wheels: tuple[Path, ...]
    """A wheel of each of ``PACKAGES``."""

    layout: tuple[tuple[Path, str], ...]
    """Each file of the layout model, checked, and its path in the image."""

    simulator_config: Path


class _Images(Protocol):
    """What is used of ``modal.Image``, whose own types are incomplete."""

    def from_registry(self, tag: str) -> modal.Image: ...


def export_requirements() -> str:
    """The export of ``uv.lock`` that ``requirements.txt`` holds."""
    done = subprocess.run(  # noqa: S603 - a fixed command
        EXPORT, cwd=_CHECKOUT, capture_output=True, text=True, check=True
    )
    return done.stdout


def build_wheels(directory: Path) -> tuple[Path, ...]:
    """A wheel of each of ``PACKAGES``, built from the checkout into
    ``directory``."""
    for package in PACKAGES:
        subprocess.run(  # noqa: S603 - a fixed command
            [  # noqa: S607 - whichever uv is installed
                "uv",
                "build",
                "--wheel",
                "--package",
                package,
                "--out-dir",
                str(directory),
            ],
            cwd=_CHECKOUT,
            check=True,
        )
    return tuple(sorted(directory.glob("*.whl")))


def local_files(directory: Path) -> Files:
    """What the images are built from: the wheels, built into ``directory``, and
    the layout model of ``just fetch-models``, checked."""
    # Imports the pipeline, which only the launcher and CI do.
    from slm_ocr.pipeline import models

    weights = models.check_layout_model()
    inside = models.layout_model_dir(Path(MODELS_DIR))
    return Files(
        requirements=REQUIREMENTS,
        wheels=build_wheels(directory),
        layout=tuple(
            (weights / file.name, (inside / file.name).as_posix())
            for file in models.LAYOUT_FILES
        ),
        simulator_config=SIMULATOR_CONFIG_SOURCE,
    )


def _base() -> modal.Image:
    return cast("_Images", modal.Image).from_registry(BASE_IMAGE)


def target_image(files: Files) -> modal.Image:
    """The image of ``api``, ``parse`` and ``sweep``."""
    image = (
        _base()
        .env(dict(engines.NO_TELEMETRY) | {"SLM_OCR_MODELS_DIR": MODELS_DIR})
        .uv_pip_install(
            requirements=[str(files.requirements)],
            uv_version=UV_VERSION,
            extra_options="--require-hashes --no-deps",
        )
    )
    # The weights before the wheels, which change more often.
    for source, inside in files.layout:
        image = image.add_local_file(source, inside, copy=True)
    wheels = [f"{WHEELS_DIR}/{wheel.name}" for wheel in files.wheels]
    for wheel, inside in zip(files.wheels, wheels, strict=True):
        image = image.add_local_file(wheel, inside, copy=True)
    # Checked again in the image, whose copy the parse process loads.
    check = "from slm_ocr.pipeline import models; models.check_layout_model()"
    return image.uv_pip_install(
        *wheels, uv_version=UV_VERSION, extra_options="--no-deps --no-index"
    ).run_commands(f"python -c {shlex.quote(check)}")


def simulator_image(files: Files) -> modal.Image:
    """The simulator's image: its program, copied out of its own image, which is
    distroless and so cannot run as a Modal function, and its settings."""
    return (
        _base()
        .env(dict(engines.NO_TELEMETRY))
        .dockerfile_commands(
            f"COPY --from={SIMULATOR_IMAGE} /app/llm-d-inference-sim "
            f"{SIMULATOR_PROGRAM}"
        )
        .add_local_file(files.simulator_config, SIMULATOR_CONFIG, copy=True)
    )
