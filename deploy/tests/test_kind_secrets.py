"""The files ``just kind-secrets`` writes, and the check of ``just kind-deploy``."""

import hashlib
import ipaddress
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.x509.verification import PolicyBuilder, Store

from slm_kube import kind_secrets

DEPLOY = Path(__file__).resolve().parents[1]


def _read(directory: Path) -> dict[str, str]:
    return {f.name: f.read_text(encoding="utf-8") for f in directory.iterdir()}


def test_each_users_password_is_stored_in_the_acl_file_as_its_sha_256(
    tmp_path: Path,
) -> None:
    kind_secrets.write(tmp_path)
    files = _read(tmp_path)
    users = {line.split()[1]: line.split() for line in files["users.acl"].splitlines()}
    assert set(users) == {"default", "api", "worker", "keda", "probe", "inspect"}
    assert users["default"] == ["user", "default", "off"]
    for user in ("api", "worker", "keda", "probe", "inspect"):
        password = files[f"{user}.password"]
        assert len(password) >= 32
        assert password == password.strip()
        assert f"#{hashlib.sha256(password.encode()).hexdigest()}" in users[user]
        assert password not in files["users.acl"]
    assert files["api-redis.url"] == (
        f"redis://api:{files['api.password']}@valkey:6379/0"
    )
    assert files["worker-redis.url"] == (
        f"redis://worker:{files['worker.password']}@valkey:6379/0"
    )
    assert files["keda.username"] == "keda"


def test_writing_again_keeps_the_passwords(tmp_path: Path) -> None:
    kind_secrets.write(tmp_path)
    first = _read(tmp_path)
    (tmp_path / "users.acl").write_text("stale", encoding="utf-8")
    assert kind_secrets.problem(tmp_path)
    kind_secrets.write(tmp_path)
    assert _read(tmp_path) == first
    assert kind_secrets.problem(tmp_path) is None


def test_the_passwords_differ(tmp_path: Path) -> None:
    kind_secrets.write(tmp_path)
    passwords = [f.read_text() for f in tmp_path.glob("*.password")]
    assert len(set(passwords)) == len(passwords) == 5


def test_kind_deploy_without_the_files_names_kind_secrets(tmp_path: Path) -> None:
    copy = tmp_path / "deploy"
    shutil.copytree(
        DEPLOY,
        copy,
        ignore=shutil.ignore_patterns(
            "*.password",
            "users.acl",
            "*.url",
            "*.username",
            "*.crt",
            "*.key",
            "*.api-key",
            "__pycache__",
        ),
    )
    ran = subprocess.run(
        [sys.executable, "-m", "slm_kube", "deploy"],
        cwd=copy,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert ran.returncode != 0
    assert "just kind-secrets" in ran.stderr


# The gateway's certificate (C135 of plans/milestone-12-gateway.md).

_WHEN = datetime(2026, 12, 26, 12, tzinfo=UTC)


def _certificate(directory: Path, name: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate((directory / name).read_bytes())


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "api.slm-ocr.test"])
def test_the_gateways_certificate_is_trusted_through_its_authority(
    tmp_path: Path, host: str
) -> None:
    kind_secrets.write(tmp_path, now=_WHEN)
    authority = _certificate(tmp_path, "gateway-ca.crt")
    server = _certificate(tmp_path, "gateway-tls.crt")
    try:
        subject: x509.GeneralName = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        subject = x509.DNSName(host)
    verifier = (
        PolicyBuilder()
        .store(Store([authority]))
        .time(_WHEN + timedelta(days=1))
        .build_server_verifier(subject)
    )
    assert verifier.verify(server, [])[0] == server


