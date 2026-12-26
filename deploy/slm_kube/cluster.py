"""``just kind-up``, ``just kind-deploy`` and ``just kind-down``."""

import itertools
import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from slm_kube import (
    CLUSTER,
    CONTEXT,
    DASHBOARDS,
    DEPLOY,
    NAMESPACE,
    OVERLAYS,
    PLATFORM,
    SCALED,
    gateway,
    kind_secrets,
    manifests,
    project_images,
    registries,
    tools,
)
from slm_kube.registries import Image

KUBECONFIG = tools.CACHE / "kind" / f"{CLUSTER}.kubeconfig"
IN = f"--namespace={NAMESPACE}"
CONFIG = DEPLOY / "kind" / "cluster.yaml"
GPUS = 2
GPU_TAINT = "nvidia.com/gpu=present:NoSchedule"
_RELOADER = "--prometheus-config-reloader="
# How a password is among kubectl's arguments: the variable that valkey-cli reads,
# and valkey-benchmark's flag.
_AUTH_VARIABLE = "VALKEYCLI_AUTH="
_AUTH_FLAG = "-a"


def _redacted(text: str, arguments: tuple[str, ...]) -> str:
    """``text`` without the passwords among ``arguments``."""
    passwords = [
        argument.removeprefix(_AUTH_VARIABLE)
        for argument in arguments
        if argument.startswith(_AUTH_VARIABLE)
    ]
    passwords += [
        value for flag, value in itertools.pairwise(arguments) if flag == _AUTH_FLAG
    ]
    for password in filter(None, passwords):
        text = text.replace(password, "[redacted]")
    return text


