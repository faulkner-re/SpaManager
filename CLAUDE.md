# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt     # runtime: Flask, waitress, cryptography
python app.py                                 # serves on config.ini host/port (default 127.0.0.1:5280)
python -m unittest discover tests             # all tests (stdlib unittest, no pytest)
python -m unittest tests.test_spa_manager.SqliteRepositoryTests.<test_name>   # single test
```

No linter or formatter is configured. `.github/copilot-instructions.md` is partly stale (it says `app.py` is an empty placeholder); the app is fully implemented.

## Architecture

Flask app with SQLite storage and Jinja2 templates. Keep dependencies minimal: do not add a framework or package without a concrete need.

- `app.py` — Flask application factory `create_app()` and the routes. Wires settings, `SecretManager`, `SqliteRepository`, `SessionStore`, and SKU prices into a `SpaManagerApplication`. Applies security headers and error pages. Version comes from `release.ini`.
- `spa_manager_views.py` — `SpaManagerViews`: one method per page or action (`_serve_*`, `_save_*`). Each method builds plain data (dicts, lists, strings, booleans) and sends it with `_send_template`, which calls `flask.render_template`. Display-name helpers (`_customer_display_name`, `_property_display_address`, etc.) return text and live here too. Validation helpers (`_is_valid_*`) and the previous-visit prefill also live here.
- `spa_manager_storage.py` — `SqliteRepository`: persistence in `<data_directory>/spa_manager.db` through stdlib `sqlite3`. One table per entity: each row is a JSON document plus generated, indexed link columns with foreign keys. Relationship checks and the write share one transaction (`_transaction`). Also holds per-entity normalization/validation (`_normalize_*_record`, `DataValidationError`), enum-like `frozenset` constants for allowed values.
- `spa_manager_migrate.py` — one-time copy of the old JSON record files into SQLite. `app.py` refuses to start while JSON records exist without a database (`has_unmigrated_json`).
- `spa_manager_backup.py` — stdlib-only script run as root by `spa_manager-backup.service`. Snapshots the database with SQLite's backup API; never `tar` the live file. Leaves out the encryption key.
- `spa_manager_csv.py` — command-line CSV export and import of everything except users. `COLUMNS` lists the fields: add new record fields there, or export only warns about them. Import is one transaction and never deletes.
- `spa_manager_security.py` — `SecretManager` (Fernet encryption of sensitive fields, e.g. gate/lockbox codes), password hashing, `SessionStore`, `LoginThrottle`, and the route decorators `login_required` / `protect_route`. Sessions and throttle state are in memory, so run one process.
- `templates/` — all HTML. `base.html` is the application layout (nav, `aria-current`, the notice, the `#validation-instructions` paragraph). Each page extends it and sets `{% block title %}` and `{% block content %}`. Pages live in `customers/`, `properties/`, `hot_tubs/`, `visits/`, `users/`, plus `dashboard.html`, `settings.html`, `error.html`, `delete_confirm.html`, `setup_complete.html`, and the standalone `login.html` and `setup.html`. `errors/` holds the HTTP error pages.
- `templates/components/` — shared macros. `forms.html` holds every form control (`text_field`, `phone_field`, `email_field`, `date_field`, `time_field`, `number_field`, `password_field`, `text_area`, `simple_checkbox`, `checkbox_with_note`, `select_options`, `csrf_field`, `delete_button`). Other files hold `detail.html`, `summary_card.html`, `visit_summary.html`, `customer_context_card.html`, and `empty_row.html`.
- `static/` holds vanilla JS (`app.js`) and `styles.css`.

### Template rendering

Templates are rendered with Jinja2 autoescaping through `flask.render_template`. Values from records are escaped with plain `{{ value }}`. Do not use `Markup`, `|safe`, or HTML strings built in Python. Every HTML response goes through `_send_template`. Form controls come from the macros in `templates/components/forms.html`, so the attributes (`required`, `aria-describedby`, `pattern`, `autocomplete`, `data-*`) stay consistent. The note length limit `NOTE_MAX_LENGTH` comes from `spa_manager_storage` and reaches templates as a Jinja global set in `app.py`. Styles belong in `static/styles.css`, not inline `style=` attributes, because the CSP is `style-src 'self'`.

