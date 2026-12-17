#!/usr/bin/env python3
"""
Run the SpaManager web application.
"""

from __future__ import annotations

import configparser
from pathlib import Path

from flask_app import create_app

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
    """Start the configured Flask development server."""
    version, _last_push_date = load_release_metadata()
    flask_app = create_app()
    settings = flask_app.config["SPA_MANAGER_APPLICATION"].settings
    print(
        f"SpaManager {version} listening on http://{settings.host}:{settings.port}",
        flush=True,
    )
    flask_app.run(
        host=settings.host,
        port=settings.port,
        debug=False,
    )

if __name__ == "__main__":
    main()
