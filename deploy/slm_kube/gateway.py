"""The gateway of the manifests, read as C132 and C135 of
``plans/milestone-12-gateway.md`` hold it: its listeners, the images it names and
its route's timeout against the time the API may take."""

import functools
import re
from typing import Any

import yaml

from slm_kube import ROOT
from slm_kube.manifests import Manifests, Object

NAME = "slm-ocr"
# Where Envoy Gateway runs, and the proxies it makes: its default, the
# controller's namespace.
NAMESPACE = "envoy-gateway-system"
# What it labels the proxies of one gateway with.
PROXY_LABELS = {
    "app.kubernetes.io/component": "proxy",
    "gateway.envoyproxy.io/owning-gateway-name": NAME,
    "gateway.envoyproxy.io/owning-gateway-namespace": NAME,
}

# The API's settings in C132's figure for what holds back its answer to a
# submission it has received in full, which the route's timeout counts from.
_AFTER_THE_LAST_BYTE = (
    "API_SUBMISSION_WAIT",
    "API_REDIS_POOL_TIMEOUT",
    "API_CHECK_TIMEOUT",
)
_DURATION = re.compile(r"(\d+)(h|ms|m|s)")
_SECONDS = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}


def listeners_without_tls(objects: Manifests) -> list[str]:
    """``gateway/listener`` of every listener that does not end TLS itself with a
    certificate."""
    return [
        f"{found['metadata']['name']}/{listener['name']}"
        for found in objects.objects
        if found["kind"] == "Gateway"
        for listener in found["spec"]["listeners"]
        if listener["protocol"] != "HTTPS"
        or listener.get("tls", {}).get("mode") != "Terminate"
        or not listener["tls"].get("certificateRefs")
    ]


def _config_images(config: Object) -> list[str]:
    """The images that Envoy Gateway's configuration names: its shutdown
    manager's and, if it has one, its rate-limit service's."""
    kube = yaml.safe_load(config["data"]["envoy-gateway.yaml"])["provider"][
        "kubernetes"
    ]
    containers: list[dict[str, Any]] = [
        kube.get("shutdownManager", {}),
        kube.get("rateLimitDeployment", {}).get("container", {}),
    ]
    return [c["image"] for c in containers if "image" in c]


def images(objects: Manifests) -> list[str]:
    """Every image the gateway's objects name: Envoy Gateway's containers, the
    images of its configuration, and the proxies' that an ``EnvoyProxy`` sets."""
    found: list[str] = []
    for object_ in objects.objects:
        if object_["kind"] == "EnvoyProxy":
            deployment = object_["spec"]["provider"]["kubernetes"]["envoyDeployment"]
            found.append(deployment["container"]["image"])
        elif object_["metadata"].get("namespace") == NAMESPACE:
            found += [c["image"] for c in Manifests([object_]).containers()]
            if object_["kind"] == "ConfigMap" and "envoy-gateway.yaml" in object_.get(
                "data", {}
            ):
                found += _config_images(object_)
    return found


@functools.cache
def api_defaults() -> dict[str, int]:
    """The API's defaults of the settings above, read from its code, so that the
    route's timeout is checked against what the API does."""
    source = (ROOT / "services" / "api" / "src" / "config.rs").read_text(
        encoding="utf-8"
    )
    found: dict[str, int] = {}
    for name in _AFTER_THE_LAST_BYTE:
        match = re.search(
            rf'read\("{name}", seconds, \|\| Duration::from_secs\((\d+)\)\)', source
        )
        if not match:
            raise LookupError(f"config.rs has no default of {name}")
        found[name] = int(match[1])
    return found


@functools.cache
def job_store_response_timeout() -> int:
    """The longest the API waits for the job store to answer a command, which no
    setting changes."""
    source = (ROOT / "services" / "api" / "src" / "store" / "mod.rs").read_text(
        encoding="utf-8"
    )
    match = re.search(
        r"const RESPONSE_TIMEOUT: Duration = Duration::from_secs\((\d+)\);", source
    )
    if not match:
        raise LookupError("store/mod.rs has no RESPONSE_TIMEOUT")
    return int(match[1])


def api_time_after_the_last_byte(overlay: Manifests) -> int:
    """C132's figure for what the API may take to answer a submission after its
    last byte: the wait for a turn, one for a connection to the job store, the
    check and one command of the job store's at its limit. It is not a bound: it
    leaves out the wait for a check slot and the other commands
    (``docs/kubernetes.md``, "The gateway")."""
    settings = overlay.one("ConfigMap", "api-config")["data"]
    waits = (
        int(settings.get(name, default)) for name, default in api_defaults().items()
    )
    return sum(waits) + job_store_response_timeout()


def _seconds(duration: str) -> float:
    """A duration of the Gateway API, such as ``1m30s``."""
    parts = _DURATION.findall(duration)
    if "".join(f"{n}{unit}" for n, unit in parts) != duration:
        raise ValueError(f"{duration!r} is not a duration")
    return sum(int(n) * _SECONDS[unit] for n, unit in parts)


def route_timeout(overlay: Manifests) -> float:
    """The seconds the gateway gives the API to answer on its route."""
    [rule] = overlay.one("HTTPRoute", "api")["spec"]["rules"]
    return _seconds(rule["timeouts"]["request"])


def route_timeout_problem(overlay: Manifests) -> str | None:
    """Why the route's timeout would cut the API off, or ``None``. A timeout of
    zero is none at all, which would leave nothing to end a hung request."""
    given, needed = route_timeout(overlay), api_time_after_the_last_byte(overlay)
    if given <= needed:
        return f"the route's timeout, {given} s, is not above the API's {needed} s"
    return None
