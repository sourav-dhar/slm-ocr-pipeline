# Contributing

This page describes how a change reaches `main`. The same path applies to every change, whoever writes it. Decisions D25–D29 in [`plans/01-decisions.md`](plans/01-decisions.md) are the settled core of this workflow, and that file wins wherever this page disagrees with it. The step-level detail (branch names, what a description holds, how a review is answered) mirrors [`CLAUDE.md`](CLAUDE.md). A change to the workflow updates both files in the same pull request.

Some of the checks and repository settings named here are still being put in place during milestone 1 (see the [task breakdown](plans/milestone-01-foundation.md)). Until a check exists, the pull request says how the change was verified by hand. Until the repository allows only squash merges and takes the commit message from the pull request, the owner chooses "Squash and merge" and sets the commit title and body by hand.

## The path of a change

### 1. Start from an issue

Work is tracked as GitHub issues grouped into milestones. One issue is one task: a single pull request, sized for one working session, with its acceptance criteria listed under "Accept when".

The [milestone plan](plans/02-milestones.md) gives the order of the milestones. The current milestone's tasks are in its breakdown in [`plans/`](plans/). You are ready to start a task when you can restate its acceptance criteria.

### 2. Branch

`main` is protected, so nothing is pushed to it directly. Branch from an up-to-date `main` and name the branch `<type>/<issue>-<slug>`, for example `feat/3-rust-workspace`. A branch lives for one task.

### 3. Make the change

Write the test first wherever the change can be tested. The change is ready for a pull request when:

- every acceptance criterion is backed by a test or by evidence you captured, such as command output or a link to a CI run; and
- `just check` passes locally.

### 4. Open a pull request