def kubectl(
    *arguments: str,
    stdin: str | None = None,
    check: bool = True,
    timeout: float = 600,
) -> subprocess.CompletedProcess[str]:
    """``kubectl`` against the kind cluster, and nothing else. An error of it
    leaves out the passwords among ``arguments``."""
    command = [
        str(tools.kubectl()),
        "--kubeconfig",
        str(KUBECONFIG),
        "--context",
        CONTEXT,
        *arguments,
    ]
    try:
        ran = subprocess.run(  # noqa: S603 - no shell
            command,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # Its message holds the command, so it is raised again without it.
        shown = _redacted(" ".join(command), arguments)
        raise subprocess.TimeoutExpired(shown, timeout) from None
    if check and ran.returncode != 0:
        failure = f"kubectl {' '.join(arguments)} failed:\n{ran.stderr}"
        raise RuntimeError(_redacted(failure, arguments))
    return ran


def _kind(*arguments: str) -> str:
    ran = subprocess.run(  # noqa: S603 - no shell
        [str(tools.kind()), *arguments],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    if ran.returncode != 0:
        raise RuntimeError(f"kind {' '.join(arguments)} failed:\n{ran.stderr}")
    return ran.stdout


def exists() -> bool:
    return CLUSTER in _kind("get", "clusters").split()


def overlay_with_stand_ins() -> manifests.Manifests:
    """The kind overlay rendered from a copy with Secrets and tags of its own, so
    that listing its images needs no file of ``just kind-secrets`` or
    ``just kind-deploy``."""
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "kubernetes"
        shutil.copytree(
            DEPLOY / "kubernetes",
            copy,
            ignore=shutil.ignore_patterns("downloads", "secrets", "image-tag"),
        )
        kind_secrets.write(copy / "overlays" / "kind" / "secrets")
        project_images.write_tag("stand-in", copy / "overlays" / "kind" / "image-tag")
        return manifests.render(copy / "overlays" / "kind", str(tools.kubectl()))


def platform_objects() -> manifests.Manifests:
    tools.platform_manifests()
    return manifests.render(PLATFORM, str(tools.kubectl()))


def referenced_images(objects: manifests.Manifests) -> set[str]:
    """Every image the objects name: their containers', Prometheus', the
    reloader's that the operator adds, and those of the gateway's settings."""
    found = {c["image"] for c in objects.containers()} | set(gateway.images(objects))
    for object_ in objects.objects:
        if object_["kind"] == "Prometheus":
            found.add(object_["spec"]["image"])
    for container in objects.containers():
        found |= {
            argument.removeprefix(_RELOADER)
            for argument in container.get("args", [])
            if argument.startswith(_RELOADER)
        }
    return found


def third_party_images() -> list[Image]:
    """Every third-party image of the overlays and the platform."""
    references = referenced_images(platform_objects())
    references |= referenced_images(overlay_with_stand_ins())
    production = manifests.render(OVERLAYS / "production", str(tools.kubectl()))
    references |= referenced_images(production)
    return sorted(
        (
            Image.parse(reference)
            for reference in references
            if re.split("[:@]", reference.rsplit("/", 1)[-1])[0]
            not in manifests.PROJECT_IMAGES
        ),
        key=lambda image: image.source,
    )


def _step(name: str, since: float) -> float:
    now = time.monotonic()
    print(f"{name}: {now - since:.0f} s", flush=True)
    return now


def nodes() -> list[str]:
    return _kind("get", "nodes", "--name", CLUSTER).split()


def _mirror_registries() -> None:
    registries.connect("kind")
    for node in nodes():
        for name, hosts in registries.node_hosts().items():
            directory = f"/etc/containerd/certs.d/{name}"
            registries.docker(
                "exec",
                "--interactive",
                node,
                "sh",
                "-c",
                f"mkdir -p {directory} && cat > {directory}/hosts.toml",
                stdin=hosts,
            )


def _pool_node(pool: str) -> str:
    """The one node of ``pool``."""
    selector = f"slm-ocr.dev/pool={pool}"
    names = kubectl(
        "get", "nodes", "--selector", selector, "--output", "name"
    ).stdout.split()
    [name] = names
    return name.removeprefix("node/")


def gpu_node() -> str:
    return _pool_node("gpu")


def cpu_node() -> str:
    return _pool_node("cpu")


def _fake_gpus() -> None:
    """Advertise GPUs on the GPU node and taint it (C95)."""
    node = gpu_node()
    patch = [
        {
            "op": "add",
            "path": "/status/capacity/nvidia.com~1gpu",
            "value": str(GPUS),
        }
    ]
    kubectl(
        "patch",
        "node",
        node,
        "--subresource=status",
        "--type=json",
        "--patch",
        json.dumps(patch),
    )
    kubectl("taint", "node", node, GPU_TAINT, "--overwrite")
    kubectl(
        "wait",
        f"node/{node}",
        "--for=jsonpath={.status.allocatable.nvidia\\.com/gpu}=" + str(GPUS),
        "--timeout=60s",
    )


def _apply(objects: list[manifests.Object]) -> None:
    kubectl(
        "apply",
        "--server-side",
        "--filename=-",
        stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}),
    )


def _dashboards() -> manifests.Object:
    """The ConfigMap of the dashboards that Grafana reads, as `kubectl create
    configmap --from-file` makes it from their directory: Kustomize takes no file
    outside its own (C107)."""
    made = kubectl(
        "create",
        "configmap",
        "grafana-dashboards",
        "--namespace=monitoring",
        f"--from-file={DASHBOARDS}",
        "--dry-run=client",
        "--output=json",
    )
    return json.loads(made.stdout)


def _apply_platform(objects: list[manifests.Object]) -> None:
    """Apply the objects, their definitions first."""
    definitions = [o for o in objects if o["kind"] == "CustomResourceDefinition"]
    _apply(definitions)
    for definition in definitions:
        kubectl(
            "wait",
            f"crd/{definition['metadata']['name']}",
            "--for=condition=Established",
            "--timeout=120s",
        )
    _apply([o for o in objects if o["kind"] != "CustomResourceDefinition"])


def _available(namespace: str) -> None:
    kubectl(
        "wait",
        "deployment",
        "--all",
        "--namespace",
        namespace,
        "--for=condition=Available",
        "--timeout=600s",
    )


