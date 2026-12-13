# Slice 7 Contract Specification: Docker, Home Assistant Add-on, Documentation & Gemini Polish

This specification is the binding contract for **Slice 7** (final packaging & polish).

---

## 1. Gemini Default & HTTP Error Diagnostics Polish

1. **Updated Gemini Default Model (`config.py`, `llm/gemini_client.py`, `.env.example`):**
   - Change default `gemini_model` from `"gemini-2.5-flash"` (retired Dec 1, 2026) to `"gemini-flash-latest"`.
   - Update existing test expectations in `tests/` that previously asserted `"gemini-2.5-flash"` as the default.

2. **Redacted Non-2xx Error Detail (`llm/_shared.py`):**
   - In `post_llm_json(...)`, when `not response.is_success` (for status codes other than 429 and `unavailable_status_codes`), include a sanitized, truncated snippet of `response.text` (up to 300 chars, whitespace-collapsed, redacted with `_maybe_redact(..., secrets)`) when non-empty:
     `f"{provider_name} request failed with HTTP {response.status_code}: {detail}"` (or without `: ...` if response body is empty).
   - Secrets MUST remain completely redacted in the resulting `ExtractorError`.

---

## 2. Standalone Docker Packaging

Files at repository root:
- `.dockerignore`: MUST exclude `.git`, `.venv`, `.env`, `data`, `media_cache`, `*.session`, `session.json`, `*.sqlite`, `*.db`, `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`.
- `Dockerfile`:
  - Uses `python:3.12-slim` base image.
  - Installs the project and its runtime dependencies without dev dependencies.
  - Configures `DATA_DIR=/data` and `VOLUME ["/data"]`.
  - Uses `instagram-to-mealie` as entrypoint with default command `["run"]`.
- `compose.yaml`:
  - Defines service `instagram-to-mealie` building `.`, `env_file: [".env"]`, mounting `./data:/data`, `restart: unless-stopped`.

---

## 3. Home Assistant Add-on Packaging

Files:
- `repository.yaml` at repo root:
  - Must be valid YAML mapping containing `name`, `url` (`https://github.com/aristocat85/instagram-to-mealie`), and `maintainer`.
- `homeassistant/config.yaml`:
  - Must be valid YAML mapping containing `name`, `version`, `slug` (`instagram_to_mealie`), `description`, `url`, `arch` (including `amd64` and `aarch64`), `startup` (`application`), `boot` (`auto`), `map` (including `addon_config:rw`), `options`, and `schema`.
  - Every key in `options` and `schema` MUST match an exact field name in `AppSettings.model_fields` (with `mealie_api_token`, `mealie_base_url`, `ig_username`, `ig_collection_name` represented in `schema`).
  - Combining `homeassistant/config.yaml`'s `options` with valid required credentials into a temporary `/data/options.json` MUST load cleanly through `load_settings(...)` with zero `ConfigError`.
- `homeassistant/Dockerfile`:
  - Supports HA `ARG BUILD_FROM` (with valid Python 3.12 installation / runtime setup) and installs the package cleanly, copying `homeassistant/run.sh` as executable entrypoint.
- `homeassistant/run.sh`:
  - Executable shell script (`#!/usr/bin/env bash` or `#!/usr/bin/with-contenv bash`), `set -euo pipefail`, invoking `exec instagram-to-mealie run`.
- `homeassistant/DOCS.md`:
  - Clear setup & configuration instructions for Home Assistant users (including `session.json` onboarding via `--session-id`).

---

## 4. Public Repository Documentation (`README.md`)

Comprehensive `README.md` covering:
- Project overview & architecture (two decoupled cycles: Sync vs. Process)
- Prerequisites & quickstart (local Python/`uv`, Docker / Docker Compose, Home Assistant Add-on)
- Instagram onboarding (`login --session-id` walkthrough + why secondary/rate-limited sync is recommended)
- LLM configuration (Google Gemini Free Tier vs. Remote Ollama)
- Mealie API token creation
- Configuration reference table
- Development & Contract-First TDD workflow (`pytest`, `ruff`, `mypy`)