The title is a [Conventional Commit](https://www.conventionalcommits.org/en/v1.0.0/): `<type>(<optional scope>): <summary>`, for example `feat(api): serve GET /healthz`. Common types are `feat`, `fix`, `docs`, `test`, `refactor`, `perf`, `build`, `ci` and `chore`. Pull requests are squash-merged, so the title becomes the one commit that lands on `main`. Commit messages on the branch are read only by the reviewer.

The description says:

- what changed;
- why;
- how each acceptance criterion was verified; and
- which issue it closes, as `Closes #N`.

Commit messages and pull-request descriptions carry only engineering content. Leave out lines that credit a tool, such as `Co-Authored-By` trailers for an assistant or "Generated with" footers.

CI must pass before the pull request can merge.

### 5. Review

Review happens in a different working session from the one that wrote the change. A working session is one sitting at the code, by a person or by an AI coding agent. The session that wrote a change does not review it.

The reviewer reads the diff cold, against the task's acceptance criteria and the [settled decisions](plans/01-decisions.md). Each finding is posted as an inline comment on the pull request, followed by one summary comment with a verdict. The reviewer does not change the code.

### 6. Answer the review

Every review comment gets an answer. Either change the code and reply with what changed, or reply with why not. This step is finished when every comment has an answer and CI is green.

### 7. Merge

The owner merges, by squash.

## Running the checks locally

Install three tools: [uv](https://docs.astral.sh/uv/), which manages Python, the virtual environment and the dependencies; [rustup](https://rustup.rs/), which manages the Rust toolchain; and [just](https://just.systems/), which runs the project's commands. uv fetches Python 3.12 itself if it is missing, and the type checker brings its own Node.js. Run `rustup install` once from the repository root: it reads `rust-toolchain.toml` and installs the pinned Rust version with `rustfmt` and `clippy`. On Windows, Rust also needs the Visual Studio C++ build tools, which the rustup installer offers to add.

From the repository root, `uv sync` creates `.venv` with the `core/` package (`slm_ocr`, installed editable) and the development tools pinned in `uv.lock`. Cargo fetches the Rust dependencies pinned in `Cargo.lock` on first use and builds into `target/`. `just check` is then the local gate: it is what step 3 asks for, and it changes no tracked files (gitignored caches such as `.venv/`, `target/`, `.coverage` and the tool caches may appear). The recipes work the same from a POSIX shell and from PowerShell.

| Recipe | What it does |
| --- | --- |
| `just fmt` | Sorts imports and formats Python with ruff, and formats Rust with `cargo fmt`. The only recipe that rewrites files. |
| `just lint` | Runs the ruff linter and checks formatting in both languages, then runs clippy with every warning treated as an error. Fixes nothing. |
| `just typecheck` | Runs pyright in strict mode over `core/`. Rust is type-checked as part of `lint` and `test`. |
| `just test` | Runs pytest with a coverage report of the lines and branches not covered, then `cargo test`. |
| `just check` | Runs every check, Python first (`check-python`: lint, type-check, tests), then Rust (`check-rust`: format check, clippy, tests), stopping at the first failure. |

`lint`, `test` and `check` each split into a `-python` and a `-rust` recipe, such as `just check-rust`, to run one language on its own.

Every recipe runs Python tools through `uv run --locked` and runs each Cargo command that resolves dependencies with `--locked` (`cargo fmt` does not take the flag and does not touch `Cargo.lock`), so a recipe stops with an error if `uv.lock` no longer matches the `pyproject.toml` files, or `Cargo.lock` the `Cargo.toml` files, rather than quietly updating it. After changing a dependency or a package version, run `uv lock` for Python, or any Cargo command without `--locked` (such as `cargo build`) for Rust, and commit the new lock file with the change.

### Continuous integration

Every pull request and every push to `main` runs the workflow in [`.github/workflows/ci.yml`](.github/workflows/ci.yml). It runs the same recipes as `just check`: one job runs `just check-python` and another `just check-rust`, both on Ubuntu, with uv and `just` at versions pinned in the workflow and Rust from `rust-toolchain.toml`. A final job, `ci-ok`, passes only if every other job passed, so it is the one check that stands for this workflow. A newer push to a pull request cancels its run still in progress, while every commit on `main` keeps its run.

## What "done" means

A **task** is done when its pull request is squash-merged and its issue is closed. That requires every acceptance criterion to be backed by a test or by captured evidence, the checks to pass, and every review comment to have an answer.

A **milestone** is done when all of the following are true:

- its tests are green;
- the documentation is updated;
- every deviation from the reference is recorded;
- its exit evidence, listed in the [milestone plan](plans/02-milestones.md), is captured; and
- a release is tagged.

## Where things are written down

- **GitHub issues and milestones** are the live record of what is open and what is done.
- **[`plans/`](plans/)** holds the reference analysis, the settled decisions, the milestone plan and the current milestone's task breakdown.
- **[`docs/adr/`](docs/adr/)** holds the decision records. A new choice that is hard to reverse, surprising and a real trade-off gets a record in the same pull request. Changing a settled decision is the owner's call, so raise it before building around it.
- **[`GLOSSARY.md`](GLOSSARY.md)** defines the project's vocabulary. Use its terms in code, documentation and pull requests. In particular, a *job* is the runtime unit and a *task* is a unit of development work.
- **[`CLAUDE.md`](CLAUDE.md)** gives this same workflow as instructions for AI coding agents. [`AGENTS.md`](AGENTS.md) is a symbolic link to it, for agents that read that name; on Windows, turn on Developer Mode (or use an elevated shell) and clone with `git clone -c core.symlinks=true <url>`, or in an existing clone run `git config core.symlinks true` and `git checkout -- AGENTS.md`, so that it is a link and not a one-line file. Its Rules section also holds project rules that apply to every contributor: material adapted from another project is recorded in [`NOTICE`](NOTICE), only measured figures are published, and GPU spend and outward actions wait for the owner; [`docs/adr/0005-licence-and-terms-constraints.md`](docs/adr/0005-licence-and-terms-constraints.md) adds a licence check for each new dependency.
