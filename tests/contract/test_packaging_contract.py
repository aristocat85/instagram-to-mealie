"""Contract tests for Slice 7 Docker, Home Assistant add-on, and documentation packaging."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

import instagram_to_mealie
from instagram_to_mealie.config import AppSettings, load_settings
from instagram_to_mealie.models import LlmProvider

REPO_ROOT = Path(__file__).resolve().parents[2]

_SETTING_ENV_KEYS = {
    "ig_username",
    "ig_collection_name",
    "ig_session_file",
    "ig_fetch_limit_per_sync",
    "ig_sync_interval_hours",
    "process_interval_seconds",
    "max_retries",
    "retry_backoff_minutes",
    "llm_provider",
    "llm_target_language",
    "ollama_base_url",
    "ollama_model",
    "ollama_target_language",
    "ollama_pipeline_mode",
    "ollama_health_timeout_s",
    "ollama_inference_timeout_s",
    "gemini_api_key",
    "gemini_model",
    "gemini_base_url",
    "gemini_timeout_s",
    "mealie_base_url",
    "mealie_api_token",
    "mealie_default_tags",
    "mealie_include_original_caption",
    "data_dir",
    "sqlite_path",
    "media_cache_dir",
    "log_level",
    "log_format",
}


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"Expected YAML file at {path}"
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), f"{path} must parse as a YAML mapping"
    return loaded


def test_repository_yaml_contract() -> None:
    """repository.yaml exists and defines valid Home Assistant add-on repository metadata."""
    data = _load_yaml_mapping(REPO_ROOT / "repository.yaml")

    for key in ("name", "url", "maintainer"):
        assert isinstance(data.get(key), str), f"repository.yaml.{key} must be a string"
        assert data[key].strip(), f"repository.yaml.{key} must be non-empty"

    assert data["url"] == "https://github.com/aristocat85/instagram-to-mealie"


def test_project_versions_are_synchronized_semver() -> None:
    """pyproject.toml, package __version__, and homeassistant/config.yaml share one SemVer."""
    pyproject_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject_version = pyproject_data["project"]["version"]
    ha_version = _load_yaml_mapping(REPO_ROOT / "homeassistant" / "config.yaml")["version"]
    pkg_version = instagram_to_mealie.__version__

    assert re.fullmatch(r"\d+\.\d+\.\d+", pyproject_version)
    assert pkg_version == pyproject_version
    assert ha_version == pyproject_version


def test_homeassistant_config_yaml_contract() -> None:
    """homeassistant/config.yaml defines required metadata and valid AppSettings keys."""
    config = _load_yaml_mapping(REPO_ROOT / "homeassistant" / "config.yaml")

    for key in ("name", "version", "description", "url"):
        assert isinstance(config.get(key), str) and config[key].strip(), (
            f"homeassistant/config.yaml.{key} must be a non-empty string"
        )

    assert config.get("slug") == "instagram_to_mealie"
    assert config.get("startup") == "application"
    assert config.get("boot") == "auto"

    arch = config.get("arch")
    assert isinstance(arch, list)
    assert {"amd64", "aarch64"}.issubset(set(arch))

    volumes_map = config.get("map")
    assert isinstance(volumes_map, list)
    assert "addon_config:rw" in volumes_map

    options = config.get("options")
    schema = config.get("schema")
    assert isinstance(options, dict)
    assert isinstance(schema, dict)

    valid_fields = set(AppSettings.model_fields)
    assert set(options.keys()) <= valid_fields
    assert set(schema.keys()) <= valid_fields
    assert {
        "mealie_api_token",
        "mealie_base_url",
        "ig_username",
        "ig_collection_name",
    }.issubset(set(schema.keys()))


@pytest.mark.parametrize("provider", ["ollama", "gemini"])
def test_homeassistant_options_load_settings_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider: str,
) -> None:
    """Simulated options.json from homeassistant/config.yaml loads cleanly via load_settings."""
    for key in list(os.environ):
        if key.lower() in _SETTING_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    config = _load_yaml_mapping(REPO_ROOT / "homeassistant" / "config.yaml")
    options = dict(config["options"])
    options.update(
        {
            "ig_username": "synthetic_ha_user",
            "ig_collection_name": "Saved Recipes",
            "mealie_base_url": "https://mealie.example.test",
            "mealie_api_token": "synthetic-ha-mealie-token",
            "llm_provider": provider,
        }
    )
    if provider == "ollama":
        options["ollama_base_url"] = "http://ollama.example.test:11434"
    else:
        options["gemini_api_key"] = "synthetic-ha-gemini-key"

    options_file = tmp_path / "options.json"
    options_file.write_text(json.dumps(options), encoding="utf-8")

    settings = load_settings(options_path=options_file, env_file=None)
    assert settings.llm_provider is LlmProvider(provider)
    assert settings.ig_username == "synthetic_ha_user"


def test_dockerignore_excludes_sensitive_and_runtime_artifacts() -> None:
    """.dockerignore exists and excludes secrets, local env, data, sessions, and caches."""
    dockerignore_path = REPO_ROOT / ".dockerignore"
    assert dockerignore_path.is_file()

    entries = {
        line.strip().rstrip("/")
        for line in dockerignore_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    required_exclusions = {
        ".env",
        ".venv",
        "data",
        "media_cache",
        "*.session",
        "session.json",
        "*.sqlite",
        "*.db",
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
    assert required_exclusions <= entries


def test_standalone_dockerfile_contract() -> None:
    """Dockerfile uses python:3.12-slim, sets /data, and runs instagram-to-mealie run."""
    dockerfile_path = REPO_ROOT / "Dockerfile"
    assert dockerfile_path.is_file()
    content = dockerfile_path.read_text(encoding="utf-8")

    assert "python:3.12-slim" in content
    assert "DATA_DIR=/data" in content
    assert 'VOLUME ["/data"]' in content
    assert "instagram-to-mealie" in content
    assert "run" in content


def test_compose_yaml_contract() -> None:
    """compose.yaml defines the instagram-to-mealie service with .env and ./data:/data."""
    compose = _load_yaml_mapping(REPO_ROOT / "compose.yaml")

    services = compose.get("services")
    assert isinstance(services, dict)
    service = services.get("instagram-to-mealie")
    assert isinstance(service, dict)

    assert "build" in service
    env_file = service.get("env_file")
    if isinstance(env_file, str):
        assert env_file == ".env"
    else:
        assert isinstance(env_file, list)
        assert ".env" in env_file

    volumes = service.get("volumes")
    assert isinstance(volumes, list)
    assert "./data:/data" in volumes
    assert service.get("restart") == "unless-stopped"


def test_homeassistant_dockerfile_and_run_sh_contract() -> None:
    """homeassistant/Dockerfile and executable homeassistant/run.sh satisfy HA add-on contract."""
    ha_dockerfile = REPO_ROOT / "homeassistant" / "Dockerfile"
    assert ha_dockerfile.is_file()
    dockerfile_content = ha_dockerfile.read_text(encoding="utf-8")
    assert "BUILD_FROM" in dockerfile_content
    assert "COPY run.sh /run.sh" in dockerfile_content
    # HA Supervisor sets build context strictly to homeassistant/,
    # so parent repo paths cannot be copied.
    assert "COPY homeassistant/" not in dockerfile_content
    assert "COPY src/" not in dockerfile_content
    assert "COPY pyproject.toml" not in dockerfile_content
    assert "git+https://github.com/aristocat85/instagram-to-mealie.git" in dockerfile_content
    # Ensure config.yaml is copied before pip install so version bumps bust Docker cache.
    copy_config_idx = dockerfile_content.find("COPY config.yaml ")
    pip_install_idx = dockerfile_content.find("python3 -m pip install")
    assert copy_config_idx != -1
    assert pip_install_idx != -1
    assert copy_config_idx < pip_install_idx

    run_sh = REPO_ROOT / "homeassistant" / "run.sh"
    assert run_sh.is_file()
    assert os.access(run_sh, os.X_OK), "homeassistant/run.sh must have the executable bit set"

    run_sh_content = run_sh.read_text(encoding="utf-8")
    first_line = run_sh_content.splitlines()[0].strip() if run_sh_content.splitlines() else ""
    assert first_line in {"#!/usr/bin/env bash", "#!/usr/bin/with-contenv bash"}
    assert "set -euo pipefail" in run_sh_content
    assert "exec instagram-to-mealie run" in run_sh_content


def test_homeassistant_docs_md_contract() -> None:
    """homeassistant/DOCS.md exists, is non-empty, and documents --session-id onboarding."""
    docs_path = REPO_ROOT / "homeassistant" / "DOCS.md"
    assert docs_path.is_file()
    content = docs_path.read_text(encoding="utf-8")
    assert content.strip()
    assert "--session-id" in content
    assert "session.json" in content


def test_readme_md_contract() -> None:
    """README.md covers setup, session-id onboarding, Gemini, Ollama, Mealie, HA, and TDD."""
    readme_path = REPO_ROOT / "README.md"
    assert readme_path.is_file()
    content = readme_path.read_text(encoding="utf-8")
    assert len(content.strip()) > 200

    lowered = content.lower()
    for term in (
        "--session-id",
        "gemini",
        "ollama",
        "mealie",
        "home assistant",
        "docker",
        "pytest",
        "ruff",
        "mypy",
    ):
        assert term in lowered, f"README.md must document {term!r}"
