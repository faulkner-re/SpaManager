# SpaManager Copilot Instructions

## Project status and entry points

SpaManager is a working Python CRM for spa, hot tub, and water-fountain businesses. It uses the standard-library `http.server` (no web framework), JSON file storage, and server-side HTML templates. See `CLAUDE.md` for the architecture overview.

- `app.py` is the entry point; it wires settings, `SecretManager`, `JsonRepository`, `SessionStore`, and SKU prices into a `SpaManagerApplication`.
- `spa_manager_app.py` holds the single `SpaManagerHandler` (routing logic, validation, CSRF, auth) and HTML-fragment helpers.
- `blueprints/` contains thin routers for customers, hot tubs, and visits that delegate to handler methods.
- `spa_manager_storage.py` and `spa_manager_security.py` provide persistence/validation and encryption/password/session handling.
- `templates/` and `static/` hold the HTML templates and vanilla JS/CSS.

The product model is intentionally relational:

`Customer -> Property -> Hot Tub -> Visit`

Keep these records separate. A customer can have multiple properties, and a hot tub can change ownership when a property is sold. Visit records should retain timestamped readings, chemical notes, work notes, and task completion history.

`README.md` contains setup and run instructions. Do not describe planned features (such as the inventory module) as implemented.

## Build, test, and lint

Dependencies are listed in `requirements.txt` (currently only `cryptography`). There is no configured linter or formatter.

```bash
python -m pip install -r requirements.txt
python app.py                                 # run the server
python -m unittest discover tests             # run all tests
python -m unittest tests.test_spa_manager.JsonRepositoryTests.<test_name>   # single test
```

When adding tooling or dependencies, update the relevant documentation and `requirements.txt` in the same change.

## Configuration and pricing

- `config.ini` holds server, storage, and security settings; `SPA_MANAGER_*` environment variables override it. `release.ini` holds the version and last push date, both required at startup.
- `sku.ini` stores service prices as simple `KEY=VALUE` entries, including hourly, basic, premium, closing, and refill services.
- `example_data/example_env` and `example_data/spa_manager.service` are deployment examples.
- Keep secrets and environment-specific values out of tracked source. Gate and lockbox codes are sensitive: authentication and encryption are required before storing or displaying them.
- Payment card data must remain with Square or Stripe; do not implement local card storage.

## Implementation conventions

These conventions come from the existing repository AI guidance and should be preserved as the project grows:

- Prefer vanilla HTML5/CSS3/JavaScript for the UI and Python 3 for server-side code. Do not add a framework or dependency without a concrete need and an explicit dependency-manifest update.
- Prefer simplicity, maintainability, security, readability, production-quality code, and documented public APIs.
- Use `snake_case` for variables and functions, `SCREAMING_SNAKE_CASE` for constants, `PascalCase` for classes, and a leading underscore for private/internal names. Keep module constants in `SCREAMING_SNAKE_CASE`.
- Do not use arbitrary single-character variable names. An underscore-only name is reserved for intentionally ignored values, such as `for _ in range(...)` or `value, _ = pair`.
- Avoid unnecessary module-level mutable state and global application state. Favor composition over inheritance, pure functions where practical, and local variables over instance variables when possible. Declare variables close to first use.
- Use descriptive names, explicit return type hints, and explicit `None` handling; do not allow `None` to propagate silently.
- Keep nesting at four levels or fewer. Use early returns, guard clauses, and extracted helpers to keep control flow flat and traceable.
- Every loop must have a deterministic, verifiable upper bound unless it is a long-running service worker with explicit cancellation or timeout handling. Avoid `while True` without a guaranteed exit condition.
- Do not use recursion in production code. Prefer iteration; if recursion is unavoidable, enforce an explicit depth limit.
- Use async only when it materially improves I/O scalability, concurrency, or responsiveness.
- Validate user input, escape or sanitize rendered content, avoid `shell=True`, and log security-relevant events without secrets or credentials.

## Security and logging

- Never hardcode secrets. Use environment variables for secrets and environment-specific configuration.
- Prefer structured logging where practical. Include contextual identifiers and useful warnings/errors, but never log secrets, credentials, gate codes, or lockbox codes.

## Python documentation

- Public Python modules, functions, and classes require Google-style docstrings.
- Include a concise summary and, where applicable, `Args:`, `Returns:`, and `Raises:` sections. Include type information in the docstring when it is not clear from the function signature.

## UI and domain behavior

The visit workflow is the primary field workflow and should be phone-first: use large controls, minimize typing, and prefill from the previous visit where appropriate. Preserve a timestamped history of water readings and chemical changes because it supports service history and dispute resolution.

When implementing domain modules, retain the separation between customer, property, hot-tub, and visit data rather than flattening them into one record. Keep service pricing in `sku.ini` rather than hardcoding prices into templates or business logic.
