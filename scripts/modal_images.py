"""The Modal target's two images (C189), built with Docker from the steps Modal
would be given, without Modal.

    python scripts/modal_images.py build          both images, for this machine
    python scripts/modal_images.py requirements   write targets/modal/requirements.txt

The images are defined in ``slm_ocr_modal.target.images``. ``build`` generates
each image's Dockerfile and build context from those definitions, as Modal's
client does when it builds them, and runs ``docker build`` on them. No image is
pushed anywhere, and nothing contacts Modal.
"""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import modal
import modal.image

from slm_ocr_modal.apps import engine
from slm_ocr_modal.target import images

# Each image's name, and the local tag CI and the tests run it by.
TARGET = "target"
SIMULATOR = "simulator"
TAGS = {
    TARGET: "slm-ocr-modal-target:local",
    SIMULATOR: "slm-ocr-modal-simulator:local",
}
DEFINITIONS: dict[str, Callable[[images.Files], modal.Image]] = {
    TARGET: images.target_image,
    SIMULATOR: images.simulator_image,
}


@dataclass(frozen=True)
class Layer:
    """One step of an image's build, as Modal gives it to its builder."""

    commands: tuple[str, ...]
    """Dockerfile lines, on the layer before."""

    context_files: dict[str, Path]
    """A file of each name that a ``COPY`` of the commands takes."""

    mounted: tuple[tuple[Path, str], ...]
    """Each file the step copies into the image, and its path there."""


@contextmanager
def _recording() -> Generator[list[dict[str, Any]]]:
    """What each image made meanwhile was made from. The client's one way in,
    which is not public: it has no other way to read an image's steps."""
    image = cast("Any", modal.image)._Image
    original = cast("object", vars(image)["_from_args"])
    real = image._from_args
    made: list[dict[str, Any]] = []

    def from_args(**options: Any) -> Any:
        made.append(options)
        return real(**options)

    image._from_args = staticmethod(from_args)
    try:
        yield made
    finally:
        image._from_args = original


def layers(name: str, files: images.Files) -> list[Layer]:
    """The steps of the image ``name`` built from ``files``, as the builder of
    ``apps.engine.IMAGE_BUILDER_VERSION`` takes them."""
    with _recording() as made:
        DEFINITIONS[name](files)
    version = engine.IMAGE_BUILDER_VERSION
    found: list[Layer] = []
    for options in made:
        spec = options["dockerfile_function"](version)
        mounted: list[tuple[Path, str]] = []
        context = options.get("context_mount_function")
        if context is not None and (mount := context(version)) is not None:
            for entry in mount.entries:
                for local, remote in entry.get_files_to_upload():
                    mounted.append((Path(local), str(remote)))
        found.append(
            Layer(
                commands=tuple(line for line in spec.commands if line != "FROM base"),
                context_files={
                    key: Path(path) for key, path in spec.context_files.items()
                },
                mounted=tuple(mounted),
            )
        )
    return found


def _rewritten(command: str, number: int, layer: Layer) -> str:
    """``command``, with the sources of a ``COPY`` where they are in the build
    context."""
    words = command.split()
    if words[0] != "COPY" or words[1].startswith("--from="):
        return command
    if words[1] == "." and layer.mounted:
        return f"COPY layer{number}/mount/ {words[2]}"
    if words[1] in layer.context_files:
        return f"COPY layer{number}/files{words[1]} {words[2]}"
    raise ValueError(f"a step copies what its context does not hold: {command}")


def write_context(directory: Path, steps: list[Layer]) -> None:
    """The build context of ``steps``, with its ``Dockerfile``."""
    lines: list[str] = []
    for number, layer in enumerate(steps):
        here = directory / f"layer{number}"
        copies = [
            *((source, f"files{name}") for name, source in layer.context_files.items()),
            *((source, f"mount{inside}") for source, inside in layer.mounted),
        ]
        for source, inside in copies:
            target = here / inside
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        lines += [_rewritten(command, number, layer) for command in layer.commands]
    (directory / "Dockerfile").write_text("\n".join(lines) + "\n", encoding="utf-8")


# The line of NOTICE that starts the list of the simulator's modules, and a line
# of that list.
_NOTICED = "    Go modules built into the simulator's program:\n"
_NOTICED_MODULE = re.compile(r"        (\S+/\S+) (v\S+)")
# What starts the block a Go program holds its build information in, and the
# flag that says the strings are inline, as from Go 1.18.
_BUILD_INFO = b"\xff Go buildinf:"
_INLINE = 2


def noticed_modules(notice: str) -> dict[str, list[tuple[str, str]]]:
    """The modules that ``NOTICE`` lists for the simulator's program, each with
    its version, under the heading of its licence."""
    _, found, rest = notice.partition(_NOTICED)
    if not found:
        raise ValueError("NOTICE lists no module of the simulator's program")
    modules: dict[str, list[tuple[str, str]]] = {}
    heading: list[str] = []
    listed: list[tuple[str, str]] | None = None
    for line in rest.split("\n---\n")[0].splitlines():
        if module := _NOTICED_MODULE.fullmatch(line):
            if listed is None:
                title = " ".join(heading).removesuffix(":")
                listed = modules[title] = []
                heading = []
            listed.append((module[1], module[2]))
        elif line.strip():
            heading.append(line.strip())
            listed = None
    return modules


def go_modules(program: bytes) -> list[tuple[str, str]]:
    """The modules that the Go program ``program`` was built from, each with its
    version, as the build information it holds lists them; the program's own
    module is left out."""
    start = program.find(_BUILD_INFO)
    if start < 0 or not program[start + 15] & _INLINE:
        raise ValueError("the program holds no build information")

    def text(at: int) -> tuple[bytes, int]:
        length = shift = 0
        while True:
            byte = program[at]
            at += 1
            length |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                return program[at : at + length], at + length

    _, after_version = text(start + 32)
    listed, _ = text(after_version)
    # Between two marks of 16 bytes each.
    lines = [line.split("\t") for line in listed[16:-16].decode().splitlines()]
    if any(fields[0] == "=>" for fields in lines):
        raise ValueError("a module of the program is replaced by another")
    return [
        (fields[1], fields[2])
        for fields in lines
        if fields[0] == "dep" and fields[2] != "(devel)"
    ]


def build(directory: Path) -> None:
    """Build both images with Docker, their contexts under ``directory``."""
    files = images.local_files(directory / "wheels")
    for name, tag in TAGS.items():
        context = directory / name
        context.mkdir()
        write_context(context, layers(name, files))
        subprocess.run(  # noqa: S603 - docker, on what this file wrote
            ["docker", "build", "--tag", tag, str(context)],  # noqa: S607
            check=True,
        )


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["build", "requirements"])
    command = parser.parse_args(arguments).command
    if command == "requirements":
        images.REQUIREMENTS.write_text(images.export_requirements(), encoding="utf-8")
        return
    with tempfile.TemporaryDirectory() as directory:
        build(Path(directory))


if __name__ == "__main__":
    sys.exit(main())
