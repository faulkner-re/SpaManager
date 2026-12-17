"""Deprecated compatibility imports for the pre-consolidation module layout."""

from __future__ import annotations

import warnings

from config import (
    ApplicationSettings,
    load_release_metadata,
    load_service_prices,
    load_settings,
)
from spa_manager_views import SpaManagerApplication, SpaManagerViews

warnings.warn(
    "spa_manager_app is deprecated; import from app, config, or "
    "spa_manager_views instead.",
    DeprecationWarning,
    stacklevel=2,
)


def __getattr__(name: str) -> object:
    """Delegate legacy helper imports to spa_manager_views."""
    from spa_manager_views import __dict__ as view_namespace

    try:
        return view_namespace[name]
    except KeyError as error:
        raise AttributeError(name) from error


def make_server(application: SpaManagerApplication) -> object:
    """Build a temporary Werkzeug server for legacy integration tests."""
    from werkzeug.serving import make_server as make_werkzeug_server

    from app import create_app

    return make_werkzeug_server(
        application.settings.host,
        application.settings.port,
        create_app(application),
        threaded=True,
    )


__all__ = (
    "ApplicationSettings",
    "SpaManagerApplication",
    "SpaManagerViews",
    "load_release_metadata",
    "load_service_prices",
    "load_settings",
    "make_server",
)
