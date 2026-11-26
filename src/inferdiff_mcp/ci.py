"""Generate CI templates using the CLI shared by inferdiff 0.1.1 and v0.2."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlsplit


DEFAULT_CI_ENDPOINT = "https://api.example.com/v1"
DEFAULT_CI_MODEL = ""

_REQUIREMENT = "inferdiff>=0.1.1"
_WINDOWS_PATH = re.compile(r"\b[a-z]:[\\/]", re.IGNORECASE)
_AUTHORITY = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.?|\[[A-Fa-f0-9:.]+\])(?::[0-9]+)?")
_PATH_CREDENTIAL = re.compile(
    r"/(?:key|(?:x[-_])?api[-_]?key|(?:access|auth|refresh|session)?[-_]?token|"
    r"bearer|secret|password|sig(?:nature)?)[/=:].+",
    re.IGNORECASE,
)

_GITHUB_ACTIONS = """name: inferdiff canary
"on":
  workflow_dispatch: {}
  schedule:
    - cron: '0 3 * * *'
permissions:
  contents: read
jobs:
  canary:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.12"
      - name: Install inferdiff
        run: python -m pip install '%(requirement)s'
      - name: Check the streaming contract
        env:
          OPENAI_API_KEY: ${{ secrets.LLM_API_KEY }}
          INFERDIFF_ENDPOINT: %(endpoint)s
          INFERDIFF_MODEL: %(model)s
          INFERDIFF_PROFILE: %(profile)s
        run: |
          python -m inferdiff doctor "$INFERDIFF_ENDPOINT" --model="$INFERDIFF_MODEL" \\
            --profile="$INFERDIFF_PROFILE" --no-color
"""

_GITLAB_CI = """inferdiff-canary:
  image: python:3.12-slim
  variables:
    INFERDIFF_ENDPOINT: %(endpoint)s
    INFERDIFF_MODEL: %(model)s
    INFERDIFF_PROFILE: %(profile)s
  before_script:
    - python -m pip install '%(requirement)s'
  script:
    - |
      LLM_API_KEY="${LLM_API_KEY:-}"
      OPENAI_API_KEY="$LLM_API_KEY" python -m inferdiff doctor "$INFERDIFF_ENDPOINT" \\
        --model="$INFERDIFF_MODEL" --profile="$INFERDIFF_PROFILE" --no-color
"""

_PRE_COMMIT = """repos:
  - repo: local
    hooks:
      - id: inferdiff-canary
        name: inferdiff streaming contract
        entry: >-
          python -c 'import os, runpy; os.environ["OPENAI_API_KEY"] = os.environ.get("LLM_API_KEY", "");
          runpy.run_module("inferdiff", run_name="__main__")' doctor
        language: python
        additional_dependencies: [%(requirement_quoted)s]
        args:
          - %(endpoint)s
          - %(model_arg)s
          - %(profile_arg)s
          - --no-color
        pass_filenames: false
        always_run: true
        require_serial: true
        stages: [pre-commit]
"""

_TARGETS = {
    "github-actions": (
        ".github/workflows/inferdiff-canary.yml", _GITHUB_ACTIONS,
        "Set the LLM_API_KEY repository secret if authentication is required.",
    ),
    "gitlab-ci": (
        ".gitlab-ci.yml", _GITLAB_CI,
        "Merge the job into any existing CI configuration. Set LLM_API_KEY as a masked CI/CD variable if required.",
    ),
    "pre-commit": (
        ".pre-commit-config.yaml", _PRE_COMMIT,
        "Merge the hook into any existing configuration and run pre-commit install. "
        "The hook calls the live endpoint on commit and reads LLM_API_KEY from your environment.",
    ),
}
CI_TARGETS = tuple(_TARGETS)


class CIConfigError(ValueError):
    """An unsafe or invalid template argument, with a fixed diagnostic."""


def _safe_literal(value: str, redact: Callable[[str], str]) -> bool:
    for _ in range(3):
        if (not value.isprintable() or "$" in value or "\\" in value or _WINDOWS_PATH.search(value)
                or redact(value) != value):
            return False
        decoded = unquote(value)
        if decoded == value:
            return True
        value = decoded
    return False


def _validate_endpoint(endpoint: str, redact: Callable[[str], str]) -> None:
    try:
        url = urlsplit(endpoint)
        if (url.scheme not in ("http", "https") or not _AUTHORITY.fullmatch(url.netloc) or url.port == 0
                or "?" in endpoint or "#" in endpoint or any(char.isspace() for char in endpoint)
                or _PATH_CREDENTIAL.search(unquote(unquote(url.path))) or not _safe_literal(endpoint, redact)):
            raise ValueError
    except ValueError:
        raise CIConfigError("endpoint must be an HTTP(S) URL without credentials, query, or fragment.") from None


def _scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def generate_ci_config(
    target: str, endpoint: str, model: str, profile: str, *, redact: Callable[[str], str],
) -> dict[str, Any]:
    """Return the relative path, YAML, and setup notes for a CI target."""
    if target not in _TARGETS:
        raise CIConfigError("target must be github-actions, gitlab-ci, or pre-commit.")
    if profile not in ("quick", "relay", "full"):
        raise CIConfigError("profile must be quick, relay, or full.")
    _validate_endpoint(endpoint, redact)
    if not _safe_literal(model, redact):
        raise CIConfigError("model must be a literal model ID without credentials.")

    path, template, setup = _TARGETS[target]
    notes = [setup]
    if endpoint == DEFAULT_CI_ENDPOINT:
        notes.append("Replace the example endpoint with your OpenAI-compatible base URL.")
    if not model:
        notes.append("inferdiff will discover a model from the endpoint when no model is set.")
    return {
        "target": target,
        "default_path": path,
        "yaml": template % {
            "endpoint": _scalar(endpoint), "model": _scalar(model), "profile": _scalar(profile),
            "model_arg": _scalar(f"--model={model}"), "profile_arg": _scalar(f"--profile={profile}"),
            "requirement": _REQUIREMENT, "requirement_quoted": _scalar(_REQUIREMENT),
        },
        "notes": notes,
    }
