"""What the tests that render the manifests need."""

import os

import pytest

from slm_kube import tools


def require_kubectl() -> None:
    """Without ``kubectl``, skip the test that asks, or fail it with
    ``SLM_OCR_REQUIRE_KUBECTL=1``, as in CI."""
    if tools.find_kubectl() is None:
        message = "kubectl is not installed, so the manifests cannot be rendered"
        if os.environ.get("SLM_OCR_REQUIRE_KUBECTL") == "1":
            pytest.fail(f"{message} (SLM_OCR_REQUIRE_KUBECTL=1)", pytrace=False)
        pytest.skip(message)
