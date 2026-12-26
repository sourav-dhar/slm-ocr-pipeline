"""One specification for each **engine** and **recogniser** served on Modal: the
image and its digest, the weights, every flag, and the container it runs in (C54
to C59).

The values are the breakdown's (``plans/milestone-04-inference-on-modal.md``),
and each context length is checked against the shipped recogniser profiles in a
test. The standard library only: it is imported inside an engine's container, on
the image's own Python (C58).
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from slm_ocr_modal import weights
from slm_ocr_modal.weights import Manifest

FUNCTION_NAME = "serve"
"""The name of the function that serves an engine, in whichever app holds it."""

PORT = 8000
WEIGHTS_MOUNT = "/weights"
"""Where the weights Volume is mounted, read-only."""

CACHE_MOUNT = "/cache"
"""Where the compile-cache Volume is mounted."""

CACHE_VOLUME_NAME = "slm-ocr-engine-cache"

NO_TELEMETRY: Mapping[str, str] = MappingProxyType(
    {
        "VLLM_NO_USAGE_STATS": "1",
        "DO_NOT_TRACK": "1",
        "HF_HUB_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "ORT_DISABLE_TELEMETRY": "1",
    }
)
"""The variables every image of the project's apps sets: no telemetry, and no
call to the Hub (C58)."""


@dataclass(frozen=True)
class EngineImage:
    """An engine's official image, pinned by the digest of its multi-platform
    index and pulled from its publisher (ADR 0005, engine images)."""

    repository: str
    version: str
    digest: str
    setup: tuple[str, ...] = ()
    """Dockerfile lines on top: none installs or changes a package."""

    @property
    def reference(self) -> str:
        return f"{self.repository}:{self.version}@{self.digest}"


VLLM = EngineImage(
    "vllm/vllm-openai",
    "v0.36.0",
    "sha256:690e6f539ad5745f0637f6eb0aff180733778e80c3a15fbed66952b131456aa2",
    # Modal runs a function with `python`, and the image has only `python3`.
    setup=("RUN ln -s /usr/bin/python3 /usr/local/bin/python",),
)

SGLANG = EngineImage(
    "lmsysorg/sglang",
    "v1.0.1",
    "sha256:a5e89fd879e37fe08dedf8f764c3a9af54a018350b5e316b73f4dea3942f1850",
)


@dataclass(frozen=True)
class Container:
    """What a function on Modal is given (C54 to C56, C172). Times are in
    seconds and memory in MiB."""

    gpu: str | None
    cpu: tuple[float, float]
    """The request and the limit, in physical cores."""

    memory_mib: tuple[int, int]
    """The request and the limit."""

    min_containers: int | None
    """``None``: never set, so that nothing is kept warm."""

    buffer_containers: int
    max_containers: int
    scaledown_window: int
    timeout: int
    """The longest one request takes."""

    startup_timeout: int | None
    """The longest the container's port is waited for, for an engine on a first
    start with an empty compile cache; ``None`` for a function without one."""

    max_inputs: int
    requires_proxy_auth: bool


# One GPU type with no fallback, so that every measurement names its hardware.
# The CPU and memory figures are revisited after task 4.5's measurements (C54).
CONTAINER = Container(
    gpu="L4",
    cpu=(4.0, 4.0),
    memory_mib=(16_384, 24_576),
    min_containers=None,
    buffer_containers=0,
    max_containers=1,
    scaledown_window=60,
    timeout=3600,
    startup_timeout=20 * 60,
    max_inputs=64,
    requires_proxy_auth=True,
)


@dataclass(frozen=True)
class EngineSpec:
    """One engine serving one recogniser."""

    name: str
    """As the recipes take it, such as ``vllm-glm-ocr``."""

    software: Literal["vllm", "sglang"]
    """The program that serves the recogniser."""

    image: EngineImage
    profile: str
    """The recogniser profile the context length is sized for."""

    weights: Manifest
    context_length: int
    """In tokens (C59)."""

    thinking_off: bool = False
    """Turned off in the engine, as the profile does in each request."""

    container: Container = CONTAINER

    @property
    def weights_path(self) -> str:
        """The weights in the container, which the engine is given as a local
        path, so that it never looks anything up on the Hub."""
        return f"{WEIGHTS_MOUNT}/{self.weights.directory}"

    @property
    def environment(self) -> Mapping[str, str]:
        """The variables the image sets (C58), and where the engine keeps what
        it compiles: a directory of its own on the compile-cache Volume (C60)."""
        variables = dict(NO_TELEMETRY)
        cache = f"{CACHE_MOUNT}/{self.name}"
        if self.software == "vllm":
            variables["VLLM_CACHE_ROOT"] = cache
        else:
            variables["SGLANG_CACHE_DIR"] = cache
            # SGLang's cache of image embeddings has no flag.
            variables["SGLANG_VLM_CACHE_SIZE_MB"] = "0"
        return MappingProxyType(variables)


VLLM_GLM_OCR = EngineSpec(
    name="vllm-glm-ocr",
    software="vllm",
    image=VLLM,
    profile="glm-ocr",
    weights=weights.GLM_OCR,
    context_length=16_384,
)

VLLM_QWEN3_5_4B = EngineSpec(
    name="vllm-qwen3.5-4b",
    software="vllm",
    image=VLLM,
    profile="qwen3.5-4b",
    weights=weights.QWEN3_5_4B,
    context_length=20_480,
    thinking_off=True,
)

SGLANG_GLM_OCR = EngineSpec(
    name="sglang-glm-ocr",
    software="sglang",
    image=SGLANG,
    profile="glm-ocr",
    weights=weights.GLM_OCR,
    context_length=16_384,
)

ENGINES: Mapping[str, EngineSpec] = MappingProxyType(
    {spec.name: spec for spec in (VLLM_GLM_OCR, VLLM_QWEN3_5_4B, SGLANG_GLM_OCR)}
)

# One image and no video in a prompt: each request is one crop or one page.
_MEDIA_LIMIT = json.dumps({"image": 1, "video": 0}, separators=(",", ":"))


def command_line(spec: EngineSpec) -> list[str]:
    """The command that serves ``spec``. What it does not name is the engine's
    default: batching among them (C59), and speculative decoding, which is off."""
    # On all interfaces, as Modal's proxy reaches the container.
    listen = ["--host", "0.0.0.0", "--port", str(PORT)]  # noqa: S104
    name = ["--served-model-name", spec.weights.repository]
    context = str(spec.context_length)
    if spec.software == "vllm":
        command = [
            "vllm", "serve", spec.weights_path,
            *name,
            *listen,
            "--max-model-len", context,
            "--limit-mm-per-prompt", _MEDIA_LIMIT,
            # Every crop is different, so neither cache would be read.
            "--mm-processor-cache-gb", "0",
            "--no-enable-prefix-caching",
            # As the reference, not vLLM's own default, which the driver
            # changes.
            "--gpu-memory-utilization", "0.90",
        ]  # fmt: skip
        if spec.thinking_off:
            command += [
                "--default-chat-template-kwargs",
                json.dumps({"enable_thinking": False}, separators=(",", ":")),
            ]
    else:
        command = [
            "python", "-m", "sglang.launch_server",
            "--model-path", spec.weights_path,
            *name,
            *listen,
            "--context-length", context,
            "--limit-mm-data-per-request", _MEDIA_LIMIT,
            "--mm-preprocess-cache-size-mb", "0",
            "--disable-radix-cache",
        ]  # fmt: skip
    return command
