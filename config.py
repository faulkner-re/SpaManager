"""Validated application configuration and release metadata."""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

APP_ROOT = Path(__file__).resolve().parent
CONFIG_FILE = APP_ROOT / "config.ini"
RELEASE_FILE = APP_ROOT / "release.ini"
SKU_FILE = APP_ROOT / "sku.ini"


@dataclass(frozen=True)
class ApplicationSettings:
    """Validated runtime settings loaded from files and environment variables."""

    host: str
    port: int
    data_directory: Path
    session_lifetime_seconds: int
    sku_file: Path


def load_settings(
    config_file: Path = CONFIG_FILE,
    environment: Mapping[str, str] | None = None,
) -> ApplicationSettings:
    """Load and validate server, storage, and session settings.

    Args:
        config_file: INI file containing non-secret application defaults.
        environment: Optional environment mapping for tests and embedding.

    Returns:
        Validated application settings.

    Raises:
        ValueError: If a configured value is invalid.
    """
    if environment is None:
        environment = os.environ
    parser = configparser.ConfigParser()
    parser.read(config_file, encoding="utf-8")

    host = environment.get(
        "SPA_MANAGER_HOST",
        parser.get("server", "host", fallback="127.0.0.1"),
    ).strip()
    port_text = environment.get(
        "SPA_MANAGER_PORT",
        parser.get("server", "port", fallback="5280"),
    )
    data_directory_text = environment.get(
        "SPA_MANAGER_DATA_DIRECTORY",
        parser.get("storage", "data_directory", fallback="data"),
    )
    session_minutes_text = environment.get(
        "SPA_MANAGER_SESSION_MINUTES",
        parser.get("security", "session_minutes", fallback="480"),
    )

    if not host:
        raise ValueError("SPA_MANAGER_HOST must not be empty")
    try:
        port = int(port_text)
        session_minutes = int(session_minutes_text)
    except ValueError as error:
        raise ValueError(
            "SPA_MANAGER_PORT and SPA_MANAGER_SESSION_MINUTES must be integers"
        ) from error
    if port < 1 or port > 65535:
        raise ValueError("Server port must be between 1 and 65535")
    if session_minutes < 1:
        raise ValueError("Session lifetime must be positive")

    data_directory = Path(data_directory_text)
    if not data_directory.is_absolute():
        data_directory = APP_ROOT / data_directory
    return ApplicationSettings(
        host=host,
        port=port,
        data_directory=data_directory,
        session_lifetime_seconds=session_minutes * 60,
        sku_file=SKU_FILE,
    )


def load_release_metadata(
    release_file: Path = RELEASE_FILE,
) -> tuple[str, str]:
    """Load the application version and last push date.

    Args:
        release_file: INI file containing release metadata.

    Returns:
        A version and ISO-8601 last push date.

    Raises:
        ValueError: If the release file or required values are missing.
    """
    parser = configparser.ConfigParser()
    if not parser.read(release_file, encoding="utf-8"):
        raise ValueError("release.ini is missing")
    version = parser.get("release", "version", fallback="").strip()
    last_push_date = parser.get("release", "last_push_date", fallback="").strip()
    if not version or not last_push_date:
        raise ValueError("release.ini must contain version and last_push_date")
    return version, last_push_date


def load_service_prices(sku_file: Path = SKU_FILE) -> dict[str, str]:
    """Load service prices from simple KEY=VALUE entries."""
    prices: dict[str, str] = {}
    with sku_file.open("r", encoding="utf-8") as sku_stream:
        for line in sku_stream:
            stripped_line = line.strip()
            if not stripped_line or stripped_line.startswith("#"):
                continue
            if "=" not in stripped_line:
                raise ValueError(f"Invalid SKU line: {stripped_line}")
            key, value = stripped_line.split("=", 1)
            prices[key.strip()] = value.strip()
    return prices