def test_the_certificates_are_p_256_and_last_90_days(tmp_path: Path) -> None:
    kind_secrets.write(tmp_path, now=_WHEN)
    for name in ("gateway-ca.crt", "gateway-tls.crt"):
        found = _certificate(tmp_path, name)
        key = found.public_key()
        assert isinstance(key, ec.EllipticCurvePublicKey)
        assert key.curve.name == "secp256r1"
        assert found.not_valid_after_utc - _WHEN == timedelta(days=90)
    private = load_pem_private_key((tmp_path / "gateway-tls.key").read_bytes(), None)
    assert (
        private.public_key() == _certificate(tmp_path, "gateway-tls.crt").public_key()
    )
    # The authority's key is not kept: it signs nothing again.
    assert not (tmp_path / "gateway-ca.key").exists()


def test_the_certificate_is_kept_until_30_days_before_it_expires(
    tmp_path: Path,
) -> None:
    kind_secrets.write(tmp_path, now=_WHEN)
    first = _read(tmp_path)
    kind_secrets.write(tmp_path, now=_WHEN + timedelta(days=59))
    assert _read(tmp_path) == first
    assert kind_secrets.problem(tmp_path, now=_WHEN + timedelta(days=59)) is None
    later = _WHEN + timedelta(days=61)
    assert "gateway" in (kind_secrets.problem(tmp_path, now=later) or "")
    kind_secrets.write(tmp_path, now=later)
    assert _certificate(tmp_path, "gateway-ca.crt").not_valid_after_utc == (
        later + timedelta(days=90)
    )
    assert kind_secrets.problem(tmp_path, now=later) is None
    # The passwords are kept.
    assert (tmp_path / "api.password").read_text(encoding="utf-8") == (
        first["api.password"]
    )


@pytest.mark.parametrize(
    "name", ["gateway-ca.crt", "gateway-tls.crt", "gateway-tls.key"]
)
def test_kind_deploy_needs_each_file_of_the_certificate(
    tmp_path: Path, name: str
) -> None:
    kind_secrets.write(tmp_path)
    (tmp_path / name).unlink()
    assert "gateway" in (kind_secrets.problem(tmp_path) or "")
    kind_secrets.write(tmp_path)
    assert kind_secrets.problem(tmp_path) is None


def test_git_ignores_the_certificates_and_their_key() -> None:
    git = shutil.which("git")
    assert git
    for name in ("gateway-ca.crt", "gateway-tls.crt", "gateway-tls.key"):
        ran = subprocess.run(  # noqa: S603 - no shell
            [
                git,
                "check-ignore",
                "--quiet",
                f"kubernetes/overlays/kind/secrets/{name}",
            ],
            cwd=DEPLOY,
            check=False,
        )
        assert ran.returncode == 0, name


# The gateway's API keys (C133).

_CLIENTS = ("contract", "mcp", "limit-test")


def test_each_test_client_of_the_gateway_has_a_key_of_its_own(tmp_path: Path) -> None:
    kind_secrets.write(tmp_path)
    keys = [kind_secrets.api_key(client, tmp_path) for client in _CLIENTS]
    for key in keys:
        assert re.fullmatch(r"slmocr_[A-Za-z0-9_-]{43}", key), "not a key"
    assert len(set(keys)) == 3
    kind_secrets.write(tmp_path)
    assert [kind_secrets.api_key(c, tmp_path) for c in _CLIENTS] == keys


@pytest.mark.parametrize("client", _CLIENTS)
def test_kind_deploy_needs_each_clients_key(tmp_path: Path, client: str) -> None:
    kind_secrets.write(tmp_path)
    (tmp_path / f"{client}.api-key").unlink()
    assert "API key" in (kind_secrets.problem(tmp_path) or "")
    kind_secrets.write(tmp_path)
    assert kind_secrets.problem(tmp_path) is None


def test_git_ignores_the_keys() -> None:
    git = shutil.which("git")
    assert git
    for client in _CLIENTS:
        ran = subprocess.run(  # noqa: S603 - no shell
            [
                git,
                "check-ignore",
                "--quiet",
                f"kubernetes/overlays/kind/secrets/{client}.api-key",
            ],
            cwd=DEPLOY,
            check=False,
        )
        assert ran.returncode == 0, client
