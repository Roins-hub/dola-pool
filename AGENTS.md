# Repository Guidelines

## Project Structure & Module Organization

`server.py` hosts the FastAPI API and admin endpoints. Core business modules are organized under `dola_pool/` by responsibility (`scheduling/browser_pool.py` for account scheduling, `tasks/store.py` for SQLite persistence, `generation/` for pure API/Doubao/image generation, `automation/` for browser/work-mode execution, `identity/` for account login/credentials, and `network/` for proxies), with `config.py` at the repository root. Upstream protocol implementations and JavaScript signing helpers live in `protocol/`. See `ARCHITECTURE.md` for the full module map.

`web/index.html` contains the static admin UI; `web/docs.html` provides API documentation. Fonts live in `web/fonts/`, images in `assets/`, and browser extension code in `extensions/dola30/`. Automated tests and JavaScript harnesses live in `tests/`. Deployment scripts and container helpers live in `deploy/` and `docker/`.

## Build, Test, and Development Commands

Use Python 3.12 to match CI, with Node.js 18+ and FFmpeg/ffprobe available on PATH.

- `python -m venv .venv`: create an isolated environment; activate it before installing dependencies.
- `python -m pip install -r requirements-dev.txt`: install runtime, supplemental, and test dependencies.
- `python -m patchright install chromium`: install Chromium for the Patchright browser path.
- `uvicorn server:app --host 127.0.0.1 --port 8000`: run the API and admin panel locally.
- `python -m pytest -q tests`: run the CI test suite.
- `python -m pytest -q tests/test_store.py`: run a focused regression suite.
- `docker compose up -d --build`: build and launch the default container deployment.

The static UI requires no npm build; refresh after editing it.

## Coding Style & Naming Conventions

Use four-space Python indentation, `snake_case` functions and modules, `PascalCase` classes, and `UPPER_SNAKE_CASE` constants. Follow nearby typing and async patterns. Preserve surrounding HTML/JavaScript formatting and existing UI localization. No repository-wide formatter or linter configuration is present; keep changes focused.

## Testing Guidelines

Use pytest with `tests/test_<feature>.py` files and `test_<behavior>` functions. Add regression coverage for changed behavior, especially scheduling, retries, persistence, and API responses. Use `tmp_path`, monkeypatching, and upstream stubs to isolate credentials, databases, and network calls. Some UI checks invoke Node.js harnesses. No numerical coverage threshold is configured; run the full suite before submitting.

## Commit & Pull Request Guidelines

History mixes concise Chinese summaries with `fix(scope): ...`, `feat(scope): ...`, `docs: ...`, and release commits. Use a short, specific subject consistent with these patterns. PRs should explain the problem, resulting behavior, and validation commands; link relevant issues and include screenshots for panel changes. Update `API.md` or usage documentation when public behavior changes.

## Security & Configuration Tips

Use `.env.local` or `DOLA_ENV_FILE` for local settings; start from `deploy/dola.env.example`. Keep API keys, cookies, `cred.key`, account profiles, databases, and debug captures out of commits. Configure `DOLA_API_KEYS` and `DOLA_ADMIN_KEY` before exposing the service.
