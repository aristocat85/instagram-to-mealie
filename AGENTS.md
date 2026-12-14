# Project Rules (`instagram-to-mealie`)

## 1. Pre-Push Versioning Policy (Mandatory)

Before **every** `git push` to GitHub:
1. Evaluate all commits/changes since the previous released version using **Semantic Versioning (`MAJOR.MINOR.PATCH`)**:
   - **PATCH (`x.y.Z`)**: Bug fixes, CI/lint fixes, packaging fixes, documentation updates, or internal refactorings with no new user-facing capabilities.
   - **MINOR (`x.Y.0`)**: Backwards-compatible new features, CLI commands, configuration options, or provider capabilities.
   - **MAJOR (`X.0.0`)**: Breaking changes to CLI flags, configuration keys/defaults, or persistent data formats.
2. Keep all version declarations strictly synchronized across:
   - `pyproject.toml` (`[project].version`)
   - `src/instagram_to_mealie/__init__.py` (`__version__`)
   - `homeassistant/config.yaml` (`version`)
   - `uv.lock` (run `uv sync --offline --extra dev`)
3. Commit the version bump before pushing (or include it cleanly in the release commit) so Home Assistant Supervisor detects new add-on updates automatically.

## 2. Development & Secret Hygiene

- Follow Contract-First TDD (`docs/specs/` -> tests -> implementation -> refactor).
- Never commit `.env`, `session.json`, `*.session`, `*.sqlite*`, `data/`, or real tokens/URLs.
- Run `.venv/bin/pytest`, `.venv/bin/ruff check --no-cache src tests scripts`, `.venv/bin/ruff format --check src scripts`, and `.venv/bin/mypy src scripts` before pushing.
