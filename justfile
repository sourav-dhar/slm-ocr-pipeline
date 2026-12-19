# Recipes run under sh on Linux and macOS and under PowerShell on Windows, so
# each line is a plain command that both shells accept. Python tools run through
# `uv run --locked` and every Cargo command that resolves dependencies runs with
# `--locked` (`cargo fmt` takes no such flag and leaves Cargo.lock alone), so a
# stale uv.lock or Cargo.lock fails the recipe instead of being rewritten.

set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

# List the recipes
default:
    @just --list

# Rewrite files: sort imports and format Python, format Rust
fmt:
    uv run --locked ruff check --select I --fix
    uv run --locked ruff format
    cargo fmt --all

# Check lint and formatting in both languages without changing tracked files
lint: lint-python lint-rust

# Lint the Python code and check its formatting
lint-python:
    uv run --locked ruff check
    uv run --locked ruff format --check

# Check the Rust formatting, then run clippy with warnings denied
lint-rust:
    cargo fmt --all --check
    cargo clippy --workspace --all-targets --locked -- -D warnings

# Type-check Python in strict mode (Rust is type-checked by clippy and test)
typecheck:
    uv run --locked pyright

# Run the tests in both languages
test: test-python test-rust

# Run the Python tests with a coverage report
test-python:
    uv run --locked pytest

# Run the Rust tests
test-rust:
    cargo test --workspace --locked

# Run every check; changes no tracked files
check: check-python check-rust

# The Python half of check, run by CI's Python job
check-python: lint-python typecheck test-python

# The Rust half of check, run by CI's Rust job
check-rust: lint-rust test-rust
