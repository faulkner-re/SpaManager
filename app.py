#!/usr/bin/env python3
"""Run the SpaManager web application."""

from __future__ import annotations

import os
import configparser
from pathlib import Path

from spa_manager_app import (
    SpaManagerApplication,
    load_settings,
    load_service_prices,
    make_server,
)
from spa_manager_security import SecretManager, SessionStore
from spa_manager_storage import JsonRepository


APP_ROOT = Path(__file__).resolve().parent
RELEASE_FILE = APP_ROOT / "release.ini"


def load_release_metadata() -> tuple[str, str]:
    """Load application version and last push date.

    Returns:
        Tuple containing the version and ISO-8601 last push date.
    """
    parser = configparser.ConfigParser()
    loaded_files = parser.read(RELEASE_FILE, encoding="utf-8")
    if not loaded_files:
        raise ValueError("release.ini is missing")
    version = parser.get("release", "version")
    last_push_date = parser.get("release", "last_push_date")
    if not version or not last_push_date:
        raise ValueError("release.ini must contain version and last_push_date")
    return version, last_push_date


def main() -> None:
    """Start the configured local web server."""
    version, last_push_date = load_release_metadata()
    settings = load_settings()
    settings.data_directory.mkdir(parents=True, exist_ok=True)
    secret_manager = SecretManager.create(
        settings.data_directory / ".secret-key",
        os.environ.get("SPA_MANAGER_DATA_KEY"),
    )
    repository = JsonRepository(settings.data_directory, secret_manager)
    session_store = SessionStore(settings.session_lifetime_seconds)
    service_prices = load_service_prices(settings.sku_file)
    application = SpaManagerApplication(
        settings=settings,
        repository=repository,
        session_store=session_store,
        service_prices=service_prices,
    )
    server = make_server(application)
    print(
        f"SpaManager {version} listening on http://{settings.host}:{settings.port}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nSpaManager stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
