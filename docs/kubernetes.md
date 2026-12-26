# The Kubernetes target

The Kubernetes **target** is the Rust [API](api.md), the [worker](worker.md), an **engine** and the [job store](job-store.md), deployed with Kustomize from [`deploy/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/): on a [kind](https://kind.sigs.k8s.io) cluster here and in CI, with a **simulator** as its engine and fake GPUs, and in a production shape that is checked but not applied. The [milestone 9 breakdown](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-09-kubernetes.md) sets out how it is deployed and scaled. In place are [the two images](#the-images) the project builds, the cluster, its platform, the [job store](#the-job-store) on it, [the API, the worker and the engine](#the-workloads), [their autoscaling](#scaling) from zero, [default-deny network policies](#network-policies), [the scraping of their metrics](#scraping), [the dashboards](#dashboards) and, in front of the API, [the gateway](#the-gateway) with TLS and [API keys](#api-keys). Terms in **bold** are defined in [`GLOSSARY.md`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/GLOSSARY.md).

| Path | What it holds |
|---|---|
| [`deploy/kubernetes/base/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/base/) | What every cluster gets: the API, the worker, the engine and the job store, their Services and configuration, their [ScaledObjects](#scaling), their [monitors](#scraping), the [network policies](#network-policies), the [gateway](#the-gateway) and the job store's [users](#users). No namespace, no Secrets' values and no sizes that differ by cluster. |
| [`deploy/kubernetes/overlays/kind/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/overlays/kind/) | The namespace `slm-ocr`, sizes that fit a laptop's Docker, the images built here named by their tag, and Secrets generated from files that git ignores. |
| [`deploy/kubernetes/overlays/production/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/overlays/production/) | Production sizes, a storage class and image registry to fill in, and Secrets named but made by the operator. |
| [`deploy/kubernetes/platform/kind/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/platform/kind/) | What the kind cluster runs beneath the stack: KEDA, the Prometheus Operator, one Prometheus, Grafana and [Envoy Gateway](#the-gateway). |
| [`deploy/dashboards/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/dashboards/) | The [Grafana dashboards](#dashboards), as JSON. |
| [`deploy/kind/cluster.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kind/cluster.yaml) | The kind cluster. |
| [`deploy/slm_kube/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/slm_kube/) | The code behind the recipes. |
| [`deploy/tests/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/tests/) | Tests of the rendered manifests, which need no cluster, and tests on kind, marked `kubernetes`. |

The namespace enforces Pod Security's `restricted` profile and warns about it, so that the server refuses a pod that runs as root, keeps a capability or lacks a seccomp profile, and warns about a Deployment or StatefulSet whose pods it would refuse. Every container also runs with a read-only root file system and no service account token, and every third-party image is pinned by digest. [Security](#security) sets out each program's, and [network policies](#network-policies) what may connect to what.

## The images

| Image | Built from | Holds | Starts |
| --- | --- | --- | --- |
| `slm-ocr-api` | [`services/api/Dockerfile`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/services/api/Dockerfile) | The API, a Rust binary built with `cargo build --release --locked`, and the locked Python environment of `slm-ocr`, which holds the **checker**, `slm-ocr-check-document`. | `slm-ocr-api` |
| `slm-ocr-worker` | [`services/worker/Dockerfile`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/services/worker/Dockerfile) | The locked Python environment of `slm-ocr-worker`, with the **parse process**, `slm-ocr-parse-job`, and the layout model's weights in `/opt/models`. | `slm-ocr-worker` |

Neither image is published: no registry holds them, and nothing pushes one. Publishing is a decision of its own, with a licence review of what the images carry.

### Building them

```sh
just images        # both, for this machine
just test-images   # check what was built
```

Both are built from the repository's root and need Docker with Buildx. [`docker-bake.hcl`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/docker-bake.hcl) is the one definition of the builds: `just images` runs it with `docker buildx bake`, and CI with `docker/bake-action`. Each is tagged with the commit, as `slm-ocr-api:<12 digits of the commit>`, with `-dirty` added when the tree differs from the commit. Both build for `linux/amd64` and `linux/arm64`; CI builds and checks `linux/amd64`, and `just images` builds for the machine it runs on. The build downloads the base images, the crates and packages of the lock files, and the layout model's weights, which are kept only if their SHA-256 is the one the code holds.

`just images` builds on Docker's current builder, which unless you have chosen another is the BuildKit built into Docker's engine. CI builds with a `docker-container` builder, whose BuildKit image, `moby/buildkit`, is pinned by digest: the `driver-opts` value in [`ci.yml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/.github/workflows/ci.yml). A `docker-container` builder made without it pulls a tag of that image that no digest fixes, which [ADR 0005](adr/0005-licence-and-terms-constraints.md) does not cover; to build with such a builder, create it with the same value, as `docker buildx create`'s `--driver-opt`.

[`.dockerignore`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/.dockerignore) lets in the manifests, the lock files and the sources, and nothing that Git ignores.

### What they are built on

Both run on `python:3.12-slim-trixie`. The API's binary is compiled in `rust:1.100.1-slim-trixie`, the toolchain that [`rust-toolchain.toml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/rust-toolchain.toml) pins, and the environments are installed by uv from `uv.lock`, without development dependencies, editable installs or a download of Python. Every `FROM` names a multi-platform index digest beside its tag, and [`NOTICE`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/NOTICE) names each with what it carries, as [ADR 0005](adr/0005-licence-and-terms-constraints.md) asks. Dependabot watches both Dockerfiles; a new minor version of Python, Rust or uv is taken by hand.

**Compiled bytecode.** The environment is installed with `UV_COMPILE_BYTECODE=1`, and the standard library, which the base ships without bytecode, is compiled as the image is built. Without both, every check of a document and every parse process would compile what it imports again, and on a read-only root file system could keep none of it; `just image-check-cost` measures the difference for a check.

### What they run as

- UID and GID 10001, set as the image's `USER`.
- They need no writable file system: the tests run each with a read-only root file system, every capability dropped and no new privileges.
- `ORT_DISABLE_TELEMETRY=1` and `PYTHONDONTWRITEBYTECODE=1` are set; the worker's image also sets `SLM_OCR_MODELS_DIR=/opt/models`.
- The program itself is the entry point, with no shell and no init process: the API waits for every checker it starts, and the worker for every parse process.

Neither image sets where its program listens. By default the API listens on `127.0.0.1:8080` and the worker answers [its health](worker.md#health-and-readiness) on `127.0.0.1:8081`, so a container that is to be reached sets `API_LISTEN_ADDR=0.0.0.0:8080` or `WORKER_LISTEN_ADDR=0.0.0.0:8081`. The other settings are the programs' own: [the API's](api.md) and [the worker's](worker.md).

## Running it

It needs Docker, with about 8 GiB of memory for its virtual machine on a Mac; `just kind-up` downloads the pinned `kind` and `kubectl` into `~/.cache/slm-ocr/tools/` once and checks their SHA-256s.

```sh
just kind-up        # the local registry, the cluster, its fake GPUs and its platform
just kind-secrets   # the job store's passwords and users, and the gateway's certificate and test keys, in files git ignores
just kind-deploy    # build the images, load them and apply the kind overlay
just kind-test      # the tests on kind, which change the job store
just kind-down      # delete the cluster; --all deletes the registry too
```

`just kind-up` writes the cluster's kubeconfig to a file of its own, so that your current context is left as it is, and prints the `export KUBECONFIG=…` that points `kubectl` at it. `just kind-deploy` stops, naming `just kind-secrets`, when the files are missing or out of date, or the gateway's certificate has under 30 days left. It builds the two images as [`just images`](#building-them) does, loads them into the CPU node with `kind load docker-image`, writes their tag, the commit's, into the kind overlay (in `image-tag/`, which git ignores) and applies it, and waits for every workload to be ready and [the gateway](#the-gateway) to be programmed. The overlay names them with `imagePullPolicy: Never`, so that an image that was not loaded fails at once instead of being pulled. A tree with changes is built under the same `-dirty` tag each time, so the API and the worker are then restarted to run what was built.

An idle cluster runs no worker and no engine: [KEDA starts them](#scaling) when a job is submitted. Submit a document through a port forwarded to the API:

```sh
kubectl port-forward --namespace slm-ocr service/api 8080:8080   # in one terminal
curl -F document=@contracts/examples/documents/two-page-text.pdf http://127.0.0.1:8080/v1/jobs
```

or through [the gateway](#the-gateway), over TLS and with an [API key](#api-keys):

```sh
kubectl port-forward --namespace envoy-gateway-system "$(kubectl get service --namespace envoy-gateway-system \
  --selector=gateway.envoyproxy.io/owning-gateway-name=slm-ocr --output name)" 8443:443   # in one terminal
curl --cacert deploy/kubernetes/overlays/kind/secrets/gateway-ca.crt \
  -H "Authorization: Bearer $(cat deploy/kubernetes/overlays/kind/secrets/contract.api-key)" \
  -F document=@contracts/examples/documents/two-page-text.pdf https://localhost:8443/v1/jobs
```

[The dashboards](#dashboards) are at `http://127.0.0.1:3000` while a port is forwarded to Grafana:

```sh
kubectl port-forward --namespace monitoring service/grafana 3000:3000
```

### The cluster

[Three nodes](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kind/cluster.yaml) from kind's node image for Kubernetes v1.37.0: a control plane, a node labelled `slm-ocr.dev/pool=cpu` and one labelled `slm-ocr.dev/pool=gpu`. After creating them, `just kind-up` advertises 2 `nvidia.com/gpu` on the GPU node by patching its status, and taints it `nvidia.com/gpu=present:NoSchedule`, so that the scheduler places pods on it as on a real GPU pool: the engine will request a GPU and tolerate the taint, and nothing else does.

The kubelets run with `singleProcessOOMKill: true`. Without it, a container that reaches its memory limit has every process killed; with it, the kernel kills one process, the one with the highest score ([Out of memory](#out-of-memory)), so a parse that needs too much memory is killed alone and its worker goes on. It is a requirement of any cluster that runs this stack, set in the kubelet's configuration, which a managed cluster may not let its operator change.

The platform, from [`platform/kind/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/platform/kind/): KEDA 2.21.2 in `keda`; in `monitoring`, the Prometheus Operator v0.96.0 with one Prometheus v3.17.0, and Grafana 13.4.1; and [Envoy Gateway](#the-gateway) v1.10.1 in `envoy-gateway-system`. The release manifests of KEDA, the operator and Envoy Gateway are downloaded by version, checked against SHA-256s in the repository and applied with every image overridden to a digest.

### The local registry

`kind load` does not work with images pinned by digest, so the nodes pull third-party images from registries on this machine. `just kind-up` runs one CNCF Distribution registry for each upstream, Docker Hub, GitHub's and Quay's, each published on 127.0.0.1 only and attached to the cluster's Docker network, and copies into them, with `docker buildx imagetools create`, every image the manifests name: the whole multi-platform index, under its own digest. Each node's containerd is told, in a `hosts.toml` per upstream, to pull from that upstream's local registry and from nothing else. A `_default/hosts.toml` does the same for every registry that is not mirrored, naming Docker Hub's local registry in its place; without it, containerd goes to such a registry on the internet. So an image the local registries do not hold fails with `ErrImagePull` and is never pulled from a public registry. kind's own images are in its node image and are not pulled.

The registries keep what they hold in volumes, so that a machine fetches each image once; `just kind-down --all` removes them.

## The workloads

| Workload | Image | Replicas | Node | Reached by |
|---|---|---|---|---|
| `api` | [`slm-ocr-api`](#the-images) | Fixed by the overlay: kind 1, production 2 | CPU pool | Service `api:8080`, and `api-metrics:8082` for [its metrics](api.md#metrics) |
| `worker` | [`slm-ocr-worker`](#the-images) | No `replicas` field: [KEDA's](#scaling), from 0 to kind 2, production 20 | CPU pool | No Service: it reads the job stream |
| `engine` | The [simulator](simulator.md), as [`compose.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/compose.yaml) pins it | No `replicas` field: [KEDA's](#scaling), from 0 to kind 2, production 4 | GPU pool, one `nvidia.com/gpu` each | Service `engine:8000` |
| `valkey` | Valkey ([the job store](#the-job-store)) | 1 | CPU pool | Service `valkey:6379` |

Applying the manifests again leaves the replicas of the worker and the engine as they are, so that a deployment does not undo what scales them.

The **engine** runs the settings of [`simulator/config.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/simulator/config.yaml) as its arguments, which a test keeps equal; the kind overlay alone slows it, to 1.5 s before each answer, so that a job takes some seconds. The kind workers parse no PDF of more than 10 pages (`SLM_OCR_MAX_PAGES`), so that one longer ends at once as `failed`, and hand a job back after 5 s of shutting down (`WORKER_SHUTDOWN_TIMEOUT`, 25 s elsewhere). Production keeps the simulator as its engine; a real engine on Kubernetes waits for a real-GPU run.

A rollout of the engine takes a replica down before its successor starts (`maxSurge: 0`), since every GPU may be in use. With one replica, a rollout therefore leaves no engine until the new one is ready; an attempt that fails for that is handed back, not counted.

No pod is given the environment variables that Kubernetes would add for each Service (`enableServiceLinks: false`): names such as `ENGINE_PORT` share the programs' `API_`, `WORKER_` and `SLM_OCR_` style and nothing reads them.

### Probes and shutdown

| | Startup | Liveness | Readiness | On shutdown | Grace period |
|---|---|---|---|---|---|
| `api` | `/healthz`, up to 60 s for its [check at startup](api.md#the-check-at-startup) | `/healthz` | `/readyz`: the job store answers | `preStop` sleeps 5 s, then it [drains](api.md#running-it) for up to 25 s | 40 s |
| `worker` | `/healthz`, which answers once it listens, before its [check](worker.md#the-check-at-startup) | `/healthz` | `/readyz`: its engine is ready and the job store answers | [Attempts run on](worker.md#shutting-down) for up to 25 s, then are handed back within 3 s | 40 s |
| `engine` | `/health` | | `/health` | `preStop` sleeps 5 s, then it finishes the requests in flight for up to 30 s | 45 s |

The `preStop` sleep is Kubernetes' own `sleep` action, which needs no shell in the image: the Service drops the pod before it stops taking connections.

The worker listens before its check at startup, so its startup probe passes at once and does not wait for the check. Readiness is what holds the pod back: `/readyz` answers 503 until the check has passed and the engine answers.

A worker pod whose engine has no replica is unready, and takes no job, until the engine is back. An API pod is unready while the job store is down and ready again when it is back, without a restart.

A deleted worker pod lets its job finish if it ends within `WORKER_SHUTDOWN_TIMEOUT`, and otherwise hands it back, not counted, to another worker.

### Resources

Memory is limited, from [measurements](worker.md#what-a-parse-takes), and CPU is not: ONNX Runtime sizes its threads from the node's CPUs, and a check and a parse are bounded in time already, so a CPU quota would only slow them.

| | kind request | kind limit | production request | production limit |
|---|---|---|---|---|
| `api` | 100m, 512 MiB | 4 GiB | 1 CPU, 8 GiB | 8 GiB |
| `worker` | 250m, 1 GiB | 3 GiB | 2 CPUs, 3 GiB | 3 GiB |
| `engine` | 100m, 512 MiB, 1 GPU | 3 GiB, 1 GPU | 100m, 8 GiB, 1 GPU | 8 GiB, 1 GPU |

- **The worker's limit** is above the largest resident peak measured for a parse, 2,050 MiB, and the worker's own process, for one job at a time (`WORKER_MAX_JOBS` 1). `WORKER_JOB_MEMORY` caps the parse process's address space, which is not what the limit counts.
- **The API's limit** holds `API_MAX_CHECKS` checks of up to 1.75 GiB each and `API_MAX_SUBMISSIONS` submissions of about 25 MiB each ([submitting a document](api.md#submitting-a-document)): kind 2 and 8, production 4 and 16. `API_MAX_CHECKS` is always set, never left to the node's CPUs.
- **The engine's limit** is for the [simulator](simulator.md#memory), which holds about 32 MB for each request in flight or waiting: kind's two workers have up to 64, and the largest peak measured was 2,129 MiB. Production's is calculated from that for about six busy workers to each engine. `GOMEMLIMIT` is 80% of each. No figure is set for a real engine; its memory is set with its container.
- The API is not autoscaled: its own limits bound its work, and its replicas are part of [the job store's arithmetic](#sizing).

### Out of memory

**A cluster that runs this stack must run its kubelets with `singleProcessOOMKill: true`.** By default, a container that reaches its memory limit has every process in it killed. With it, the kernel kills only the process with the highest score: the parse process and the checker each raise their own `oom_score_adj` to 1000 before they read, so a parse that needs too much memory is killed alone, its attempt [counted](job-store.md#attempts) and the worker going on, and a check that does is killed alone, its submission answered 503 `service_unavailable`. It is set in the kubelet's configuration, which a managed cluster may not let its operator change. Without it, the container is restarted: another worker takes the job back after `WORKER_CLAIM_IDLE` and the attempt is counted, so nothing accepted is lost, but recovery is slower, and an API pod's submissions in flight fail. The kind cluster sets it ([`cluster.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kind/cluster.yaml)), and [the tests on kind](#in-ci) show each kill.

### Security

| | `api` | `worker` | `engine` | `valkey` |
|---|---|---|---|---|
| UID and GID | 10001 | 10001 | 65532 | 999 |

Each runs as its image's user, never root, with every capability dropped, no privilege escalation, the `RuntimeDefault` seccomp profile, a read-only root file system and no service account token; none needs a writable `/tmp`. The programs have their [job store users](#users) alone, from Secrets, and the parse process and the checker are never given the job store's URL.

Grafana runs in the kind platform alone, as UID 472 with the same restrictions. Whoever can reach it may read every dashboard and query Prometheus, and there is no account to sign in to: it is a contributor's view of a cluster on their own machine, not for a shared one. No ingress policy restricts it or Prometheus, so any pod outside the namespace reaches them; the stack's own pods do not, since their egress is [closed to them](#network-policies).

### Network policies

Everything in the namespace is closed by default: a policy denies all ingress and egress, and the others of [`base/network-policies/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/base/network-policies/) open each flow the programs need, and no other.

| From | To | Port | Why |
|---|---|---|---|
| Anyone, inside or outside the cluster | `api` | 8080 | [The gateway](#the-gateway) and other clients submit documents and read jobs; a later task of milestone 12 narrows this to the gateway |
| `api` | `valkey` | 6379 | Jobs and their results |
| `worker` | `valkey` | 6379 | The job stream |
| `worker` | `engine` | 8000 | Recognition requests |
| KEDA's operator, in `keda` | `valkey` | 6379 | [Scaling](#scaling) reads the job stream's length |
| Prometheus, in `monitoring` | `api` | 8082 | [The API's metrics](api.md#metrics) |
| Prometheus, in `monitoring` | `worker` | 8081 | [The worker's metrics](worker.md#metrics) |
| Prometheus, in `monitoring` | `engine` | 8000 | The engine's metrics |
| Every pod of the namespace | the cluster's DNS | 53, TCP and UDP | The names of the Services |

- **The engine has one port**, which serves `/metrics` and `/admin/config` alike, and a network policy cannot tell paths apart: admitting Prometheus to scrape it admits it to `/admin/config`, which takes no credentials. That is accepted for the simulator, whose image has no second port.
- **The namespaces and labels** of KEDA and Prometheus are those their publishers give them: the namespace `keda` and the label `app: keda-operator`; the namespace `monitoring` and the label `app.kubernetes.io/name: prometheus`. The cluster's DNS is the pods of `kube-system` labelled `k8s-app: kube-dns`. A cluster that runs any of them elsewhere, or a DNS cache on each node, patches the policies in its overlay. Those namespaces get no default-deny policy of their own, so KEDA reaches Prometheus, and so does Grafana, without any rule here.
- **A pod of your own** in the namespace reaches the API and the DNS, and nothing else: give it a policy of its own for what it needs, on both ends, as [`just kind-measure`](#measurements) does for its benchmark pod.
- **Not restricted:** a node reaches its own pods, so the kubelet's probes pass; and `kubectl port-forward` and `kubectl exec` reach a pod from inside it.
- **The API server's proxy is restricted** (`kubectl proxy`, `…/pods/NAME:PORT/proxy/…`): it connects from the control-plane node, so what it sends to a pod on another node is dropped unless a rule admits that source, as only `api`'s 8080 does here. Use `kubectl port-forward` instead.
- **The cluster must enforce them.** kind's own CNI does; a CNI that does not ignores them without a word. A connection made before a policy is applied survives it, so the overlays render the policies before every workload, and `kubectl apply` makes them first. On a cluster that already ran the stack without them, restart its pods to end the connections made before.

[The tests on kind](#in-ci) open each connection from a fresh pod or from the program's own and check that it is let through or dropped.

## The gateway

[Envoy Gateway](https://gateway.envoyproxy.io) v1.10.1 stands in front of the API: its proxy terminates TLS and passes the contract's jobs on to the Service `api`. It is configured with the [Gateway API](https://gateway-api.sigs.k8s.io)'s resources and Envoy Gateway's own, in [`base/gateway/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/base/gateway/); the [milestone 12 breakdown](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-12-gateway.md) (C131 to C137) sets out what it does. Every route on it needs an [API key](#api-keys). Rate limits, and the narrowing of the API's network policy to the gateway, are later tasks of that milestone: until then the gateway limits no client, and the API still takes connections from any pod in the cluster, which reaches it with no key.

| Object | Name | What it says |
|---|---|---|
| `GatewayClass` | `slm-ocr` | Envoy Gateway's controller serves its gateways |
| `Gateway` | `slm-ocr` | One HTTPS listener on 443 with the certificate of the Secret `gateway-tls`; no plain-HTTP listener |
| `EnvoyProxy` | `slm-ocr` | The proxies: their image by digest, the CPU pool, a read-only root, an access log without query strings; kind 1 replica with a `ClusterIP` Service, production 2 behind a `LoadBalancer` |
| `SecurityPolicy` | `slm-ocr` | On the `Gateway`: every route needs an [API key](#api-keys) |
| `ValidatingAdmissionPolicy` and its binding | `slm-ocr-gateway-api-keys` | The keys' Secret takes [no value the gateway cannot read](#api-keys) |
| `HTTPRoute` | `api` | The path prefix `/v1/jobs` to the Service `api`, port 8080, with a timeout of 90 s |
| `ClientTrafficPolicy` | `slm-ocr` | TLS 1.2 at least |

**Only the contract's jobs are routed.** `/healthz`, `/readyz`, the metrics and every path outside `/v1/jobs` are answered 404 by the gateway itself, and a plain-HTTP request to its port is not answered. `Location` stays the relative `jobs/<job_id>`, which resolves behind the gateway unchanged. The hop from the proxy to the API is plain HTTP inside the cluster.

**The route's timeout** bounds what the API may take once the gateway has received a request in full, not the upload, which Envoy does not count. It is 90 s, above the 55 s of `API_SUBMISSION_WAIT` (10 s) for a turn, `API_REDIS_POOL_TIMEOUT` (5 s) for one connection, `API_CHECK_TIMEOUT` (10 s) for the check and [30 s](api.md#configuration) for the job store to answer one command; Envoy's default of 15 s would answer 504 to a submission the API was still working on.

**What the 55 s does not cover.** It is not the most the API may take:

- The wait for a check slot. At most `API_MAX_CHECKS` [checks](api.md#document-checks) run at once, and `API_CHECK_TIMEOUT` starts only once a check has its slot. With kind's 8 submissions and 2 checks, or production's 16 and 4, a submission can wait up to 30 s more for one.
- The job store's other commands. A submission sends several (`XLEN`, `INFO memory`, `SET`, then the transaction that queues the job), each behind its own wait for a connection (up to 5 s) and each with its own 30 s limit, and no timeout covers the request as a whole.

With a healthy job store the API answers within about 50 s (10 + 30 + 10), so 90 s holds. **With a slow job store the gateway can answer 504 while the API goes on to queue the job.**

A test renders each overlay and fails if the timeout is not above the 55 s as its settings make it, and a test on kind has an answer that comes 20 s after its request passed through, where a route with no timeout of its own answers 504.

### Its install

`just kind-up` installs Envoy Gateway from its release's `install.yaml`, downloaded by version and checked against a SHA-256 in [`pins.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/slm_kube/pins.py), which carries Envoy Gateway's custom resources and the Gateway API v1.6.1's. [`platform/kind/envoy-gateway/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/platform/kind/envoy-gateway/) overrides every image to its digest, the shutdown manager's in the controller's configuration among them, and leaves out the rate-limit service's, which local limits do not use. Its manifests are applied server-side, as its custom resources are too large for a client-side apply. Controller and proxies run in `envoy-gateway-system`; the proxies' image is the version and digest Envoy Gateway v1.10.1 itself defaults to.

**The controller can read every Secret in the cluster.** `install.yaml` gives it `get`, `list` and `watch` on Secrets through a `ClusterRole`, so it can read the job store's passwords, and counts among what can. Limiting what it watches to some namespaces would not change that here, since the Secrets it must read, the gateway's certificate, sit in `slm-ocr` beside the job store's; only a namespace of its own for the `Gateway` and its Secrets would, with more cross-namespace references to keep right. So the install is kept as its publisher ships it.

**Its pods.** The proxies run as the user 65532 with every capability dropped, no privilege escalation, the `RuntimeDefault` seccomp profile, no service account token and a read-only root file system; the `EnvoyProxy` sets the last, and Envoy Gateway the rest by default. The controller keeps its publisher's settings, with a token that reads what its `ClusterRole` allows.

**Measured** on kind v0.33.0 with Kubernetes v1.37.0 and the kind overlay, the install by `just kind-up`, its images already in the local registry, and the memory, the runtime's working set as `crictl stats` reads it, by the gateway's tests of `just kind-test`: on GitHub's `ubuntu-24.04` runner (4 CPUs, 16 GB, [run](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51905084293/job/160477368466)), ready 13 s after its manifests were applied, with the controller at 39 MiB, the proxy at 17 MiB and its shutdown manager at 19 MiB after the contract suite had passed through it. On an Apple M6 MacBook with 32 GB (macOS 27.2.1), in Docker Desktop 29.9.3's virtual machine with 12 CPUs and 7.75 GiB, ready after 14 s, and 51, 37 and 21 MiB after the tests other than the contract suite, with the machine short of memory and the controller restarted twice for a lost leader lease; the three nodes then used about 2.3 GiB of the virtual machine.

### TLS

**On kind**, `just kind-secrets` makes a certificate authority and a server certificate, ECDSA P-256 and valid for 90 days, for `localhost`, `127.0.0.1` and `api.slm-ocr.test` (`.test` is reserved, RFC 6761), in [`overlays/kind/secrets/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/overlays/kind/secrets/): the overlay makes the Secret `gateway-tls` from them, and `gateway-ca.crt` is what a client trusts. The authority's key is not kept. Running it again keeps the certificate until 30 days before it expires. The [contract suite](contract.md) trusts the authority through `SSL_CERT_FILE`, which its HTTP client, HTTPX, reads; `curl` takes `--cacert`.

**In production**, the operator installs Envoy Gateway v1.10, as KEDA is installed, and provides the Secret `gateway-tls` in `slm-ocr`, of type `kubernetes.io/tls`, from [cert-manager](https://cert-manager.io) or otherwise: the manifests only name it. The proxies' Service is a `LoadBalancer`; every route through it needs an [API key](#api-keys), so the operator also creates the keys' Secret. The kind cluster installs no cert-manager, which would add images and custom resources for one certificate.

### API keys

A [`SecurityPolicy`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/gateway/securitypolicy.yaml) with `apiKeyAuth` on the `Gateway` asks every call on every route for a key, which a client sends as `Authorization: Bearer <key>`. A call with no key, a wrong or deleted one, or one anywhere else, such as in a query parameter or under another header, is answered 401 by the gateway and never reaches the API. The gateway takes the `Authorization` header out of the request it passes on, and sends the client's ID in `x-slm-ocr-client`, replacing any value the client sent.

**Add no other policy without the same keys.** Envoy Gateway does not merge policies: a `SecurityPolicy` on a route, a rule or a listener takes the place of the `Gateway`'s there, so one added for CORS alone, say, would serve that route with no key. A test renders each overlay and fails on any other `SecurityPolicy` without the same `apiKeyAuth`, and on a route attached to anything but this `Gateway`. It cannot see what a cluster's operator adds by other means: give such a policy the same `apiKeyAuth`.

**Issued.** A key is `slmocr_` followed by 32 random bytes in base64url, 43 characters:

```sh
uv run --locked --directory deploy python -m slm_kube keys new <client>
```

It prints the key alone, with no newline. The client ID is letters, digits, `.`, `_` and `-`. The prefix lets the repository's [`.gitleaks.toml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/.gitleaks.toml) find a key committed by mistake, which the hooks of `just hooks` check for.

**Stored.** In the Secret `gateway-api-keys` in `slm-ocr`, one entry per client ID, with the key as its value, which must be ASCII and not empty: `apiKeyAuth` keeps keys as they are, not hashed. [Encrypt Secrets at rest](https://kubernetes.io/docs/tasks/administer-cluster/encrypt-data/), and limit who can read them in `slm-ocr`; [the gateway's controller can](#its-install). Envoy holds the keys in its configuration, marked sensitive, so its configuration dump shows them redacted.

On kind, `just kind-secrets` writes keys for the clients `contract`, `mcp` and `limit-test` into `overlays/kind/secrets/<client>.api-key`, which git ignores, and the overlay makes the Secret from them; running it again keeps them. In production the operator creates the Secret, from the repository's root. The commands go on only if a key was made:

```sh
umask 077
uv run --locked --directory deploy python -m slm_kube keys new partner > partner.api-key &&
  test -s partner.api-key &&
  kubectl create secret generic gateway-api-keys --namespace slm-ocr --from-file=partner=partner.api-key
```

Delete the file once the client has its key; git ignores `*.api-key` in this repository.

**Rotated.** Add the client's new key under a new client ID and give it to the client. Both keys are taken until the old one is deleted, so the client is never without one:

```sh
umask 077
uv run --locked --directory deploy python -m slm_kube keys new partner.2027-01 > partner.api-key &&
  test -s partner.api-key &&
  printf '{"stringData":{"partner.2027-01":"%s"}}' "$(cat partner.api-key)" |
  kubectl patch secret gateway-api-keys --namespace slm-ocr --type=merge --patch-file=/dev/stdin
```

The patch is read from standard input so that the key is in no process's arguments.

**Revoked.** Once the client uses its new key, or at once for a key that leaked, delete the entry:

```sh
kubectl patch secret gateway-api-keys --namespace slm-ocr --type=merge --patch='{"data":{"partner":null}}'
```

The gateway takes up a change to the Secret by itself, with no pod restarted. **A key is revoked once a call with it is answered 401**: make that call. Until then the proxies may still hold it, as they keep their last configuration whenever Envoy Gateway fails to build a new one, or is not running.

**A value the gateway cannot read is refused.** An empty value, or one that is not UTF-8 text, makes Envoy Gateway v1.10.1 fail to build the proxies' configuration: the proxies keep the last one, with every key it held, so a key deleted from then on is still taken, and no call is answered 500. The [`ValidatingAdmissionPolicy`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/gateway/validatingadmissionpolicy.yaml) `slm-ocr-gateway-api-keys` refuses to create or update the Secret `gateway-api-keys` in `slm-ocr` with a value that is empty or not ASCII, which no key issued here is. It is cluster-scoped, so applying it needs that permission.

The policy does not check a Secret stored before it was applied, or while it or its binding was gone. This checks one, and changes nothing:

```sh
kubectl annotate secret gateway-api-keys --namespace slm-ocr slm-ocr/check=1 --overwrite --dry-run=server
```

A Secret that holds such a value is refused, with the client IDs at fault. Remove or replace all of them in one update, which the policy takes; until then it refuses every other. Then confirm with a call that each key deleted meanwhile is answered 401.

**What closes the gateway.** If `gateway-api-keys` is missing, or two client IDs hold the same key, the gateway answers **every** call 500 and passes none on.

**Never logged.** The API never gets the key. The proxy's access log records no request header but the user agent, `X-Forwarded-For`, `X-Request-Id` and the authority, and writes the path without its query (Envoy's `%PATH(NQ)%`), so that a key sent in the query by mistake is not written; a test on kind looks for one in the logs of the proxy, the controller and the API, and in the proxy's configuration dump. A key that a client puts in the path itself, or in one of those headers, would be written. Keep the proxy's log level at its default: at `debug`, Envoy logs each request's headers, `Authorization` among them.

## Scaling

KEDA scales the worker and the engine from zero and back, on the job stream: the `ScaledObject`s of [`base/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/base/), with each overlay's maximum, polling and cool-down. The API is not autoscaled.

Both read `XLEN` of `slm-ocr:jobs`, the number of jobs unfinished: an entry is deleted only when its job ends, so the length counts the jobs waiting and those a worker holds, a dead worker's and a handed-back one among them ([ADR 0003](adr/0003-redis-streams-for-job-delivery.md#second-amendment-2026-12-25-autoscaling-reads-the-jobs-unfinished)). The scaler therefore keeps a worker for every job that needs one, and allows none only when the stream is empty. It signs in as the job store's [user `keda`](#users), which may send `PING` and read that length and nothing else, with the Secret `keda-redis` through a `TriggerAuthentication`.

| | `worker` | `engine` |
|---|---|---|
| Replicas wanted | One for each job, up to the maximum (`streamLength` is `WORKER_MAX_JOBS`, 1) | 1 while any job is unfinished, and [one more for every 2 requests waiting](#scaling-on-the-engines-queue) at the engines |
| Minimum | 0 | 0 |
| Maximum, kind and production | 2 and 20 | 2 and 4, the GPUs of the cluster's pool |
| Polling, kind and production | 5 s and 30 s | the same |
| Cool-down before zero | 30 s and 300 s | the same |
| Scale-down window | 0 s and 300 s | the same |
| While the job store cannot be read | The replicas stay | The replicas stay |

**Production's 4 engines** is a sizing assumption, not a measured figure: a pool of 4 GPUs, one engine on each, which covers the 20 workers at about six busy workers to an engine. Set the engine's `maxReplicaCount` to the GPUs of your pool.

**Up.** KEDA polls the stream, and on the first job it takes a Deployment from none to one replica. Beyond one, the HorizontalPodAutoscaler that KEDA makes (`keda-hpa-worker`, `keda-hpa-engine`) asks for one worker for each unfinished job, and for the engines the formula's value, at the controller manager's interval, 15 s by default. A job submitted to an idle cluster waits for the engine and a worker to start: a worker whose engine is not ready takes nothing, so the job waits in the stream rather than failing.

**Down.** The HPA lowers the workers as the jobs end, down to one, and the engines as their queue empties, down to one; KEDA takes the last of each to none once the stream has been empty for the cool-down. A scale-down may remove a worker that has a job running, since Kubernetes does not know which one is busy. It lets the attempt run for up to `WORKER_SHUTDOWN_TIMEOUT` and then hands the job back, not counted, to another worker: nothing is lost, but a job longer than that is run again from the start. An operator can choose which pod goes first with the annotation `controller.kubernetes.io/pod-deletion-cost`.

### Scaling on the engine's queue

The engine's `ScaledObject` has two triggers, combined by the formula `(jobs ?? 1) > 0 ? 1 + ceil((queue ?? 0) / 2) : 0`, whose value is the number of engines wanted:

- `jobs`, the job stream's length, as the worker's. One engine for any unfinished job: `XLEN` can pass the API's limit on unfinished jobs by the submissions in progress, so a plain target of that limit would ask for two. It exists when no engine does, so it is what wakes the engine from none.
- `queue`, Prometheus's answer to `sum(vllm:num_requests_waiting{namespace="slm-ocr"})`, the requests waiting at every engine as it last [scraped](#scraping) them. One engine more for every 2, or part of 2, which is the simulator's `--max-num-seqs`, the requests it takes at once; a test keeps the two equal. With no engine there is no series, which reads 0 and is no error (`ignoreNullValues`). With no job the formula is 0 whatever waits.

One job can be enough to ask for a second engine: the pipeline keeps up to 32 recognition requests in flight for a parse, and the simulator takes 2. The queue is read as late as Prometheus's last scrape, and the HPA acts at its own interval, so an engine is added some seconds after requests begin to wait. The address is the Service the Prometheus Operator makes in `monitoring`, `prometheus-operated`; a cluster whose Prometheus is elsewhere sets its own `serverAddress` in its overlay.

**A removed engine drains.** A scale-down, a rollout or a node's drain can remove an engine that has requests. Its `preStop` sleeps 5 s, so that the Service drops it first; then, on SIGTERM, the simulator finishes what it has, for up to 30 s, and answers new requests with 503, which the pipeline sends again. In [the test](#in-ci), an engine removed while both had requests running was drained and stopped within its 30 s, and every job ended `succeeded`.

**The drain must end within the client's resends.** The simulator's 503 keeps the connection open, and the pipeline's client may send the request again over the same one, to the same draining engine: four sends, over about 3.5 to 7 s. Where the drain outlasts them, the element fails and its job ends `partial`. The drain's length is set by everything the engine has waiting or running when it is told to stop, which it answers two at a time, and not by the time of one answer: at 1.5 s an answer, a dozen open requests take about 9 s (calculated). On kind the [test](#in-ci) removes an engine with a shallow queue, and every job ends `succeeded`; in a [run of it](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51884392618) with both engines slowed to 3 s an answer, one job of four ended `partial`. An engine with slower answers or a deeper queue is in that case. [Task 9.10](https://github.com/daharalabs/slm-ocr-pipeline/issues/207) is to have a resend reach another engine.

**When Prometheus cannot be read**, the jobs still decide. Until the trigger has failed more than 3 polls in a row, the `ScaledObject` is in error and the replicas stay as they are, so a job that arrives then waits up to three polling intervals; after that the formula reads the queue as nothing, so there is one engine while a job is unfinished and none once the stream is empty. A scale-to-zero needs no Prometheus.

**A change to the object can wake one engine.** KEDA 2.21.2 discards a read made while it rebuilds a `ScaledObject`'s scalers, as it does after a change to the object, with neither a value nor an error. The formula then sees no `jobs`, which `?? 1` answers with one engine, though the stream is empty; the engine goes again after the cool-down. Seen on kind when the queue trigger's address was changed, and read from KEDA's source.

**When the job store cannot be read**, the replicas stay as they are, a busy worker and every engine among them, since KEDA builds a `ScaledObject`'s scalers all or none, so the queue is not read either; a Deployment at none is not started, and scaling goes on once the store is back. While the store is down KEDA cannot rebuild the scaler (the `redis-streams` scaler connects as it is built, and KEDA 2.21.2 discards it after a failed read), so it makes no scaling decision and the fallback never engages: in [the test](#in-ci) the `ScaledObject`s reported no fallback and no counted failure.

Each `ScaledObject` still sets a `fallback`, for a server that answers `PING` while `XLEN` fails, as with a mistake in the ACL or a key of the wrong type. There the scaler is built and the failures are counted: after three, the workers are held as they are and the engine's formula reads the jobs as nil, which asks for one engine, and a target at none is started. Its `replicas` is 1 because with 0, KEDA would take a target whose trigger fails to none once the cool-down has passed, before those three failures, busy or not. This case is read from KEDA's source; no test here makes it.

**Measured**, by `just kind-test` on GitHub's `ubuntu-24.04` runner (4 CPUs, 16 GB) with kind v0.33.0, Kubernetes v1.37.0, KEDA 2.21.2 and the kind overlay ([run](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51891611080/job/160434124134)): after a two-page document was submitted to an idle cluster, a worker and an engine were asked for within 4.4 s and the job ended 16.4 s after it was submitted; both were at none 27.9 s after that. A job whose worker was killed with SIGKILL ended 79 s after the kill, `WORKER_CLAIM_IDLE` (60 s) among them. Four jobs at once had a second engine 25 s after they were submitted. With Prometheus unreachable, a job had an engine 3.2 s after it was submitted, and the engine was at none 26.3 s after the job ended. These are times on kind with the simulator, not of a real recogniser.

**To scale by hand**, pause KEDA for the object, which removes its HPA and leaves the replicas to you:

```sh
kubectl annotate --namespace slm-ocr scaledobject/worker autoscaling.keda.sh/paused=true
kubectl annotate --namespace slm-ocr scaledobject/worker autoscaling.keda.sh/paused-   # resume
```

`just kind-measure` pauses both at no replicas while it measures, since the entries it writes count as jobs.

**Namespace.** KEDA runs in a namespace of its own, so each trigger's address names the stack's, and so does the `queue` trigger's query, `sum(vllm:num_requests_waiting{namespace="slm-ocr"})`: each overlay writes its namespace into both. An overlay layered on `production` with a `namespace:` of its own moves the `ScaledObject`s but changes neither, since `production`'s replacements have run by then: KEDA would not scale from zero, and the queue would read 0 with no error, so no second engine. Repeat the [`replacements` block](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/overlays/production/kustomization.yaml) in that overlay, where it works unchanged and fixes both.

## Scraping

The base declares what is scraped, as the [Prometheus Operator](https://prometheus-operator.dev)'s monitors ([`api-monitor.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/api-monitor.yaml), [`worker-monitor.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/worker-monitor.yaml) and [`engine-monitor.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/engine-monitor.yaml)), and the kind platform adds KEDA's:

| Target | Monitor | Port | `job` | Metrics |
|---|---|---|---|---|
| Every API pod, through the Service `api-metrics` | `ServiceMonitor` `api` | 8082 | `api` | [the API's](api.md#metrics) |
| Every worker pod, to which no Service routes | `PodMonitor` `worker` | 8081 | `worker` | [the worker's](worker.md#metrics) |
| Every engine pod | `PodMonitor` `engine` | 8000, where requests go too | `engine` | vLLM's queue gauges, `vllm:num_requests_waiting` and `_running` |
| KEDA's operator, in `keda` | `ServiceMonitor` `keda-operator`, in `monitoring` | 8080 | `keda-operator` | What each trigger read, and errors |

Each series has the target's namespace as `namespace`, which the engine's trigger and the dashboards read, and its pod as `pod`. KEDA names the scaled object's namespace `namespace` too; its monitor sets `honorLabels`, so that `keda_scaler_*{namespace="slm-ocr"}` is the stack's and the operator's own target keeps `namespace="keda"`. No monitor sets an interval: Prometheus's own applies, 5 s on kind.

**The reference's engine is scraped by nothing** and its scaler's query asks for a label that its Prometheus does not write ([A1](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/00-reference-analysis.md)); here a test on kind fails if a target is missing or down.

**Another cluster.** The base's monitors need the operator's definitions: a cluster that runs the operator uses them as they are, if its Prometheus selects them. One without it cannot apply the overlay as it is; delete them in its overlay with a patch (`$patch: delete`) for each and write its own scrape configuration from the table above, with a `namespace` label on every series. Either way, set the `queue` trigger's `serverAddress`.

## Dashboards

Four Grafana dashboards are kept in [`deploy/dashboards/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/dashboards/):

| Dashboard | What it shows |
|---|---|
| [Jobs and scaling](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/dashboards/jobs.json) | Jobs unfinished, waiting, pending and dead-lettered; the pods up; what KEDA's triggers read, and its errors |
| [Pipeline](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/dashboards/pipeline.json) | Attempts by how they ended, seconds in each stage, pages, recognition requests and retries, entries taken back, the engine's readiness |
| [API](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/dashboards/api.json) | Requests by operation and status, their duration, refusals by reason, checks, the job store's memory against `maxmemory` and the high-water mark, and its errors |
| [Engine](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/dashboards/engine.json) | The requests waiting and running at each engine, the engines up, and what KEDA reads for them |

The files are written from [`dashboards.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/slm_kube/dashboards.py) by `just dashboards`; change the source, not the JSON, which a test compares. Each chooses its Prometheus by the variable `datasource`, so no file names one, and the namespace by `namespace`, `slm-ocr` unless chosen. On kind, `just kind-up` makes the ConfigMap `grafana-dashboards` from the directory and Grafana loads them into the folder `slm-ocr`, read-only; another Grafana imports the files.

## The job store

[Valkey](adr/0008-valkey-for-the-job-store.md), the image [`compose.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/compose.yaml) pins, unmodified, as a StatefulSet of one replica behind the Service `valkey:6379`, with a volume claim at `/data`. It runs as UID 999 with a read-only root file system, started as `valkey-server` with [its configuration](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/valkey.conf) from a ConfigMap. It stays one server: the [job store's scripts](job-store.md#what-a-worker-does) span keys that Redis Cluster would split, and a replica with failover is not part of this milestone.

**Persistence.** The append-only file, with `appendfsync always`: each write is on disk before it is answered, so a job the API has answered 202 for survives a crash of the server, where `everysec`, Valkey's default, can lose up to a second of them. [What it costs](#measurements) is below. There are no RDB snapshots. A deleted pod comes back with everything it held, pending entries among it.

**Probes and shutdown.** Liveness is a TCP connection; readiness is `valkey-cli -e --user probe PING`, whose `-e` makes an error reply, as of a wrong password or a server still loading its file, exit 1. The server has 60 seconds to finish writing on SIGTERM.

### Users

The default user is off. Each program has a user of its own, with only the commands and keys it needs, on the default key prefix `slm-ocr`: [`users.acl.template`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/users.acl.template). Each password is stored as its SHA-256.

| User | For | May |
|---|---|---|
| `api` | The [API](api.md) | Write and read jobs, add to the job stream, read the dead-letter stream and `INFO` |
| `worker` | The [worker](worker.md) | What its [scripts and loop](job-store.md#what-a-worker-does) call, on every key of the prefix |
| `keda` | [KEDA](#scaling) | `PING` and the job stream's length |
| `probe` | The readiness probe | `PING` |
| `inspect` | Operators and the tests | Read the store, the server's configuration and the commands it refused (`ACL LOG`), and clear that record (`ACL LOG RESET`) |

`CLIENT SETINFO`, which client libraries send when they connect, is allowed to all but `probe`, so that `ACL LOG` holds only real refusals. A deployment with another `API_KEY_PREFIX` and `WORKER_KEY_PREFIX` changes the key patterns with them.

**On kind**, `just kind-secrets` writes a random password for each user into [`overlays/kind/secrets/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/overlays/kind/secrets/), which git ignores, and from them the ACL file and the clients' URLs; running it again keeps the passwords. The overlay's `secretGenerator` reads them.

**In production**, the operator creates these Secrets in the namespace `slm-ocr`; the manifests only name them:

| Secret | Keys |
|---|---|
| `valkey-users` | `users.acl`: the template with each `${user}` replaced by the SHA-256 of that user's password, `printf %s "$password" \| sha256sum`, and its comment lines removed |
| `valkey-probe` | `probe`: the probe user's password, with no newline |
| `valkey-inspect` | `password`: the inspect user's |
| `api-redis` | `url`: `redis://api:<password>@valkey:6379/0` |
| `worker-redis` | `url`: `redis://worker:<password>@valkey:6379/0` |
| `keda-redis` | `username`: `keda`; `password` |

### Sizing

**Memory** follows [the job store's arithmetic](job-store.md#unfinished-jobs-are-limited): the margin the API leaves below `maxmemory` holds a result for every job that can be unfinished at once. A test renders each overlay and fails if its values do not hold it.

| | kind | production |
|---|---|---|
| `API_MAX_UNFINISHED` | 32 | 100 |
| `API_MAX_SUBMISSIONS` | 8 | 16 |
| API replicas | 1 | 2 |
| `WORKER_MAX_RESULT_BYTES` | 2 MiB | 16 MiB |
| The margin needed | 100 MiB | 2,640 MiB |
| `maxmemory` | 512 MiB, a margin of 102.4 MiB | 13 GiB, a margin of 2,662 MiB |
| Container memory limit | 1 GiB | 24 GiB |
| Volume claim | 2 GiB, 4 × `maxmemory` | 104 GiB, 8 × `maxmemory` |

**The container's memory limit** is above `maxmemory` by what a rewrite of the append-only file takes: the server forks, and every page it writes while the fork runs is copied. The largest peak of anonymous memory [measured](#measurements) was 1.53 × `maxmemory`, writing as fast as the server takes it; the production limit, 24 GiB, is 1.85 ×.

**The volume** holds every write since the last rewrite, deleted documents included. Valkey rewrites the file when it has doubled, writing a new base file beside the old base and increments, and what is written while it rewrites goes to a new increment. With *M* the data held, at most `maxmemory`, and *W* the writes during one rewrite, the peak is about 3 × (*M* + *W*): the old base and increments, up to 2 × (*M* + *W*), and the new base and increment. So a claim of 4 × `maxmemory` holds while the writes during a rewrite stay under a third of `maxmemory`, and one of 8 × while they stay under five thirds of it. A rewrite takes as long as the volume takes to write the data, so what rate of writes a claim holds depends on the volume's speed, which on a cloud volume may be lower than on the hosts measured. Every claim is at least 4 × `maxmemory`, which a test checks.

**How fast the store may be written.** Nothing configured bounds the rate at which jobs finish. Calculated, not measured: a document may be 10 MiB, [production allows 20 workers](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-09-kubernetes.md#choices-this-breakdown-assumes), and the shortest job costs about a parse process's start with one layout run, 1.0 s to 2.4 s in [What a parse takes](worker.md#what-a-parse-takes): about **80 to 200 MiB/s of documents alone**, and the API bounds it no lower. On [the measured](#measurements) hosts a claim of 4 × held at up to 50 MiB/s in every run, was passed at 88 MiB/s in one run on CI's runner and held at about that rate in others, and was passed in every run that wrote as fast as the server takes it. So **production claims 8 ×** (104 GiB), which no run passed (at most 7.6 ×). kind claims 4 ×, as its write rates are tiny. Passing a claim also takes a store that holds much data at the time, as a document is deleted when its job finishes.

**A full volume.** With `appendfsync always`, a write to the append-only file that fails stops the server: Valkey cannot take back a reply that may be on its way. Its pod restarts until there is room, and meanwhile the API answers new submissions that the job store is unavailable. Watch the volume's use, and grow the claim, on a storage class that allows it, before it fills.

### Measurements

Taken with `just kind-up`, `just kind-secrets`, `just kind-deploy` and `just kind-measure`, with kind v0.33.0, Kubernetes v1.37.0, containerd 2.3.4, Valkey 9.2.2, `maxmemory` 512 MiB and the volume on kind's local-path provisioner, on two hosts:

- **Mac:** an Apple M6 MacBook with 32 GB (macOS 27.2.1), in Docker Desktop 29.9.3's virtual machine with 12 CPUs and 7.75 GiB (containerd image store).
- **CI:** GitHub's `ubuntu-24.04` runner with 4 CPUs and 16 GB, Docker 28.0.4 (classic image store), [run of pull request #154](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51787632713/job/160101360903).

A cloud block volume fsyncs and rewrites differently, so these are figures for kind, not for a production disk. `just kind-measure` prints the same tables on any host, and CI's `kubernetes-measure` job prints its runner's in its log when it [measures](#in-ci).

**A submission's latency**, as the API's writes: `SET` of the document, then `HSET`, `EXPIRE` and `XADD` in one `MULTI`/`EXEC`, run as the user `api` by `valkey-benchmark` with one client from a pod on the server's node, through the Service. 1,000 submissions for each row, in two rounds: 1,000 `SET`s, or 1,000 transactions, which are 5,000 of `valkey-benchmark`'s requests, and a round fails unless the job stream holds an entry for each. Milliseconds, the mean of the rounds' percentiles (max: the worst).

| `appendfsync` | Document | Round trip | Mac p50 | p99 | max | CI p50 | p99 | max |
|---|---|---|---|---|---|---|---|---|
| `always` | 100 KiB | the document | 0.83 | 4.08 | 10.60 | 0.41 | 0.81 | 1.33 |
| `always` | 100 KiB | the record and entry | 0.32 | 1.50 | 4.56 | 0.23 | 0.52 | 1.23 |
| `always` | 1 MiB | the document | 1.18 | 3.97 | 6.06 | 1.39 | 23.90 | 45.28 |
| `always` | 1 MiB | the record and entry | 0.67 | 1.78 | 2.96 | 0.24 | 0.79 | 2.31 |
| `everysec` | 100 KiB | the document | 0.07 | 0.14 | 0.53 | 0.14 | 0.33 | 0.64 |
| `everysec` | 100 KiB | the record and entry | 0.03 | 0.06 | 0.12 | 0.06 | 0.13 | 0.53 |
| `everysec` | 1 MiB | the document | 0.41 | 1.52 | 8.52 | 0.85 | 2.75 | 7.58 |
| `everysec` | 1 MiB | the record and entry | 0.03 | 0.10 | 0.14 | 0.06 | 0.10 | 0.43 |

At the median `always` adds 0.4 to 1.4 ms to a submission, the sum of its two round trips; a submission also checks its document in a process of its own, which takes about 0.1 s ([C36](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-07-rust-api.md#choices-this-breakdown-assumes)). The tail follows the disk: with 1 MiB documents on CI's runner, `always` reaches 24 ms at the 99th percentile and `everysec` 3 ms in this run, and an [earlier run](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51775465879/job/160062456000) measured 94 ms and 43 ms for the document's round trip. `always` stays.

**Rewrites under writes.** The server is filled with 440 documents of 1,048,500 bytes (0.86 × `maxmemory`), which 8 clients then overwrite at random until 4 rewrites have run; the server's memory and the volume's use are sampled every 0.1 s. Peaks as multiples of `maxmemory`; `memory.peak` is the container's, the page cache of the append-only file too, which the kernel reclaims under pressure:

| Host | Writes, measured | Server's resident peak (VmHWM) | Anonymous memory, the fork's too | `memory.peak` | Volume |
|---|---|---|---|---|---|
| Mac | 24 MiB/s | 0.91 | 0.93 | 1.64 | 2.74 |
| Mac | 48 MiB/s | 0.91 | 0.99 | 1.61 | 3.01 |
| Mac | 90 MiB/s | 0.91 | 1.04 | 1.63 | 3.29 |
| Mac | 454 MiB/s, as fast as they go | 0.94 | 1.41 | 1.91 | **6.22** |
| CI | 24 MiB/s | 0.91 | 0.97 | 2.00 | 2.90 |
| CI | 48 MiB/s | 0.91 | 1.03 | 2.00 | 3.24 |
| CI | 92 MiB/s | 0.92 | 1.16 | 2.00 | 3.90 |
| CI | 296 MiB/s, as fast as they go | 0.93 | 1.47 | 2.01 | **6.64** |

Earlier runs on the Mac, writing as fast as they go, measured 1.42 to 1.53 × of anonymous memory and 6.1 to 7.6 × of volume, and an [earlier CI run](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51775465879/job/160062456000) 4.43 × of volume at 88 MiB/s. `just kind-measure` fails if the volume passes its claim at 25 MiB/s or less.

**Cluster up.** `just kind-up` took 581 s from nothing on the Mac: filling the registry 435 s over its network, creating the cluster 111 s with the node image's pull, and the platform 35 s. With the registry filled and the node image present it took 64 s in an earlier run. On CI's runner it took 130 s: 47 s, 40 s and 43 s.

## The pins under `deploy/`

Dependabot covers none of these: each is raised by hand, in a pull request of its own, when a version moves. The job store's and the simulator's images are the exceptions that move with `compose.yaml`, which Dependabot does update: a test keeps them equal, so a Dependabot pull request fails until the manifests follow.

| What | Where | Taken from | How to check a new one |
|---|---|---|---|
| kind v0.33.0 | [`pins.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/slm_kube/pins.py) | The release's `.sha256sum` files | Download them from the release |
| kubectl v1.37.0 | `pins.py` | `https://dl.k8s.io/release/<version>/bin/<os>/<arch>/kubectl.sha256` | The same |
| KEDA 2.21.2 manifest | `pins.py` | `keda-2.21.2.yaml` of the release | `shasum -a 256` of the file |
| Prometheus Operator v0.96.0 bundle | `pins.py` | `bundle.yaml` of the release | `shasum -a 256` of the file |
| Envoy Gateway v1.10.1 manifest | `pins.py` | `install.yaml` of the release | `shasum -a 256` of the file |
| kind node image, Kubernetes v1.37.0 | [`cluster.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kind/cluster.yaml) | The digest in kind v0.33.0's release notes | The new release's notes |
| Registry, `registry:3` | `pins.py` | `docker buildx imagetools inspect registry:3` | The same |
| KEDA's three images | [`platform/kind/keda/`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/platform/kind/keda/kustomization.yaml) | `imagetools inspect` of each tag | The same |
| Operator, reloader, Prometheus | [`platform/kind/monitoring/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/platform/kind/monitoring/) | `imagetools inspect` of each tag | The same; the reloader is patched into the operator's arguments, and a patch `test` fails on a new tag |
| Grafana 13.4.1, distroless | [`platform/kind/monitoring/grafana.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/platform/kind/monitoring/grafana.yaml) | `imagetools inspect` of the tag | The same; keep a variant with the bundled plugins, not `-slim`, and read [`NOTICE`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/NOTICE) against its contents |
| Envoy Gateway's image | [`platform/kind/envoy-gateway/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/deploy/kubernetes/platform/kind/envoy-gateway/) | `imagetools inspect` of the tag | The same; the configuration's references are patched, and a patch `test` fails on a changed configuration |
| Envoy v1.40.2, distroless | [`base/gateway/envoyproxy.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/gateway/envoyproxy.yaml) | Envoy Gateway's own default (`DefaultEnvoyProxyImage`) | Raise it with Envoy Gateway |
| Valkey 9.2.2 | [`base/valkey.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/valkey.yaml) and `compose.yaml` | `imagetools inspect` of the tag | Dependabot, with `compose.yaml` |
| Simulator v1.1.0 | [`base/engine.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/deploy/kubernetes/base/engine.yaml) and `compose.yaml` | `imagetools inspect` of the tag | Dependabot, with `compose.yaml` |

Every digest is that of the multi-platform index, so it names the same image on `linux/amd64` and `linux/arm64`. A new image goes into [`NOTICE`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/NOTICE) with its notable contents, and an image not named in [ADR 0005](adr/0005-licence-and-terms-constraints.md)'s amendments of 2026-12-25 needs a further one.

## In CI

The `kubernetes` and `kubernetes-gateway` jobs of [`ci.yml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/.github/workflows/ci.yml), which `ci-ok` requires, put the stack on clusters of their own: `kubernetes-gateway` runs [the gateway](#the-gateway)'s tests, and `kubernetes` the rest. The `kubernetes` job runs `just kind-up`, builds the two images from the Actions cache, then runs `just kind-secrets`, `just kind-deploy` and `just kind-test` on GitHub's runner, and prints every pod's state and logs when one fails. It runs as two shards side by side, each on a cluster of its own: `scaling` runs the tests of [scaling](#scaling) and of [scraping and the dashboards](#scraping), and `workloads` all the others but the gateway's, among them any new module's. The tests of the rendered manifests, the dashboards' structure among them, run in the Python job. On GitHub's runner the `workloads` shard took 15 min 52 s and `scaling` 15 min 3 s, side by side, and `kubernetes-measure`, when it measured, 8 min 42 s ([run of pull request #201](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51891611080)). `kubernetes-gateway` took 6 min 8 s ([run of pull request #205](https://github.com/daharalabs/slm-ocr-pipeline/actions/runs/51905084293/job/160477368466)).

Most tests on kind run with [KEDA paused](#scaling), one API, one worker and one engine unless a test scales them:

- [the contract suite](contract.md) runs against the API in the cluster, through `kubectl port-forward`, expecting `succeeded`, and leaves nothing in the job stream;
- the engine is placed on the GPU node with one GPU, and a third engine stays pending for want of one; the rest run on the CPU node;
- every container runs as its UID with no service account token, the namespace refuses a pod that runs as root, and the production overlay passes a server dry run with `--warnings-as-errors` (in a namespace of its own, since a StatefulSet's volume claim cannot change) that a copy with a container running as root fails;
- a deleted worker pod hands back a job longer than `WORKER_SHUTDOWN_TIMEOUT`, which another finishes with no attempt counted, and finishes a shorter one itself; a deleted API pod finishes a submission in flight;
- a worker is unready while its engine has no replica, and the API while the job store is down;
- a worker pod and an API pod patched to less memory than a parse or a check takes lose the parse process or the checker alone, not their own process;
- applying the overlay again leaves the replicas scaled by hand;
- [the network policies](#network-policies): from the API, the worker, the job store, Prometheus and fresh pods in the stack's, another, `monitoring` and `keda` namespaces, each connection to the stack's ports and to a server outside it is open or dropped as the table says, the DNS answers, and the policies were made before any workload;
- [the job store's own checks](#the-job-store), for which the workers are stopped;
- [the gateway](#the-gateway): it is programmed and its proxy runs as above on the CPU node; the contract suite passes through it over TLS; what is outside `/v1/jobs` is 404 from it and a plain-HTTP request gets no answer; an answer 20 s after its request passes, with the network policies and without them.

The [scaling](#scaling) tests run with KEDA scaling:

- a job submitted to an idle cluster starts a worker and an engine and ends `succeeded`, and both go back to none within the cool-down and two polling intervals;
- four jobs at once take the workers to their maximum of 2, with at least one engine and at most 2, and every job ends `succeeded`, is finished by one worker only and leaves nothing in the stream or the dead-letter stream;
- a worker killed with SIGKILL while it holds the only job leaves a worker that takes the job back after `WORKER_CLAIM_IDLE`, longer than the cool-down, and finishes it;
- with the job store stopped for longer than the cool-down, the workers and the engine keep their replicas, and scaling goes on once it is back;
- with no engine the `queue` trigger reads 0 and the `ScaledObject` reports no error;
- requests waiting at the engine take the engines from 1 to 2, and back to 1 once nothing waits, with the jobs still unfinished (the workers paused at none, so that they hand their jobs back);
- with the trigger pointed at a Service with no endpoints, a job still starts one engine and no more, and the engine goes back to none within the cool-down and 5 polling intervals of the job's end.

Each ends by checking that the job store refused no program's user (`ACL LOG`), `keda` among them in the scaling tests, and that no container in the namespace has restarted, but for the worker that a test kills; the job's log shows each test's restart counts.

With KEDA paused again, an engine removed while both engines have requests waiting is drained and stops within its 30 s, and every job ends `succeeded` ([the drain](#scaling-on-the-engines-queue)).

[Scraping and the dashboards](#scraping) are tested on kind too:

- Prometheus reports every API, worker and engine pod as a target that is up, with `namespace="slm-ocr"`, and KEDA's operator;
- over a load of four jobs, scaled by KEDA, every query of every dashboard returns series with values (asked without its `or vector(0)`, so that a missing series cannot pass);
- Grafana loads each dashboard, answers every panel's queries through its data source and logs no provisioning error.

The measurements take minutes and their figures are [recorded here](#measurements), so they are a job of their own, `kubernetes-measure`, on a cluster of its own, which `ci-ok` requires too. It runs `just kind-measure`, which pauses the scaling and stops the workers while it measures, only when the job store's configuration or the code that measures it changes against the base (the files listed in the workflow's `MEASURED`), or when the workflow is started by hand (`workflow_dispatch`); otherwise it ends once it has decided.
