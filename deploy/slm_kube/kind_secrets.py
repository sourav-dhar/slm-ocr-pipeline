"""The Secrets of kind, in files that git ignores and the kind overlay's
``secretGenerator`` reads: the job store's (C98), a random password for each user
and the ACL file made from ``base/users.acl.template``, which holds only their
SHA-256s; the gateway's certificate (C135 of
``plans/milestone-12-gateway.md``), with the certificate of the authority that
signs it, which clients trust; and an API key for each of the gateway's test
clients (C133).

Passwords and keys already written are kept, so running it again only rebuilds
the files made from the passwords, and the certificate until 30 days before it
expires.
"""

import hashlib
import ipaddress
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from string import Template

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from slm_kube import DEPLOY, OVERLAYS, api_keys

DIRECTORY = OVERLAYS / "kind" / "secrets"
TEMPLATE = DEPLOY / "kubernetes" / "base" / "users.acl.template"
# The users of the template that have a password, one per program (C98).
USERS = ("api", "worker", "keda", "probe", "inspect")
# The gateway's clients on kind: the contract suite, the MCP tool, and one whose
# rate limit the tests pass (C133, C134).
CLIENTS = ("contract", "mcp", "limit-test")
_ADDRESS = "valkey:6379/0"
AUTHORITY = "gateway-ca.crt"
_CERTIFICATE = "gateway-tls.crt"
_KEY = "gateway-tls.key"
# The names the gateway is reached by on kind: through kubectl port-forward, and
# one in the reserved .test domain (RFC 6761).
_NAMES = ("localhost", "api.slm-ocr.test")
_VALID = timedelta(days=90)
_RENEW_WITHIN = timedelta(days=30)


def users_acl(passwords: dict[str, str]) -> str:
    """The template with each user's password as its SHA-256. The template's
    comments are left out, as an ACL file takes none."""
    lines = [
        line
        for line in TEMPLATE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    hashes = {
        user: hashlib.sha256(password.encode()).hexdigest()
        for user, password in passwords.items()
    }
    return Template("\n".join(lines) + "\n").substitute(hashes)


def _made_from(passwords: dict[str, str]) -> dict[str, str]:
    """The files that the passwords alone give."""
    return {
        "users.acl": users_acl(passwords),
        "api-redis.url": f"redis://api:{passwords['api']}@{_ADDRESS}",
        "worker-redis.url": f"redis://worker:{passwords['worker']}@{_ADDRESS}",
        "keda.username": "keda",
    }


def _password_file(directory: Path, user: str) -> Path:
    return directory / f"{user}.password"


def _write(path: Path, text: str) -> None:
    # Readable by its owner alone, and with no newline, which would become part
    # of the password.
    path.touch(mode=0o600)
    path.write_text(text, encoding="utf-8", newline="\n")


def password(user: str, directory: Path = DIRECTORY) -> str:
    return _password_file(directory, user).read_text(encoding="utf-8")


def _key_file(directory: Path, client: str) -> Path:
    return directory / f"{client}.api-key"


def api_key(client: str, directory: Path = DIRECTORY) -> str:
    return _key_file(directory, client).read_text(encoding="utf-8")


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _builder(
    subject: str, issuer: str, key: ec.EllipticCurvePrivateKey, now: datetime
) -> x509.CertificateBuilder:
    return (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        # A clock a little behind still accepts it.
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + _VALID)
    )


def _key_usage(*, signs_certificates: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not signs_certificates,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=signs_certificates,
        crl_sign=signs_certificates,
        encipher_only=False,
        decipher_only=False,
    )


def _certificates(now: datetime) -> dict[str, str]:
    """A certificate authority, and a certificate of the gateway's that it signs.
    The authority's key is not kept, so that nothing else can be signed."""
    authority_key = ec.generate_private_key(ec.SECP256R1())
    issuer = "slm-ocr kind authority"
    authority = (
        _builder(issuer, issuer, authority_key, now)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(signs_certificates=True), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(authority_key.public_key()),
            critical=False,
        )
        .sign(authority_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    names: list[x509.GeneralName] = [x509.DNSName(name) for name in _NAMES]
    names.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    server = (
        _builder("slm-ocr gateway", issuer, key, now)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_key_usage(signs_certificates=False), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                authority_key.public_key()
            ),
            critical=False,
        )
        .sign(authority_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    return {
        AUTHORITY: authority.public_bytes(pem).decode(),
        _CERTIFICATE: server.public_bytes(pem).decode(),
        _KEY: key.private_bytes(
            pem,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    }


def _certificate_problem(directory: Path, now: datetime) -> str | None:
    if any(
        not (directory / name).is_file() for name in (AUTHORITY, _CERTIFICATE, _KEY)
    ):
        return f"the gateway's certificate is not in {directory}"
    found = x509.load_pem_x509_certificate((directory / _CERTIFICATE).read_bytes())
    if found.not_valid_after_utc - now < _RENEW_WITHIN:
        return (
            f"the gateway's certificate expires on {found.not_valid_after_utc:%Y-%m-%d}"
        )
    return None


def write(directory: Path = DIRECTORY, now: datetime | None = None) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for user in USERS:
        if not _password_file(directory, user).is_file():
            _write(_password_file(directory, user), secrets.token_hex(32))
    for client in CLIENTS:
        if not _key_file(directory, client).is_file():
            _write(_key_file(directory, client), api_keys.new_key())
    passwords = {user: password(user, directory) for user in USERS}
    for name, text in _made_from(passwords).items():
        _write(directory / name, text)
    now = now or datetime.now(UTC)
    if _certificate_problem(directory, now):
        for name, text in _certificates(now).items():
            _write(directory / name, text)


def problem(directory: Path = DIRECTORY, now: datetime | None = None) -> str | None:
    """Why the files cannot be deployed, or ``None``: one is missing, is not
    what the passwords and the template give now, a client of the gateway has no
    API key, or the gateway's certificate has under 30 days left."""
    missing = [u for u in USERS if not _password_file(directory, u).is_file()]
    if not missing:
        passwords = {user: password(user, directory) for user in USERS}
        stale = [
            name
            for name, text in _made_from(passwords).items()
            if not (directory / name).is_file()
            or (directory / name).read_text(encoding="utf-8") != text
        ]
        if not stale:
            if any(not _key_file(directory, c).is_file() for c in CLIENTS):
                return f"the gateway's API keys are not in {directory}"
            return _certificate_problem(directory, now or datetime.now(UTC))
        return f"{', '.join(stale)} in {directory} are missing or out of date"
    return f"the job store's passwords are not in {directory}"
