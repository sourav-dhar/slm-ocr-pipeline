"""The Modal target's two images (C189): every step of them generated offline,
and what the project installs into them. CI builds them with Docker from the same
steps (``deploy/tests/test_modal_images.py``). Nothing here contacts Modal."""

import re
import zipfile
from pathlib import Path

import pytest

import modal_images
from app_support import files
from slm_ocr.pipeline import models
from slm_ocr_modal import engines
from slm_ocr_modal.target import images

REPOSITORY = Path(__file__).resolve().parents[3]
# A registry image that a step names.
REFERENCE = re.compile(r"^(?:FROM |COPY --from=)(\S+)")


@pytest.fixture(params=["target", "simulator"])
def name(request: pytest.FixtureRequest) -> str:
    return request.param


def commands(name: str, tmp_path: Path) -> list[str]:
    steps = modal_images.layers(name, files(tmp_path))
    return [command for layer in steps for command in layer.commands]


def test_every_image_a_step_names_is_pinned_by_digest(
    name: str, tmp_path: Path
) -> None:
    named = [
        match[1]
        for command in commands(name, tmp_path)
        if (match := REFERENCE.match(command))
    ]

    assert named
    for reference in named:
        assert re.search(r"@sha256:[0-9a-f]{64}$", reference), reference


def test_the_bases_and_tools_are_the_ones_the_project_pins() -> None:
    worker = (REPOSITORY / "services/worker/Dockerfile").read_text()
    compose = (REPOSITORY / "compose.yaml").read_text()

    assert f"FROM {images.BASE_IMAGE} AS dependencies\n" in worker
    assert f"FROM ghcr.io/astral-sh/uv:{images.UV_VERSION} AS uv\n" in worker
    assert f"image: {images.SIMULATOR_IMAGE}\n" in compose


def test_the_target_s_image_installs_the_locked_packages_and_no_others(
    tmp_path: Path,
) -> None:
    installs = [c for c in commands("target", tmp_path) if " pip install " in c]

    third_party, ours = installs
    assert "--require-hashes --no-deps --requirements " in third_party
    assert "--no-deps --no-index" in ours
    for package in ("slm_ocr-", "slm_ocr_worker-", "slm_ocr_modal-"):
        assert f"/wheels/{package}0.5.0-py3-none-any.whl" in ours
    every = commands("target", tmp_path)
    assert not any("uv sync" in command for command in every)
    assert not any(re.search(r"(?<!uv )pip install", c) for c in every)


@pytest.mark.parametrize("variable", sorted(engines.NO_TELEMETRY))
def test_each_image_sets_the_variables_of_c58(
    name: str, variable: str, tmp_path: Path
) -> None:
    assert f"ENV {variable}=1" in commands(name, tmp_path)


def test_the_weights_are_added_and_checked_again_in_the_image(tmp_path: Path) -> None:
    steps = modal_images.layers("target", files(tmp_path))
    copied = [inside for layer in steps for _, inside in layer.mounted]
    every = [command for layer in steps for command in layer.commands]

    assert "/opt/models/layout/inference.onnx" in copied
    assert "ENV SLM_OCR_MODELS_DIR=/opt/models" in every
    assert every[-1].startswith("RUN python -c ")
    assert "models.check_layout_model()" in every[-1]


def test_the_simulator_s_image_holds_its_program_and_its_config(
    tmp_path: Path,
) -> None:
    steps = modal_images.layers("simulator", files(tmp_path))
    every = [command for layer in steps for command in layer.commands]
    copied = [inside for layer in steps for _, inside in layer.mounted]

    assert (
        f"COPY --from={images.SIMULATOR_IMAGE} /app/llm-d-inference-sim "
        "/usr/local/bin/llm-d-inference-sim" in every
    )
    assert copied == ["/etc/simulator/config.yaml"]
    assert not any("pip install" in command for command in every)


def test_the_build_context_holds_what_each_step_copies(
    name: str, tmp_path: Path
) -> None:
    context = tmp_path / "context"
    context.mkdir()

    modal_images.write_context(context, modal_images.layers(name, files(tmp_path)))

    lines = (context / "Dockerfile").read_text().splitlines()
    assert lines[0] == f"FROM {images.BASE_IMAGE}"
    copies = [
        line.split()[1]
        for line in lines
        if line.startswith("COPY ") and not line.startswith("COPY --from=")
    ]
    assert copies
    for source in copies:
        assert (context / source).exists(), source


def test_a_step_that_copies_what_its_context_lacks_is_refused(tmp_path: Path) -> None:
    step = modal_images.Layer(("COPY src /app",), {}, ())

    with pytest.raises(ValueError, match="context does not hold"):
        modal_images.write_context(tmp_path, [step])


def test_the_requirements_are_a_fresh_export_of_the_lock() -> None:
    held = images.REQUIREMENTS.read_text(encoding="utf-8")

    assert held == images.export_requirements(), (
        "targets/modal/requirements.txt is not what uv.lock exports; "
        "run `just modal-target-requirements`"
    )
    names = re.findall(r"^([a-z0-9._-]+)==", held, flags=re.MULTILINE)
    assert {"starlette", "onnxruntime"} <= set(names)
    assert "modal" not in names
    assert not [n for n in names if n.startswith("slm-ocr")]
    assert held.count("--hash=sha256:") >= len(names)


