# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt     # only dependency: cryptography
python app.py                                 # serves on config.ini host/port (default 0.0.0.0:8080)
python -m unittest discover tests             # all tests (stdlib unittest, no pytest)
python -m unittest tests.test_spa_manager.JsonRepositoryTests.<test_name>   # single test
```

No linter or formatter is configured. `.github/copilot-instructions.md` is partly stale (it says `app.py` is an empty placeholder); the app is fully implemented.

## Architecture

Standard-library HTTP app (`http.server.ThreadingHTTPServer`) with no web framework, JSON file storage, and server-side HTML templates. Keep it dependency-light: do not add a framework or package without a concrete need.

- `app.py` — entry point. Wires settings, `SecretManager`, `JsonRepository`, `SessionStore`, and SKU prices into a `SpaManagerApplication`, then serves. Version comes from `release.ini`.
- `spa_manager_app.py` (~2.2k lines) — config loading, the single `SpaManagerHandler` (all GET/POST logic, form validation, CSRF, auth), and helper functions that build HTML fragments (`_text_field`, `_detail_page`, etc.).
- `blueprints/` — `customers.py`, `hot_tubs.py`, `visits.py` are thin routers (`dispatch_get`/`dispatch_post`) that match paths and call `_serve_*`/`_save_*` methods on the shared handler. Real logic lives in the handler, not the blueprints. Properties have no blueprint file of their own.
- `spa_manager_storage.py` — `JsonRepository`: file-backed persistence, per-entity normalization/validation (`_normalize_*_record`, `DataValidationError`), enum-like `frozenset` constants for allowed values.
- `spa_manager_security.py` — `SecretManager` (Fernet encryption of sensitive fields, e.g. gate/lockbox codes), password hashing, `SessionStore`.
- `templates/` — HTML per feature (`customers/`, `hot_tubs/`, `visits/`, `components/`), plus `base.html`, `login.html`, `setup.html`, `dashboard.html`. `static/` holds vanilla JS/CSS.

### Template rendering

`_render_template` does `{{UPPER_SNAKE}}` string substitution. Values are HTML-escaped **unless** the key ends with a suffix in `TEMPLATE_HTML_KEYS` (pre-rendered trusted markup). Unresolved placeholders raise `ValueError`. Any new placeholder must be supplied or the page fails.

### Domain model

`Customer -> Property -> Hot Tub -> Visit`. Keep these as separate records (a hot tub can change ownership when a property sells). Visits keep timestamped history for readings, chemicals, and notes.

### Configuration

- `config.ini` (server/storage/security) can be overridden by env vars `SPA_MANAGER_HOST`, `_PORT`, `_DATA_DIRECTORY`, `_SESSION_MINUTES`.
- `SPA_MANAGER_DATA_KEY` is the Fernet key; if unset, a key is created at `<data_directory>/.secret-key`. See `example_data/example_env` and `example_data/spa_manager.service`.
- `sku.ini` holds service prices as `KEY=VALUE`; never hardcode prices in templates or logic.
- `release.ini` holds `version` and `last_push_date`, both required at startup.

## Conventions (from `.github/copilot-instructions.md`)

- Python 3, vanilla HTML/CSS/JS, `from __future__ import annotations`, explicit return type hints, Google-style docstrings on public items.
- `snake_case` / `SCREAMING_SNAKE_CASE` / `PascalCase`; leading underscore for private names; no single-letter variable names.
- Nesting ≤ 4 levels, guard clauses, no recursion, bounded loops, no `shell=True`.
- Never log or display gate/lockbox codes or secrets; never store payment card data locally.
- UI is phone-first for the visit workflow: large controls, minimal typing, prefill from the previous visit.
- Follow `.github/a11y.instructions.md` and `.github/html-css-style-color-guide.instructions.md` for UI changes.

## Workflow

Use a focused feature/fix branch and open a PR into `main`; do not commit normal changes directly to `main`.
