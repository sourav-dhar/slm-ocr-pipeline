# Contributing

This page describes how a change reaches `main`. The same path applies to every change, whoever writes it. Decisions D25–D29 in [`plans/01-decisions.md`](plans/01-decisions.md) are the settled core of this workflow, and that file wins wherever this page disagrees with it. The step-level detail (branch names, what a description holds, how a review is answered) mirrors [`CLAUDE.md`](CLAUDE.md). A change to the workflow updates both files in the same pull request.

A ruleset on `main` enforces the path: a pull request is required, the checks `ci-ok` and `pr-title` must pass on a branch that is up to date with `main` (`gh pr update-branch` brings a branch that has fallen behind up to date), every review conversation must be resolved, history stays linear, and force pushes and deletion are refused. Squash is the only merge method; the commit title and body are taken from the pull request's title and description, and the branch is deleted on merge.

## The path of a change

| Step | Who | Finished when |
| --- | --- | --- |
| [1. Start from an issue](#1-start-from-an-issue) | the author | you can restate its acceptance criteria |
| [2. Branch](#2-branch) | the author | a branch `<type>/<issue>-<slug>` from an up-to-date `main` |
| [3. Make the change](#3-make-the-change) | the author | every criterion is backed by a test or evidence, and `just check` and `just hooks` pass |
| [4. Open a pull request](#4-open-a-pull-request) | the author | `ci-ok` and `pr-title` are green |
| [5. Review](#5-review) | a different session | every changed file is read; findings are inline comments, with one summary |
| [6. Answer the review](#6-answer-the-review) | the author | every comment has an answer and CI is green |
| [7. Merge](#7-merge) | the owner | squash-merged, with every conversation resolved |

### 1. Start from an issue

Work is tracked as GitHub issues grouped into milestones. One issue is one task: a single pull request, sized for one working session, with its acceptance criteria listed under "Accept when". New issues start from one of three forms: a task, a bug, or an experiment, which records its question, method and expected GPU cost before it runs. Labels give each issue a type (`type: feat`, `type: docs`, …) and, where one fits, an area (`area: pipeline`, `area: rust`, …).

The [milestone plan](plans/02-milestones.md) gives the order of the milestones, which run as two tracks after milestone 3, so more than one milestone can be current at once. Each current milestone's tasks are in its breakdown in [`plans/`](plans/). You are ready to start a task when you can restate its acceptance criteria.

### 2. Branch

`main` is protected, so nothing is pushed to it directly. Branch from an up-to-date `main` and name the branch `<type>/<issue>-<slug>`, for example `feat/3-rust-workspace`. A branch lives for one task.

### 3. Make the change

Write the test first wherever the change can be tested. The change is ready for a pull request when:

- every acceptance criterion is backed by a test or by evidence you captured, such as command output or a link to a CI run; and
- `just check` and `just hooks` pass locally.

### 4. Open a pull request

The title is a [Conventional Commit](https://www.conventionalcommits.org/en/v1.0.0/): `<type>(<optional scope>): <summary>`, for example `feat(api): serve GET /healthz`. The accepted types are `build`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style` and `test`; a scope, if present, is lowercase letters, digits and hyphens. The `PR title` check rejects any other title when the pull request is opened or its title edited, including GitHub's default `Revert "…"`, which needs rewriting as `revert: …`. Pull requests are squash-merged, so the title becomes the one commit that lands on `main`. Commit messages on the branch are read only by the reviewer.

The description, laid out by the pull-request template, says:

- what changed;
- why;
- how each acceptance criterion was verified; and
- which issue it closes, as `Closes #N`.

Commit messages and pull-request descriptions carry only engineering content. Leave out lines that credit a tool, such as `Co-Authored-By` trailers for an assistant or "Generated with" footers.

CI (`ci-ok`) and the title check (`pr-title`) are required: the pull request cannot merge until both pass.

### 5. Review

Review happens in a different working session from the one that wrote the change. A working session is one sitting at the code, by a person or by an AI coding agent. The session that wrote a change does not review it.

The reviewer reads the diff cold, against the task's acceptance criteria and the [settled decisions](plans/01-decisions.md). Each finding is posted as an inline comment on the pull request, followed by one summary comment with a verdict. The reviewer does not change the code.

### 6. Answer the review

The session that wrote the change may answer the review, or a new one may; the reviewer never does. Every review comment gets an answer. Either change the code and reply with what changed, or reply with why not. This step is finished when every comment has an answer and CI is green. The owner resolves each conversation once its answer is accepted, before merging; `main` refuses a merge while any is open.

### 7. Merge

The owner merges, by squash, once the checks pass and every conversation is resolved.

## Running the checks locally

Install three tools: [uv](https://docs.astral.sh/uv/), which manages Python, the virtual environment and the dependencies; [rustup](https://rustup.rs/), which manages the Rust toolchain; and [just](https://just.systems/), which runs the project's commands. uv fetches Python 3.12 itself if it is missing, and the type checker brings its own Node.js. Run `rustup install` once from the repository root: it reads `rust-toolchain.toml` and installs the pinned Rust version with `rustfmt` and `clippy`. On Windows, Rust also needs the Visual Studio C++ build tools, which the rustup installer offers to add.

[Docker](https://docs.docker.com/get-started/get-docker/) with Compose is optional. The tests that need the [engine simulator](docs/simulator.md) start it in Docker, and are skipped, with the reason, when Docker is not available. The tests that load the layout model need its weights, about 130 MB, which `just fetch-models` downloads once into `~/.cache/slm-ocr/models` (or `SLM_OCR_MODELS_DIR`); without them they are skipped, with the reason. The API's tests of the [job store](docs/job-store.md) start Valkey in Docker, and return early, with the reason, when Docker is not available. The tests of the [stand-in worker](docs/contract.md#the-api-and-the-stand-in-worker) and of the [worker](docs/worker.md) start Valkey in Docker too, and are skipped, with the reason, without it. The API's tests of the [document check](docs/api.md#document-checks) run the Python checker, which `just test-rust` puts on `PATH`; a bare `cargo test` returns early from them.

`uv run slm-ocr parse <file>` runs the **pipeline** on a document and writes its result. Its two-stage shape needs the layout model's weights, so run `just fetch-models` first; [the pipeline](docs/pipeline.md) describes its options and exit codes, and how to run it against the simulator.

From the repository root, `uv sync` creates `.venv` with the `core/` package (`slm_ocr`), the `contract-suite/` package (`slm_ocr_contract`), the [worker](docs/worker.md)'s `services/worker/` package (`slm_ocr_worker`), the `targets/modal/` package (`slm_ocr_modal`), the [MCP tool](docs/mcp.md)'s `clients/mcp/` package (`slm_ocr_mcp`) and the `benchmarks/` package (`slm_ocr_bench`), the evaluation harness that writes [result files](results/README.md), all installed editable, and the development tools pinned in `uv.lock`. Cargo fetches the Rust dependencies pinned in `Cargo.lock` on first use and builds into `target/`. `just check` and `just hooks` are then the local gate: they are what step 3 asks for. `just check` changes no tracked files (gitignored caches such as `.venv/`, `target/`, `.coverage` and the tool caches may appear); `just hooks` can rewrite them, because some hooks fix what they find. The recipes work the same from a POSIX shell and from PowerShell.

Before a command of your own that imports ONNX Runtime, set `ORT_DISABLE_TELEMETRY=1`: its official builds otherwise send telemetry and keep a device identifier in your home directory ([why](docs/pipeline.md#onnx-runtimes-telemetry)). The tests and the command set it themselves.

The development tools include [pre-commit](https://pre-commit.com/). Run `uv run pre-commit install` once to run its hooks on every `git commit`: they fix whitespace and line endings, check JSON, YAML and TOML, lint workflows with actionlint, run ruff and `cargo fmt`, check that the README's figures match their sources and its links resolve, and scan the staged changes for secrets with gitleaks. Hooks that need Go fetch it themselves on first use.

actionlint also checks the shell in workflow `run:` steps with shellcheck, but only when `shellcheck` is on `PATH`, and skips those checks silently otherwise. The development tools include shellcheck (the `shellcheck-py` package), so `just hooks`, which runs through `uv run`, finds it. The git hook that `pre-commit install` writes does not run through `uv run`: on `git commit`, the shell checks happen only if `.venv` is activated or `shellcheck` is installed on the system.

| Recipe | What it does |
| --- | --- |
| `just fmt` | Sorts imports and formats Python with ruff, and formats Rust with `cargo fmt`. Besides it, `hooks`, `readme-figures`, `readme-gifs` and `readme-assets` rewrite files in the repository. |
| `just lint` | Runs the ruff linter and checks formatting in both languages, then runs clippy with every warning treated as an error. Fixes nothing. |
| `just typecheck` | Runs pyright in strict mode over `benchmarks/`, `core/`, `contract-suite/`, `services/worker/`, `scripts/`, `targets/modal/`, `clients/mcp/` and `docs/assets/`. Rust is type-checked as part of `lint` and `test`. |
| `just test` | Runs pytest with a coverage report of the lines and branches not covered, then `cargo test`, through `uv run` so that the API's tests find the checker. |
| `just test-worker` | Runs the [worker's](docs/worker.md) tests alone, which `test` runs too. Needs Docker; those that run its parse process need the layout model's weights as well. |
| `just test-mcp` | Runs the [MCP tool's](docs/mcp.md) tests alone, which `test` runs too, and fails unless they cover every line and branch of its package (but for the other system's way of opening a file). |
| `just check` | Runs every check, Python first (`check-python`: lint, type-check, tests), then Rust (`check-rust`: format check, clippy, tests), stopping at the first failure. Does not run the pre-commit hooks. |
| `just hooks` | Runs every pre-commit hook on every file, then scans the history of the checked-out commit for secrets. Like `fmt`, it can rewrite files: a hook that fixes a file changes it and fails the recipe. |
| `just fetch-models` | Downloads the layout model's weights and checks their SHA-256. Does nothing if they are already there and right. |
| `just bench-fetch <benchmark>` | Downloads the dataset of `omnidocbench` (about 1.6 GB) or `olmocrbench` (about 357 MB) at its [pinned revision](docs/benchmarks.md#the-datasets) into `~/.cache/slm-ocr/benchmarks/` and checks every file's size and SHA-256. Keeps the files that are already there and right. `glmocr-layout` instead downloads the layout model of the [SDK baseline](docs/benchmarks.md#the-glm-ocr-sdk-baseline) (about 130 MB) into `~/.cache/slm-ocr/models/`. |
| `just bench-run <benchmark> <system> …` | Runs a system on a benchmark and writes its [result file](results/README.md): for now [`omnidocbench slm-ocr`](docs/benchmarks.md#running-omnidocbench), against the engine `--engine` describes. |
| `just bench-envs` | Installs the benchmarks' official scorers and the GLM-OCR SDK baseline in their own locked environments under `benchmarks/envs/`, outside the workspace (over 1 GB). |
| `just test-scorers` | Runs the harness's fixtures through the official scorers and the SDK baseline, as CI's `benchmarks` job does. Needs `bench-envs` first, and Docker and both layout models' weights (`just fetch-models` and `just bench-fetch glmocr-layout`) for the runs against the simulator; two tests also need the browser of olmOCR-bench's math tests (`just bench-chromium`); `just test` skips these tests until the environments are installed. |
| `just mac-engine <profile>` | Runs a pinned local [engine](docs/pipeline.md#try-it-on-a-mac) for `glm-ocr` or `qwen3.5-4b` in the foreground, on `127.0.0.1:18080`, on an Apple-silicon Mac only. Its first run downloads several GB. A smoke test, not a benchmark. |
| `just images` | Builds the [images](docs/kubernetes.md#the-images) of the API and the worker for this machine, tagged with the commit (`-dirty` for a tree with changes). Pushes nothing. Needs Docker with Buildx. |
| `just test-images` | Checks the images that `just images` built: the user, a read-only root file system, what they hold, that the API serves and the worker passes its check at startup. Not part of `check`, which skips these tests. |
| `just image-sizes` | Prints each image's size. |
| `just image-check-cost` | Times one check of a document in the API's image, with and without compiled bytecode. |
| `just sim` | Runs the [engine simulator](docs/simulator.md) in the foreground, on `127.0.0.1:18000`, with a second, strict one on `127.0.0.1:18001`. Needs Docker. |
| `just valkey` | Runs the job store's server, Valkey, in the foreground, on `127.0.0.1:16379`, for the [API](docs/api.md). Needs Docker. |
| `just kind-up`, `just kind-secrets`, `just kind-deploy` | Create the [kind cluster](docs/kubernetes.md) with its local registry and platform, write the job store's ignored Secret files, and build the images, load them into the cluster and apply the kind overlay. Need Docker; `kind` and `kubectl` are downloaded, pinned, once. |
| `just kind-test`, `just kind-measure` | Run the tests on the kind cluster, and measure its job store. Both change it; the measurement stops the workers while it runs. |
| `just dashboards` | Write the Grafana dashboards of `deploy/dashboards/` from their source |
| `just kind-down` | Deletes the kind cluster; `--all` deletes the local registry and the cluster's Docker network too. |
| `just serve-api` | Builds and runs the [API](docs/api.md) in the foreground, on `127.0.0.1:8080`, with the checker on `PATH`. It needs the job store, as `just valkey` runs it. |
| `just serve-memory` | Runs the in-memory implementation of the [contract](contracts/README.md) in the foreground, on `127.0.0.1:18010`. |
| `just serve-modal-local` | Runs the [Modal target's application](docs/contract.md#the-modal-targets-application-locally) in the foreground, on `127.0.0.1:18040`, with its store in memory and its parses run in the same process, against the simulator (`just sim`; `just fetch-models` once). Uses nothing of Modal and spends nothing. |
| `just standin-worker` | Runs the [stand-in worker](docs/contract.md#the-api-and-the-stand-in-worker) in the foreground, which moves the API's jobs through their life without parsing them. It needs the job store, as `just valkey` runs it. |
| `just parse-limits` | Parses the worst documents in the worker's [parse process](docs/worker.md#the-parse-process) under its default bounds and prints the time and memory each takes. It needs Docker for the simulator and the layout model's weights, and takes minutes. |
| `just worker` | Runs the [worker](docs/worker.md) in the foreground, against the job store of `just valkey` and the simulator of `just sim`. It needs the layout model's weights, for its [parse process](docs/worker.md#the-parse-process). |
| `just contract <base-url>` | Runs the contract suite against the target served at `<base-url>`. Not part of `check`: it needs a running target, such as `just serve-memory` in another terminal. |
| `just schemathesis <base-url>` | Sends requests generated from the OpenAPI document to the target served at `<base-url>`, and checks the answers against it. Needs a running target, like `contract`. |
| `just modal-spend` | Prints this month's spend on Modal and what the [budget guard](docs/modal.md) would allow. Spends nothing; asked to, it creates the guard's ledger or changes it. |
| `just check-release <tag>` | Checks an annotated [release tag](#releases) on the checked-out commit and prints the release's title. |
| `just release-notes` | Prints the release notes that the commits since the last tag would produce. |
| `just docs-build` | Builds the [docs site](docs/site.md) into `site/`, and fails on a broken link, a page its navigation leaves out, or a built page that loads anything from another host. |
| `just docs-serve` | Serves the docs site on `127.0.0.1:8000`, rebuilt as its sources change. |
| `just readme-figures` | Rewrites the README's figures (SVG), and the alt text, counts and status the README repeats from them, from their sources. [`docs/assets/README.md`](docs/assets/README.md) says what each figure is drawn from. |
| `just readme-gifs` | Records the README's terminal GIFs from their `vhs` tapes and shrinks them. Needs `vhs`, `gifsicle` and Docker. |
| `just readme-assets` | Both of the above: rebuilds every README asset. |
| `just readme-check` | Changes nothing; fails if a README figure or its generated text differs from its sources, a vendored logo has changed, a tape has no GIF, or a link in the README, this page or a page of the docs site does not resolve. |

[Running the contract suite](docs/contract.md) says how to run it against any target, with the headers its perimeter asks for, its options and what each run needs from the target, and how Schemathesis is set up.

`lint`, `test` and `check` each split into a `-python` and a `-rust` recipe, such as `just check-rust`, to run one language on its own.

Every recipe runs Python tools through `uv run --locked` and runs each Cargo command that resolves dependencies with `--locked` (`cargo fmt` does not take the flag and does not touch `Cargo.lock`), so a recipe stops with an error if `uv.lock` no longer matches the `pyproject.toml` files, or `Cargo.lock` the `Cargo.toml` files, rather than quietly updating it. After changing a dependency or a package version, run `uv lock` for Python, or any Cargo command without `--locked` (such as `cargo build`) for Rust, and commit the new lock file with the change.

### Continuous integration

Every pull request and every push to `main` runs the workflow in [`.github/workflows/ci.yml`](.github/workflows/ci.yml). It runs the recipes you run locally: one job each for `just check-python` and `just check-rust`, the two halves of `just check`, one for the worker's tests, `just test-worker`, and one for the MCP tool's, `just test-mcp`, both of which the Python job leaves out, and one for `just hooks` and `just docs-build`, all on Ubuntu but for the MCP tool's, which also runs on macOS and Windows, with uv and `just` at versions pinned in the workflow and Rust from `rust-toolchain.toml`. The Python job also runs the [simulator](docs/simulator.md) and the job store's server: it sets `SLM_OCR_REQUIRE_SIMULATOR=1` and `SLM_OCR_REQUIRE_VALKEY=1`, so the simulator tests and the tests of the stand-in worker fail there instead of being skipped. Among them are the end-to-end tests of `slm-ocr parse`, which run the command against the simulator with the real layout model. It restores the layout model's weights from a cache named after the model's revision and their SHA-256s, which `main` alone saves, downloads them on a miss, and sets `SLM_OCR_REQUIRE_LAYOUT_MODEL=1`, so the tests that need them fail there instead of being skipped. The `worker` job sets `SLM_OCR_REQUIRE_VALKEY=1` in the same way and, for the tests of the [parse process](docs/worker.md#the-parse-process), `SLM_OCR_REQUIRE_SIMULATOR=1` and `SLM_OCR_REQUIRE_LAYOUT_MODEL=1`, with the weights from the same cache. The `mcp` job runs `just test-mcp` on Ubuntu, macOS and Windows, because the tool's [confinement to a workspace](docs/mcp.md#the-workspace) rests on each system's paths and links; its tests need no Docker and no model. The `parse-limits` job runs `just parse-limits`: the worst documents through that process under its default bounds, against the simulator, printing what each takes. It is a job of its own because one of them, 500 blank pages, takes minutes of layout detection, so `just check` leaves these tests out. The `benchmarks` job installs the scorers' and the SDK's environments with `just bench-envs` and the browser of olmOCR-bench's math tests with `just bench-chromium` (cached, and saved by `main` alone), restores the SDK's layout model from a cache of its own (which `main` alone saves) or fetches it, and runs `just test-scorers` with `SLM_OCR_REQUIRE_SIMULATOR=1`, `SLM_OCR_REQUIRE_LAYOUT_MODEL=1` and `SLM_OCR_REQUIRE_SCORERS=1`, the Python job's cache of the weights and a uv cache of its own; it pulls no scorer image, so OmniDocBench runs without its formula metric. The Rust job installs the locked Python environment, for the checker, and sets `SLM_OCR_REQUIRE_VALKEY=1` and `SLM_OCR_REQUIRE_CHECKER=1`, so the tests of the job store and of the document check fail there instead of returning early. It then checks that the API's dependency tree holds no document parser, and runs `cargo deny check licenses`, which fails on a Rust dependency under a licence that [`deny.toml`](deny.toml) does not allow. The `contract` job starts the in-memory implementation with `just serve-memory` and runs, over HTTP, the contract suite against it with `just contract`, once for each outcome a job can have, and then [Schemathesis](docs/contract.md#schemathesis) with `just schemathesis`. The `contract-api` job does both again against the Rust API, built in release mode, with Valkey and the simulator from `compose.yaml` and the [worker](docs/contract.md#the-api-and-the-worker) parsing its jobs, with the layout model's weights from the Python job's cache; its workers' logs are shown at the end. The `contract-modal-local` job does both again against the [Modal target's application](docs/contract.md#the-modal-targets-application-locally), run with `just serve-modal-local`, without Modal and with no credentials for it. The `images` job builds the API's and the worker's [images](docs/kubernetes.md#the-images) for `linux/amd64` from [`docker-bake.hcl`](docker-bake.hcl), which `just images` builds from too, keeping Buildx's layer cache in the Actions cache, which `main` alone saves; checks them with `just test-images`; and prints their sizes and what a check of a document costs in them. It pushes no image. The `kubernetes` job puts the stack on a [kind cluster](docs/kubernetes.md#in-ci) with `just kind-up`, builds the images from the Actions cache as the `images` job does, loads them with `just kind-deploy`, runs `just kind-test` on the cluster, in two shards side by side that divide the tests between them, and shows every pod's logs if one of them fails; the tests of the rendered manifests run in the Python job, which sets `SLM_OCR_REQUIRE_KUBECTL=1`. On a pull request into `main` the two shards run only if the change can affect them; on `main`, when the workflow is started by hand, and on a pull request into another branch, which may not itself have passed them, they always run. The `changes` job decides with [`scripts/ci_jobs.py`](scripts/ci_jobs.py), from the paths that the pull request changes against its base. The script lists what the jobs on kind depend on, among it `deploy/`, what the images are built from, the packages and documents the tests use, the lock files, the `justfile` and the workflow itself, and what they cannot depend on, such as `docs/` and `plans/`. The shards are skipped only when every changed path is in the second list and not in the first, so a path in neither list runs them, as does a comparison that fails. A new dependency of the tests or the images goes into the first list in the same pull request. The `kubernetes-measure` job runs `just kind-measure` on a kind cluster of its own when the job store's configuration or the code that measures it changed, or the workflow was started by hand, and otherwise ends once it has decided. The README's figures and generated text are checked against their sources twice over: by a test in the Python job and by the `readme-check` hook in the hooks job. A final job, `ci-ok`, passes only if every other job passed, or, for the two shards on kind alone, was skipped on the word of `changes`. A job that fails or is cancelled fails it in a step of the workflow's own, before anything is checked out; `scripts/ci_jobs.py` then judges the skips, and fails one that `changes` did not call for. It is the one check that stands for this workflow and the one the ruleset requires. A newer push to a pull request cancels its run still in progress, while every commit on `main` keeps its run.

A second workflow, [`.github/workflows/pr-title.yml`](.github/workflows/pr-title.yml), runs the `PR title` check described in step 4. It is separate so that editing a title re-runs only that check.

Dependabot ([`.github/dependabot.yml`](.github/dependabot.yml)) opens one grouped pull request a week for each of workflow actions, Cargo, Python, `docker-compose` images (the simulator and Valkey), the images' Dockerfiles (their bases and build stages; `NOTICE` names each by digest and a test keeps it so) and pre-commit hooks, titled as Conventional Commits. They go through the same review and checks as any other change.

### Releases

A release is a version tag, `vX.Y.Z`, on a commit on `main`. Versions follow [Semantic Versioning](https://semver.org/); before 1.0, a `feat` or a breaking change raises the minor version, and anything else the patch version. A release that closes a milestone takes the next minor version, in the order the milestones close, so the version number need not match the milestone's number.

The versioned files are `core/pyproject.toml`, `services/worker/pyproject.toml` and every `Cargo.toml` that sets a version of its own: today `services/api/Cargo.toml`, then any Rust member added later, and the root `Cargo.toml` if the version moves to `[workspace.package]`. They all hold the same version. `contract-suite/`, `targets/modal/` and `benchmarks/` are not released and stay at `0.0.0`. The [MCP tool](docs/mcp.md)'s `clients/mcp/pyproject.toml` holds a version too, which the closing of milestone 12 sets to the release's; the check does not read it.

1. Open a pull request that sets the new version in every versioned file and updates both lock files, and merge it as usual.
2. Preview the notes with `just release-notes`.
3. Tag the merged commit: `git switch main && git pull`, then `git tag -a vX.Y.Z -m "vX.Y.Z: milestone N, <name>"`, for example `git tag -a v0.4.0 -m "v0.4.0: milestone 7, Rust API"`. The first line of the message becomes the release title, so it must start with the tag's name; for a release that closes no milestone, say after the colon what it holds. Leave a blank line between the title and any body: git takes the whole first paragraph as the title, so the check refuses one that spans more than a line.
4. Check the tag with `just check-release vX.Y.Z`, which prints the title, then push it with `git push origin vX.Y.Z`. Pushing the tag publishes a release, which is an outward action, so this is the owner's step: the owner tags, or approves the exact tag and message.

The tag starts [`.github/workflows/release.yml`](.github/workflows/release.yml). It checks that the tag is on `main`, and runs [`scripts/release_check.py`](scripts/release_check.py), as `just check-release` does: the tag is annotated, its title is a single line that starts with its name, and every versioned file, as committed, equals it. It then builds the notes with [git-cliff](https://git-cliff.org/) from the Conventional Commit titles since the previous tag ([`cliff.toml`](cliff.toml)), and publishes the GitHub release. A failed check publishes nothing; delete the tag, fix the cause and tag again.

## What "done" means

A **task** is done when its pull request is squash-merged and its issue is closed. That requires every acceptance criterion to be backed by a test or by captured evidence, the checks to pass, and every review comment to have an answer.

A **milestone** is done when all of the following are true:

- its tests are green;
- the documentation is updated;
- every deviation from the reference is recorded in the [deviations register](docs/deviations.md);
- its exit evidence, listed in the [milestone plan](plans/02-milestones.md), is captured; and
- a release is tagged.

## Where things are written down

- **GitHub issues and milestones** are the live record of what is open and what is done.
- **[`contracts/`](contracts/)** holds the files both targets are held to, such as the output schema, and [its README](contracts/README.md) the versioning policy.
- **[`plans/`](plans/)** holds the reference analysis, the settled decisions, the milestone plan and the task breakdown of each current milestone.
- **[`docs/deviations.md`](docs/deviations.md)** lists every deliberate deviation from the reference: what the reference does, what this project does instead, and why. A deviation gets its row in the same pull request that introduces it, or that settles it as a decision. The README's figures and part of its text are generated from this register, the milestone plan, the defect register, the example result `two-stage-pdf.json` and `slm_ocr`'s Markdown rendering, so a pull request that changes any of them runs `just readme-figures` and commits what it writes, or `just check` fails.
- **[`docs/adr/`](docs/adr/)** holds the decision records. A new choice that is hard to reverse, surprising and a real trade-off gets a record in the same pull request. Changing a settled decision is the owner's call, so raise it before building around it.
- **The [docs site](docs/site.md)** is built from `docs/`, as `mkdocs.yml` says. A new page goes into its navigation, and a page links to anything outside `docs/` by its full URL on GitHub.
- **[`docs/assets/`](docs/assets/)** holds the README's figures, the data and code they are generated from, the `vhs` tapes behind its recordings and the vendored logos, with [their sources and licences](docs/assets/README.md). A figure is changed by changing its source and running `just readme-figures`, never by editing the SVG, or the README text between `gen:` markers.
- **[`GLOSSARY.md`](GLOSSARY.md)** defines the project's vocabulary. Use its terms in code, documentation and pull requests. In particular, a *job* is the runtime unit and a *task* is a unit of development work.
- **[`CLAUDE.md`](CLAUDE.md)** gives this same workflow as instructions for AI coding agents. Its Rules section also holds project rules that apply to every contributor: material adapted from another project is recorded in [`NOTICE`](NOTICE), only measured figures are published, and GPU spend and outward actions wait for the owner; [`docs/adr/0005-licence-and-terms-constraints.md`](docs/adr/0005-licence-and-terms-constraints.md) adds a licence check for each new dependency. [`AGENTS.md`](AGENTS.md) is a symbolic link to `CLAUDE.md`, for agents that read that name.

On Windows, `AGENTS.md` is a link only with symbolic links enabled: turn on Developer Mode (or use an elevated shell) and clone with `git clone -c core.symlinks=true <url>`, or in an existing clone run `git config core.symlinks true` and `git checkout -- AGENTS.md`. Otherwise it is a one-line file.
