# Running on Modal

Real GPUs are only on [Modal](https://modal.com), which bills by the second. What runs on or talks to Modal is in [`targets/modal/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/targets/modal/) (`slm_ocr_modal`), a package of its own with the only dependency on the `modal` client ([milestone 4 breakdown](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-04-inference-on-modal.md), C51).

So far it holds the **budget guard**, the **launcher** that every spending command goes through, [the engines' definitions](#the-engines) and [the Modal target's app](#the-modal-target). No command spends anything yet: the recipes that run an engine or the target come with later tasks of milestones 4 and 6.

A **session** on this page is one run of an app by the launcher, and its **ceiling** the most that run can be billed for.

## Settings only the workspace's owner can change

Set these on Modal before the first command that spends:

1. The workspace budget (Modal's usage limit, which counts cost before credits): **$50**. It is the hard stop behind the guard, and the only one that also covers what the guard does not.
2. A spend limit, as the owner prefers.
3. A payment method on file, which Modal requires for GPUs.
4. Before an engine is served: a proxy token (the dashboard's `/settings/proxy-auth-tokens`, or `uv run modal workspace proxy-tokens create`), named for this project, with its secret kept outside the repository.

## Setting up

`uv sync` installs the package and the `modal` client it pins. Run Modal's command line as `uv run modal`, so that the pinned version is used; it reads the profile in `~/.modal.toml`.

The guard needs a ledger, which only this command creates:

```sh
just modal-spend --create-ledger
```

## The budget guard

Before an app starts, the guard adds the session's ceiling to what the month has cost, and refuses the session if the sum passes the budget less a reserve. By default the budget is $50 and the reserve $5, so $45 can be spent. It **fails closed**: a ledger that is missing or cannot be read, a billing read that fails, a clock that is behind the ledger, or a function whose cost has no bound, refuses. [ADR 0009](adr/0009-budget-guard-fails-closed.md) records why it is made this way.

### The ceiling of a session

For each function of the app, the price a second of its GPU, its CPU **limit** and its memory **limit**, times its `max_containers`, times the session limit. A function that sets no CPU limit, no memory limit or no `max_containers` is refused, as is a GPU with no price in the table.

| Resource | Dollars a second |
| --- | --- |
| GPU `L4` | 0.000206 |
| One physical CPU core | 0.0000131 |
| One GiB of memory | 0.00000222 |

These are the prices on <https://modal.com/pricing> as of 2026-12-23, for preemptible functions with no region pinned. The table the guard uses is in [`budget.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/budget.py). `just modal-spend` prints it beside the rates Modal returns, where the plan offers them. They are compared by eye for now; before the first GPU spend (task 4.5) the guard is to refuse a rate above the table's.

For example, one L4 container limited to 4 cores and 24 GiB costs at most $1.13 in an hour ($1.122048, rounded up to the cent as the guard rounds).

### The session

The launcher runs an app as an ephemeral app, never a deployed one (C52). It:

1. refuses a session limit above 90 minutes (30 is the default), or a function with a `scaledown_window` above 300 s;
2. computes the ceiling, and asks the guard, which writes the session to the ledger;
3. starts the app and prints its URLs;
4. stops it when the limit has passed, on Ctrl-C, or when it is asked to end by SIGTERM (`kill`, a supervisor or a command's timeout) or SIGHUP (a closed terminal), and records the end.

The limit runs from when the start is asked for, so a slow start shortens the time the app serves. It is kept on the wall clock, which counts time the machine slept, and on a monotonic clock, which cannot be set back; whichever reaches it first stops the app. A start that hangs is not interrupted by the limit; stop it with Ctrl-C.

SIGTERM and SIGHUP take the same path as Ctrl-C. A second of them is dropped, so that it does not cut short the stop the first began, and one that is ignored, as under `nohup`, stays ignored. Windows has no SIGHUP, and ending a process from outside it there runs none of this.

A launcher that is killed (SIGKILL), or whose machine stops, leaves its session open in the ledger. Its app is ephemeral, which Modal ties to the launching client, so Modal should stop it; this has not been observed on Modal yet, so check with `uv run modal app list`.

### The ledger

The ledger is `~/.config/slm-ocr/modal-ledger.json`, outside the repository, so every clone and worktree of one machine reads the same one. A session is written to it **before** its app starts, under a lock that every launcher takes: a killed launcher still counts, and two started side by side cannot both take the last of the budget. A month is a calendar month in UTC.

The guard refuses a clock more than five minutes behind the latest time in the ledger, as it could read an earlier month, whose spend says nothing of this one. A clock that was once ahead while a session was recorded is refused the same way until the real time passes that session's, unless its times in the ledger are corrected by hand.

### Where the month's cost comes from

One **reader** gives it, chosen by `SLM_OCR_MODAL_SPEND_READER`. The guard never turns to the other one when the chosen one fails.

| Reader | The month's cost | Refuses when |
| --- | --- | --- |
| `billing` (default) | Modal's metered cost of the month, before credits, plus the ceilings of the ledger's sessions that are open or ended less than 24 hours ago, which the billing data may not hold yet. | the billing summary cannot be read |
| `ledger` | The ceilings of all the month's sessions, plus the owner's figure for the month's spend outside them. | that figure has not been recorded for the month, even if it is 0 |

`billing` is the default because the workspace's plan allows the read: `uv run modal billing summary --json`, run once with client 1.7.1 on 2026-12-23, returned the month's `metered_cost`, `billed_cost`, `adjustments` and `metered_cost_breakdown`. `ledger` is for a plan that refuses it.

### Settings

An empty variable counts as not set.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SLM_OCR_MODAL_SPEND_READER` | `billing` | `billing` or `ledger` |
| `SLM_OCR_MODAL_BUDGET` | `50` | the month's budget, in dollars |
| `SLM_OCR_MODAL_RESERVE` | `5` | kept back from the budget, in dollars |

### What the guard does not cover

- **A `modal` command run directly** (`modal run`, `serve`, `deploy` or `shell`) does not go through it. Modal's workspace budget still stops it.
- **Sessions of another machine.** Each machine has its own ledger. With the `billing` reader they show once Modal's figure holds them; with the `ledger` reader only through the outside-spend figure.
- **Costs outside the functions' containers**, such as building an image, storing a Volume or sending data out, are not in a ceiling. The `billing` reader counts them once Modal has metered them.
- **Dearer placements.** Pinning a region, or asking not to be preempted, costs more than the table says, and the guard cannot see either.
- **What an app is really built with.** The launcher checks that the resources it is given name exactly the app's functions; their values must come from the same place the app is built from. For an engine's app, `engine_resources` in [`budget.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/budget.py) takes them from its specification.
- **Billing later than 24 hours.** A session that Modal's figure does not hold a day after it ended is counted by neither.
- **The ceiling of a task.** The guard holds the month only. How many sessions a task may run is what the owner approves.

## The engines

Three **engines** are defined, each in an app of its own, `slm-ocr-<engine>`. None has run on Modal yet. The values are in [`engines.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/engines.py), and [`apps/engine.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/apps/engine.py) builds the apps from them.

| Engine | Software | **Recogniser** | Context length, tokens |
| --- | --- | --- | --- |
| `vllm-glm-ocr` | vLLM 0.36.0 | `zai-org/GLM-OCR` | 16,384 |
| `vllm-qwen3.5-4b` | vLLM 0.36.0 | `Qwen/Qwen3.5-4B` | 20,480 |
| `sglang-glm-ocr` | SGLang 1.0.1 | `zai-org/GLM-OCR` | 16,384 |

Each context length holds the largest image a page can become at the 3,500 px cap, 256 tokens of prompt and the profile's `max_tokens`, which a test recomputes from the shipped recogniser profiles. A request takes one image and no video. Prefix caching and the engine's caches of processed images are off, as every crop is different, and there is no speculative decoding or multi-token prediction. vLLM takes 0.90 of the GPU's memory; batching stays at each engine's defaults. The engine is given the weights as a local path under the repository's name, and Qwen's thinking is off in the engine too.

### The container

Each engine has one function on one `L4`, requesting 4 cores and 16 GiB and limited to 4 cores and 24 GiB, behind Modal's proxy authentication. No container is kept warm: `min_containers` is never set, there are no buffer containers, at most one container runs, and it scales down 60 s after its last request. A container takes 64 requests at once, a request may take an hour, and the engine's port is waited for up to 20 minutes. The weights Volume, `slm-ocr-weights`, is mounted read-only at `/weights`, and `slm-ocr-engine-cache` at `/cache`, where each engine keeps what it compiles in a directory of its own.

### The image

Each image is the publisher's, pinned by its index digest ([`NOTICE`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/NOTICE) has the digests and what each carries). On top of it go the environment's variables, an empty entrypoint and, for vLLM, a `python` link to the image's `python3`, which Modal needs. No package is installed or changed. That holds with Modal's image builder of 2025.06 and later only, as older builders install the client's packages into an image, so building an engine's app sets `MODAL_IMAGE_BUILDER_VERSION` to `2026.10`. It stays set for the whole process, as Modal reads it when it builds an image, so any other image that process builds gets that builder too.

### Inside the container

A wrapper, [`timeline.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/timeline.py), starts the engine as a child process and passes its output through. It refuses to start one unless the weights' marker names the manifest in [`weights.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/weights.py), records when the container started, when the engine's process started, when its log says the weights are loaded and when `/health` first answers 200 (`container_started`, `engine_process_started`, `weights_loaded` and `engine_ready`, the points of C60), writes those times to the `modal.Dict` `slm-ocr-cold-start` under the engine's name, and ends the container with the engine's exit status. It runs on the image's own Python, so it uses the standard library and `modal` only. The download that writes the weights and their marker comes with task 4.2; until it has run, no engine starts.

## The Modal target

The Modal **target** serves the [contract](contract.md) with one Modal app, `slm-ocr-target`, built by [`apps/target.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/apps/target.py) ([milestone 6 breakdown](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-06-modal-target.md), C172). It has not run on Modal yet, and no command runs it there: the launcher's sessions for it are task 6.5. It [runs locally](contract.md#the-modal-targets-application-locally) without Modal.

| Function | What it does | Endpoint | CPU cores, memory | Containers | Dollars a second |
| --- | --- | --- | --- | --- | --- |
| `api` | Serves the contract, up to 32 requests at once, and checks each document in a process of its own, at most 2 at once | Web, proxy authentication | 1 to 2, 2 to 4 GiB | 1 | 0.00003508 |
| `parse` | Parses one **job** to its ending, in the worker's [parse process](worker.md), with a `timeout` of 7,200 s and no retries | None | 4, 8 GiB | 2 | 0.00014032 |
| `serve`, the engine | [`vllm-glm-ocr`](#the-engines), as milestone 4 builds it | Web, proxy authentication | 4, 16 to 24 GiB, one `L4` | 1 | 0.00031168 |
| `serve`, the simulator | The [simulator](simulator.md), in the engine's place, for runs that need no recognition | Web, proxy authentication | 1, 1 GiB | 1 | 0.00001532 |
| `sweep` | Every hour while deployed, deletes expired jobs; past the session's deadline, stops the app | None | 0.25, 256 to 512 MiB | 1 | 0.000004385 |

Dollars a second are at the function's limits, over all the containers it may have, at [the guard's prices](#the-ceiling-of-a-session). The app costs at most **$0.000491465 a second** with the real engine and **$0.000195105** with the simulator; the guard takes its figures from what the app is built from ([`target_resources`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/budget.py)). `max_containers` is set on every function, none is kept warm, and each scales down 60 s after its last input.

`api` also sweeps expired jobs when a container starts. `parse` reaches the engine at its web URL, through Modal's proxy. It sends the proxy token's headers from the Modal Secret `slm-ocr-engine-proxy`, which holds `SLM_OCR_ENGINE_HEADERS`; no other function is given it.

### What a session fixes

The app is built for one **session**, from these, which each function gets as variables:

| Variable | Given to | Meaning |
| --- | --- | --- |
| `SLM_OCR_TARGET_ENGINE` | every function | `vllm-glm-ocr` or `simulator` |
| `SLM_OCR_TARGET_JOBS_DICT` | every function | The session's `modal.Dict`, which holds its jobs ([ADR 0011](adr/0011-the-modal-target-keeps-jobs-in-a-modal-dict.md)) and which must exist before the app runs |
| `SLM_OCR_TARGET_STOP_AT` | every function | The session's deadline: from then on `api` takes no document, `parse` ends its job and `sweep` stops the app |
| `SLM_OCR_TARGET_EXTRA_ENGINE_HEADERS` | `parse` | Test-only headers for the engine; refused unless the engine is the simulator |
| `SLM_OCR_MAX_TOKENS` | `parse` | The most a response may have, for the suite's `partial` outcome; refused unless the engine is the simulator |

In a container, Modal imports the app's module, which builds the same functions again from these variables.

### The images

Two images, the project's own, built by Modal and published nowhere, both on the worker's base, `python:3.12-slim-trixie`, with the variables that turn telemetry off ([`target/images.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/src/slm_ocr_modal/target/images.py); [`NOTICE`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/NOTICE) has what each carries):

- **The target's**, for `api`, `parse` and `sweep`: the third-party packages of [`targets/modal/requirements.txt`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/targets/modal/requirements.txt), an export of `uv.lock` installed with `--require-hashes`; the layout model's weights, added from the checked local copy and checked again; and wheels of `slm-ocr`, `slm-ocr-worker` and `slm-ocr-modal`, built from the checkout and installed with `--no-deps`. Modal mounts its own client into the container.
- **The simulator's**: the simulator's program, copied out of its pinned image, which is distroless and so cannot run as a Modal function, and [`simulator/config.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/simulator/config.yaml).

After `uv.lock` changes, `just modal-target-requirements` writes the export again; `just check` fails until it matches.

### How it is tested

Without Modal, and with nothing that contacts it:

- The app is built for both engines with the client pointed at a closed port, and a test reads each function's settings and the guard's ceiling; every step of both images is generated.
- The delivery over Modal's function calls, the backstop, the sweep and the bodies of the functions run against stand-ins for the Dict, `spawn` and `FunctionCall` that behave as the pinned client does.
- `just modal-images` builds both images with Docker from the steps Modal would be given, and `just test-modal-images` runs the checker, the parse process's check and the simulator in them. CI's `modal-images` job runs both.

What only Modal can show is left to tasks 6.7 and 6.8: its image builder, proxy authentication, the Dict's limits, `get_current_stats()`, an input run again after a preemption, the schedule, and whether `sweep` may stop its own app.

## Commands

`just modal-spend` prints the month's metered and billed cost, the sessions the guard adds to it, and the largest ceiling it would allow. It spends nothing, and unless asked to, writes nothing. It exits with 1 if the guard would allow no session: it would refuse every one, or less than a cent of the budget is left.

| Command | What it also does |
| --- | --- |
| `just modal-spend --create-ledger` | Creates an empty ledger. An existing one is left as it is. |
| `just modal-spend --outside-spend 1.50` | Records what this month has cost outside the ledger's sessions, for the `ledger` reader. |
| `just modal-spend --end-session <id>` | Records that an open session has ended, at its limit if that has passed. Use it for a session whose launcher was killed, once `uv run modal app list` shows its app stopped. |

An open session is counted, with the `billing` reader in every month, until it is ended.

A ledger that is lost takes its sessions with it: after creating a new one, the `billing` reader lacks those Modal has not metered yet, and the `ledger` reader all of them until they are recorded as outside spend.

## Recording a cold start

`just modal-target-cold-start <base-url>` records one **cold start** of the Modal target, end to end: from submitting a document while nothing runs to receiving its result ([milestone 6 breakdown](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-06-modal-target.md), C182). It is to be run against a deployed session, which spends ([what a session costs](#the-budget-guard)).

It first counts the containers of every function of the app, and refuses to start if one runs, or if they cannot be counted. It then submits [`two-page-text.pdf`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contracts/examples/documents/two-page-text.pdf), reads the job every 0.5 s until it has succeeded, reads the result, and writes a [cold-start file](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/results/README.md#cold-start-files) of kind `end-to-end` under `results/cold-start/`. One command records one run: for another, wait until every container has stopped.

```console
$ just modal-target-cold-start <base-url> --engine vllm-glm-ocr --engine-version <version> \
    --image engine=sha256:<digest> --image base=sha256:<digest> --image uv=sha256:<digest> \
    "--gpu 'NVIDIA L4'" --compile-cache filled --timeline-dict slm-ocr-cold-start
```

| Option | What it gives |
| --- | --- |
| `--engine`, `--engine-version` | The engine the app was built with, and its version |
| `--image NAME=sha256:…` | The digest of each image, all three required: `engine`, and `base` and `uv` of the project's own images |
| `--gpu` | The GPU as Modal reports it |
| `--compile-cache {empty,filled}` | The state of the engine's compile cache as the engine started |
| `--timeline-dict NAME` | The Modal Dict that the wrapper in the engine's container writes its [points](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/results/README.md#cold-start-files) to, `slm-ocr-cold-start`; the entry of `--engine` is read. Without it, the file has none of them |
| `--app NAME` | The app, `slm-ocr-target` if not given |
| `--poll-timeout SECONDS` | How long the job may take, 1,200 if not given |

The headers that Modal's proxy asks for are read from [`SLM_OCR_CONTRACT_HEADERS`](contract.md#headers). Before anything is sent, the command refuses a checkout with uncommitted changes, other than new files under `results/`, and a fact that a file cannot hold. It prints no URL and no header, and takes headers from the variable only. It also refuses an entry of the Dict that is not laid out as [the format says](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/results/README.md#cold-start-files). A run that ends in a result but whose file would be refused, as with points out of order, prints its points, so that a paid run is not lost with its file.
