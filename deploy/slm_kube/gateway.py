"""The gateway of the manifests, read as C132, C133 and C135 of
``plans/milestone-12-gateway.md`` hold it: its listeners, the images it names, its
route's timeout against the time the API may take, and whether every route on it
needs an API key."""

import functools
import re
from typing import Any

import yaml

from slm_kube import ROOT
from slm_kube.manifests import Manifests, Object

NAME = "slm-ocr"
ROUTE_KINDS = ("HTTPRoute", "GRPCRoute", "TCPRoute", "TLSRoute", "UDPRoute")
_GROUP = "gateway.networking.k8s.io"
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


def _on_the_gateway(policy: Object, namespace: str) -> bool:
    """Whether the policy is attached to the whole of the gateway, which is in
    ``namespace``: from that namespace, to no one listener, and by name."""
    return policy["metadata"].get("namespace") == namespace and any(
        (ref.get("group"), ref.get("kind"), ref.get("name"), ref.get("sectionName"))
        == (_GROUP, "Gateway", NAME, None)
        for ref in policy["spec"].get("targetRefs", [])
    )


def _is_the_gateway(parent: dict[str, Any], route: str, namespace: str) -> bool:
    """Whether ``parent``, named by a route of the namespace ``route``, is the
    gateway, which is in ``namespace``."""
    return (
        parent.get("group", _GROUP),
        parent.get("kind", "Gateway"),
        parent.get("namespace", route),
        parent["name"],
    ) == (_GROUP, "Gateway", namespace, NAME)


def key_problems(objects: Manifests) -> list[str]:
    """Why a route could be served with no API key, or nothing (C133, S4): the
    gateway has no ``SecurityPolicy`` with ``apiKeyAuth``, a route attaches to
    something else, or another ``SecurityPolicy`` lacks the same ``apiKeyAuth``.
    Envoy Gateway does not merge policies: one on a route, a rule or a listener
    takes the place of the gateway's there, so every other one is held to it,
    whatever it targets and however."""
    namespace = objects.one("Gateway", NAME)["metadata"]["namespace"]
    policies = [o for o in objects.objects if o["kind"] == "SecurityPolicy"]
    keys = [
        policy["spec"]["apiKeyAuth"]
        for policy in policies
        if _on_the_gateway(policy, namespace) and "apiKeyAuth" in policy["spec"]
    ]
    if not keys:
        return [f"no SecurityPolicy with apiKeyAuth is attached to the Gateway {NAME}"]
    problems = [
        f"SecurityPolicy/{policy['metadata']['name']} has not the Gateway's apiKeyAuth"
        for policy in policies
        if policy["spec"].get("apiKeyAuth") != keys[0]
    ]
    problems += [
        f"{route['kind']}/{route['metadata']['name']} attaches to {parent}, "
        f"not to the Gateway {NAME} alone"
        for route in objects.objects
        if route["kind"] in ROUTE_KINDS
        for parent in route["spec"].get("parentRefs", [])
        if not _is_the_gateway(
            parent, route["metadata"].get("namespace", ""), namespace
        )
    ]
    return problems
