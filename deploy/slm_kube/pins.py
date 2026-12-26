"""What ``just kind-up`` downloads, each by version and SHA-256. The images the
cluster runs are pinned in the manifests themselves, and the node image in
``deploy/kind/cluster.yaml``; ``docs/kubernetes.md`` says how to raise them."""

from dataclasses import dataclass

KIND_VERSION = "v0.33.0"
# https://github.com/kubernetes-sigs/kind/releases/download/<version>/kind-<os>-<arch>
KIND_SHA256 = {
    "darwin-amd64": "5a99f26f57246dc9319dd294803313197a0f34d33c525b3ea8b655db5916ece0",
    "darwin-arm64": "0c8c7dbe5e23594a198b786c4bc13dacc101fa6196b0cb0b23a1ca44e61f4b4f",
    "linux-amd64": "aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d",
    "linux-arm64": "20022bee6cfcd5086cb7234d218e3454e6090022f2a8f55d1fa7fcf42c3867a2",
}

KUBECTL_VERSION = "v1.37.0"
# https://dl.k8s.io/release/<version>/bin/<os>/<arch>/kubectl
KUBECTL_SHA256 = {
    "darwin-amd64": "d5276c0f4fde77fc446070290f345944a7f1fda153df6b960e5fde93b7a9bccd",
    "darwin-arm64": "583beedaebe422e71d3f1a96acef8b1fef86ea2f09a45ad01aa6c9ce287c1380",
    "linux-amd64": "6129359f4e1f3848a5572ccb0b26cf28b8ca08cef38c95a765b2f64a2c961a2f",
    "linux-arm64": "922df28df248cc00a9e025f947704f1d1482de64ece54cfe57e61f19eaf1eef3",
}

# The hooks' gitleaks, which a test runs the project's configuration with.
GITLEAKS_VERSION = "8.30.1"
# https://github.com/gitleaks/gitleaks/releases/download/v<version>/
# gitleaks_<version>_<os>_<x64|arm64>.tar.gz
GITLEAKS_SHA256 = {
    "darwin-amd64": "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709",
    "darwin-arm64": "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
    "linux-amd64": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    "linux-arm64": "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
}


@dataclass(frozen=True)
class Manifest:
    """A release manifest, kept in a ``downloads/`` directory that git ignores."""

    url: str
    sha256: str
    path: str
    """Where it is kept, under ``deploy/kubernetes/platform/kind/``."""


KEDA = Manifest(
    url=("https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2.yaml"),
    sha256="92f869dfbc7f028cdde5f976dc6d3851d746783c47c2f8f68d8ff689f97c89e0",
    path="keda/downloads/keda-2.21.2.yaml",
)
PROMETHEUS_OPERATOR = Manifest(
    url=(
        "https://github.com/prometheus-operator/prometheus-operator/releases/"
        "download/v0.96.0/bundle.yaml"
    ),
    sha256="c376a7be496538663958e2ac55ac726857f6b785384af9aa69f2bf4499b42be2",
    path="monitoring/downloads/prometheus-operator-v0.96.0.yaml",
)
ENVOY_GATEWAY = Manifest(
    url=(
        "https://github.com/envoyproxy/gateway/releases/download/v1.10.1/install.yaml"
    ),
    sha256="fee298f4b50aecf1e61a356ca89df7efa12b07e897ed1e1a86f57e9fbe0ffb70",
    path="envoy-gateway/downloads/install-v1.10.1.yaml",
)
MANIFESTS = (KEDA, PROMETHEUS_OPERATOR, ENVOY_GATEWAY)

# The local registry's image, CNCF Distribution (C109).
REGISTRY_IMAGE = (
    "registry:3@sha256:b16f50434f3fc0f545c4b340b166b0d80f229c027859729bff1407396d006586"
)
