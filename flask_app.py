"""Deprecated compatibility import for the Flask application factory."""

from __future__ import annotations

import warnings

from app import create_app

warnings.warn(
    "flask_app is deprecated; import create_app from app instead.",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = ("create_app",)
