"""What the tests of the built apps and images share."""

from pathlib import Path
from typing import Any, cast

from slm_ocr_modal.target import images


def settings(handle: Any) -> Any:
    """What Modal holds of a built function, its ``FunctionInfo``. Not by
    ``handle.info()``: that starts the client's event-loop thread, which lives on
    and keeps coverage tracing in later tests that pause it."""
    held = cast("dict[str, Any]", vars(handle))
    implementation: Any = next(
        value for name, value in held.items() if name.startswith("_sync_original")
    )
    return implementation._function_info


def files(tmp_path: Path) -> images.Files:
    """Stand-ins for what the images are built from."""
    wheels: list[Path] = []
    for name in ("slm_ocr", "slm_ocr_worker", "slm_ocr_modal"):
        wheel = tmp_path / f"{name}-0.5.0-py3-none-any.whl"
        wheel.write_bytes(b"a wheel")
        wheels.append(wheel)
    weights = tmp_path / "inference.onnx"
    weights.write_bytes(b"weights")
    return images.Files(
        requirements=images.REQUIREMENTS,
        wheels=tuple(wheels),
        layout=((weights, "/opt/models/layout/inference.onnx"),),
        simulator_config=images.SIMULATOR_CONFIG_SOURCE,
    )