def _platform() -> None:
    """Apply the platform and wait until it is ready: KEDA, the Prometheus
    Operator, Prometheus and Grafana, with its dashboards, and then Envoy
    Gateway, on its own so that its install is timed."""
    step = time.monotonic()
    objects = platform_objects().objects
    gateways = manifests.render(PLATFORM / "envoy-gateway", str(tools.kubectl()))
    rest = [o for o in objects if o not in gateways.objects]
    _apply_platform([*rest, _dashboards()])
    for namespace in ("keda", "monitoring"):
        _available(namespace)
    kubectl(
        "wait",
        "prometheus/slm-ocr",
        "--namespace=monitoring",
        "--for=condition=Available",
        "--timeout=600s",
    )
    kubectl(
        "wait",
        "apiservice/v1beta1.external.metrics.k8s.io",
        "--for=condition=Available",
        "--timeout=300s",
    )
    step = _step(
        "KEDA, the Prometheus Operator, Prometheus and Grafana are ready", step
    )
    _apply_platform(gateways.objects)
    _available(gateway.NAMESPACE)
    _step("Envoy Gateway is ready", step)


def up() -> None:
    """The registries, filled; the cluster; its fake GPUs; and the platform."""
    began = step = time.monotonic()
    registries.start()
    registries.fill(third_party_images())
    step = _step("the local registry is filled", step)
    KUBECONFIG.parent.mkdir(parents=True, exist_ok=True)
    if exists():
        export = ["export", "kubeconfig", "--name", CLUSTER]
        _kind(*export, "--kubeconfig", str(KUBECONFIG))
    else:
        _kind(
            "create",
            "cluster",
            "--config",
            str(CONFIG),
            "--kubeconfig",
            str(KUBECONFIG),
            "--wait",
            "300s",
        )
    _step("the cluster is created", step)
    _mirror_registries()
    _fake_gpus()
    _platform()
    _step(f"the cluster {CLUSTER} is up", began)
    print(f"export KUBECONFIG={KUBECONFIG}")


def apply_overlay() -> None:
    """Apply the kind overlay as it renders now."""
    overlay = manifests.build(OVERLAYS / "kind", str(tools.kubectl()))
    kubectl("apply", "--filename=-", stdin=overlay)


def deploy() -> None:
    """Build the project's images, load them into the cluster, apply the kind
    overlay, whose Secrets' files must be there, and wait for it (C94)."""
    step = time.monotonic()
    project_images.build()
    tag = project_images.tag()
    step = _step("the images are built", step)
    # To the CPU node alone, which every pod of theirs selects.
    _kind(
        "load",
        "docker-image",
        *project_images.references(tag),
        "--name",
        CLUSTER,
        "--nodes",
        cpu_node(),
    )
    step = _step("the images are loaded into the cluster", step)
    project_images.write_tag(tag)
    apply_overlay()
    # A tree with changes is built again under the same tag, so only a restart
    # makes its pods run what was loaded just now.
    if tag.endswith("-dirty"):
        kubectl("rollout", "restart", "deployment/api", "deployment/worker", IN)
    for workload in (
        "statefulset/valkey",
        "deployment/api",
        "deployment/engine",
        "deployment/worker",
    ):
        kubectl("rollout", "status", workload, IN, "--timeout=300s")
    # Ready once KEDA has read the job store and made its autoscalers. On an idle
    # cluster it then takes the worker and the engine to none.
    scaled = [f"scaledobject/{name}" for name in SCALED]
    kubectl("wait", *scaled, IN, "--for=condition=Ready", "--timeout=120s")
    # Programmed once Envoy Gateway has made its proxies and they are ready.
    kubectl(
        "wait",
        f"gateway/{gateway.NAME}",
        IN,
        "--for=condition=Programmed",
        "--timeout=300s",
    )
    _step("the stack is ready", step)


def down(*, everything: bool) -> None:
    """Delete the cluster; with ``everything``, the registries, what they hold
    and the cluster's Docker network too."""
    if exists():
        _kind("delete", "cluster", "--name", CLUSTER, "--kubeconfig", str(KUBECONFIG))
    if everything:
        registries.remove()
        if not registries.docker("ps", "--all", "--quiet", "--filter", "network=kind"):
            registries.docker("network", "rm", "kind", check=False)