### Roles

- Two roles, in `USER_ROLES`: `MANAGER` (persisted as `"admin"`, shown as "Manager") and `USER` ("User"). Routes are the security boundary.
- `SqliteRepository` rejects a bad role on write, not on read, so one bad user record cannot block every login. Such a user gets 403 until a manager repairs it.
- `/users` is manager only. Usernames are fixed after creation and unique ignoring case. Managers cannot delete themselves or change their own role.
- Change users only under `USER_WRITE_LOCK` in `spa_manager_views.py`. A password reset or delete ends that user's sessions.
- Never pass `password_hash` to a template; use `_user_summary`.
- `_send_template` sets `is_manager`. Wrap every link or button that leads to a manager route in `{% if is_manager %}`. Pages rendered without it (errors) count as not a manager. `detail_page` shows Edit only when given an edit path. `USER` keeps visit Add and Edit.

### Security rules

- `/setup` works only from loopback (`_refuse_remote_setup`). The reverse proxy must send `X-Forwarded-For`, or every visitor looks local.
- `reject_other_sites` in `app.py` blocks cross-site POSTs and logouts. Session forms still need the CSRF token.
- Requests are capped at `MAX_REQUEST_BYTES`; raise it before adding uploads.
- Call `_forbid_browser_storage` on any page that shows a gate or lockbox code.
- Log client addresses for failed logins, never usernames.

### Domain model

`Customer -> Property -> Equipment -> Visit`. Equipment is a hot tub, pool, or fountain (`EQUIPMENT_TYPES`). The UI says "Equipment", but the table, CSV file, routes, and link field keep their older names (`hot_tubs`, `/hot-tubs`, `hot_tub_id`). A record without `equipment_type` is a hot tub. Fields that do not fit a type are blanked in `_normalize_hot_tub_record` and hidden with `data-fits-types`. Keep these as separate records (equipment can change ownership when a property sells). Visits keep timestamped history for readings, chemicals, and notes.

Save visits from the UI with `save_visit`, not `update_record`: the first move to Completed also creates the next visit, in the same transaction. `_next_visit_date` counts from the scheduled date and always lands after today. `next_visit_id` on the completed visit prevents a second one. CSV import never schedules.

`assigned_to` on a visit holds a username, which never changes, so a closed visit still shows who did it after that user is deleted. Deleting a user clears it on open visits, in `delete_record`. Any signed-in user may assign visits. Get names from `list_usernames`, which a corrupt user record cannot break. CSV files leave it out.

### Configuration

- `config.ini` (server/storage/security) can be overridden by env vars `SPA_MANAGER_HOST`, `_PORT`, `_DATA_DIRECTORY`, `_SESSION_MINUTES`.
- `SPA_MANAGER_DATA_KEY` is the Fernet key; if unset, a key is created at `<data_directory>/.secret-key`. See `example_data/example_env` and `example_data/spa_manager.service`. Production steps are in `README.md`.
- The Settings backup toggle creates or removes `data/.backups-disabled`; `spa_manager-backup.service` checks it with `ConditionPathExists`. The app never calls `systemctl`.
- `sku.ini` holds service prices as `KEY=VALUE`; never hardcode prices in templates or logic.
- `release.ini` holds `version` and `last_push_date`, both required at startup.

## Conventions (from `.github/copilot-instructions.md`)

- Python 3, Flask + Jinja2 templates, vanilla JS/CSS, `from __future__ import annotations`, explicit return type hints, Google-style docstrings on public items.
- `snake_case` / `SCREAMING_SNAKE_CASE` / `PascalCase`; leading underscore for private names; no single-letter variable names.
- Nesting ≤ 4 levels, guard clauses, no recursion, bounded loops, no `shell=True`.
- Never log or display gate/lockbox codes or secrets; never store payment card data locally.
- UI is phone-first for the visit workflow: large controls, minimal typing, prefill from the previous visit.
- `static/app.js` uses `textContent` and DOM lookups only; never `innerHTML` or string-built selectors.
- Follow `.github/a11y.instructions.md` and `.github/html-css-style-color-guide.instructions.md` for UI changes.

## Workflow

Use a focused feature/fix branch and open a PR into `main`; do not commit normal changes directly to `main`.