def test_the_requirements_are_written_to_their_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = tmp_path / "requirements.txt"
    monkeypatch.setattr(images, "REQUIREMENTS", written)

    modal_images.main(["requirements"])

    assert written.read_text() == images.export_requirements()


def test_the_wheels_and_the_weights_are_what_an_image_is_built_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    weights = tmp_path / "weights"
    monkeypatch.setattr(models, "check_layout_model", lambda: weights)

    built = images.local_files(tmp_path / "wheels")

    assert [wheel.name.split("-")[0] for wheel in built.wheels] == [
        "slm_ocr",
        "slm_ocr_modal",
        "slm_ocr_worker",
    ]
    held = {
        name for wheel in built.wheels for name in zipfile.ZipFile(wheel).namelist()
    }
    assert "slm_ocr_modal/target/functions.py" in held
    assert "slm_ocr/pipeline/recogniser_profiles/glm-ocr.toml" in held
    assert [(source, inside) for source, inside in built.layout] == [
        (
            weights / file.name,
            f"/opt/models/PP-DocLayoutV3_onnx/{models.LAYOUT_REVISION}/{file.name}",
        )
        for file in models.LAYOUT_FILES
    ]
    assert built.requirements == images.REQUIREMENTS
    assert built.simulator_config.is_file()


def test_both_images_are_built_with_docker_from_their_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[list[str]] = []
    built = files(tmp_path)

    def local_files(directory: Path) -> images.Files:
        return built

    monkeypatch.setattr(images, "local_files", local_files)

    def run(command: list[str], **_: object) -> None:
        ran.append(command)

    monkeypatch.setattr(modal_images.subprocess, "run", run)

    modal_images.build(tmp_path)

    assert [command[:4] for command in ran] == [
        ["docker", "build", "--tag", "slm-ocr-modal-target:local"],
        ["docker", "build", "--tag", "slm-ocr-modal-simulator:local"],
    ]
    for command in ran:
        assert (Path(command[4]) / "Dockerfile").is_file()


# What NOTICE says of the simulator's program. CI checks the list against the
# program in the built image (``deploy/tests/test_modal_images.py``).

# The licences the project's rule allows in an image of its own (ADR 0005):
# permissive ones, and MPL-2.0 for what is not modified.
ALLOWED = {
    "Apache License, Version 2.0",
    "MIT License",
    "BSD 3-Clause License",
    "BSD 2-Clause License",
    "ISC License",
    "Apache License, Version 2.0, with parts under the MIT License or a BSD licence",
    "MIT License, with parts under a BSD licence and the ISC License",
    "Mozilla Public License, Version 2.0, with parts under a BSD licence",
    "MIT No Attribution License, with its parser under the MIT License",
}


def test_notice_lists_the_simulator_s_modules_under_allowed_licences() -> None:
    notice = (REPOSITORY / "NOTICE").read_text(encoding="utf-8")

    listed = modal_images.noticed_modules(notice)

    assert set(listed) == ALLOWED
    names = [name for modules in listed.values() for name, _ in modules]
    assert len(names) == len(set(names)) == 146
    digest = images.SIMULATOR_IMAGE.partition("@")[2]
    assert digest in notice


def test_a_notice_without_the_list_is_refused() -> None:
    with pytest.raises(ValueError, match="lists no module"):
        modal_images.noticed_modules("Apache License")


def a_program(listing: str, *, flags: int = 2) -> bytes:
    """A file with the build information of a Go program in it."""

    def text(value: bytes) -> bytes:
        length = len(value)
        encoded = bytearray()
        while length >= 0x80:
            encoded.append(length & 0x7F | 0x80)
            length >>= 7
        return bytes([*encoded, length]) + value

    head = b"\xff Go buildinf:" + bytes([8, flags]) + bytes(16)
    marked = b"m" * 16 + listing.encode() + b"m" * 16
    return b"before" + head + text(b"go1.27.4") + text(marked) + b"after"


def test_the_modules_of_a_go_program_are_read_from_it() -> None:
    listing = (
        "path\tcommand-line-arguments\n"
        "dep\texample.org/a\tv1.0.0\th1:x=\n"
        "dep\texample.org/itself\t(devel)\t\n"
        + "".join(f"dep\texample.org/m{n}\tv0.1.{n}\th1:x=\n" for n in range(9))
        + "build\t-compiler=gc\n"
    )

    modules = modal_images.go_modules(a_program(listing))

    assert modules[0] == ("example.org/a", "v1.0.0")
    assert len(modules) == 10


@pytest.mark.parametrize(
    ("program", "why"),
    [
        (b"not a Go program", "no build information"),
        (a_program("", flags=0), "no build information"),
        (a_program("=>\texample.org/b\tv1\n"), "replaced"),
    ],
)
def test_a_program_whose_modules_cannot_be_read_is_refused(
    program: bytes, why: str
) -> None:
    with pytest.raises(ValueError, match=why):
        modal_images.go_modules(program)
