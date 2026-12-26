"""The pinned ``kind``, ``kubectl`` and ``gitleaks``, downloaded once into the
user's cache and checked against their SHA-256s, and the release manifests of the
platform."""

import hashlib
import os
import platform
import shutil
import stat
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from slm_kube import PLATFORM, pins

CACHE = Path(os.environ.get("SLM_OCR_CACHE", Path.home() / ".cache" / "slm-ocr"))
_ATTEMPTS = 5


class ChecksumError(RuntimeError):
    """A download does not have the pinned SHA-256."""


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fetch(url: str, sha256: str, destination: Path) -> Path:
    """``destination``, holding the file at ``url`` whose SHA-256 is ``sha256``;
    downloaded only when it is not already there."""
    if destination.is_file() and _sha256(destination) == sha256:
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as part:
        partial = Path(part.name)
    try:
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                urllib.request.urlretrieve(url, partial)  # noqa: S310 - pinned https
                break
            except OSError:
                if attempt == _ATTEMPTS:
                    raise
        if (found := _sha256(partial)) != sha256:
            raise ChecksumError(f"{url} has the SHA-256 {found}, not {sha256}")
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    return destination


def _target() -> str:
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
    return f"{platform.system().lower()}-{arch[machine]}"


def _program(name: str, version: str) -> Path:
    return CACHE / "tools" / f"{name}-{version}"


def _executable(url: str, sha256: str, path: Path) -> Path:
    fetch(url, sha256, path)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def kind() -> Path:
    target = _target()
    return _executable(
        "https://github.com/kubernetes-sigs/kind/releases/download/"
        f"{pins.KIND_VERSION}/kind-{target}",
        pins.KIND_SHA256[target],
        _program("kind", pins.KIND_VERSION),
    )


def kubectl() -> Path:
    target = _target()
    system, arch = target.split("-")
    return _executable(
        f"https://dl.k8s.io/release/{pins.KUBECTL_VERSION}/bin/{system}/{arch}/kubectl",
        pins.KUBECTL_SHA256[target],
        _program("kubectl", pins.KUBECTL_VERSION),
    )


def gitleaks() -> Path:
    """The pinned gitleaks, taken out of its release's archive."""
    target = _target()
    system, arch = target.split("-")
    name = f"gitleaks_{pins.GITLEAKS_VERSION}_{system}_{arch.replace('amd64', 'x64')}"
    archive = fetch(
        "https://github.com/gitleaks/gitleaks/releases/download/"
        f"v{pins.GITLEAKS_VERSION}/{name}.tar.gz",
        pins.GITLEAKS_SHA256[target],
        CACHE / "tools" / f"{name}.tar.gz",
    )
    program = _program("gitleaks", pins.GITLEAKS_VERSION)
    if not program.is_file():
        with tarfile.open(archive) as opened:
            member = opened.extractfile("gitleaks")
            if member is None:
                raise RuntimeError(f"{archive} holds no gitleaks")
            partial = program.with_suffix(".part")
            partial.write_bytes(member.read())
        partial.chmod(0o755)
        partial.replace(program)
    return program


def find_kubectl() -> str | None:
    """A ``kubectl`` to render with, without downloading one: the pinned one if it
    is there, else one on ``PATH``."""
    pinned = _program("kubectl", pins.KUBECTL_VERSION)
    return str(pinned) if pinned.is_file() else shutil.which("kubectl")


def platform_manifests() -> None:
    """Download the platform's release manifests into ``downloads/``."""
    for manifest in pins.MANIFESTS:
        fetch(manifest.url, manifest.sha256, PLATFORM / manifest.path)
