#!/usr/bin/env python3
"""
Hot-tub feature blueprint and route registration.
"""

from __future__ import annotations
from collections.abc import Mapping

class HotTubBlueprint:
    """Route hot-tub requests to the shared HTTP handler implementation."""

    template_directory = "hot_tubs"

    def dispatch_get(
        self,
        handler: object,
        path: str,
        query: Mapping[str, list[str]],
    ) -> bool:
        """Dispatch a hot-tub GET request, returning whether it matched."""
        if path == "/hot-tubs":
            handler._serve_hot_tub_list(query)
        elif path == "/hot-tubs/new":
            handler._serve_hot_tub_form(None, query)
        elif path.startswith("/hot-tubs/") and path.endswith("/edit"):
            handler._serve_hot_tub_form(path.split("/")[2], query)
        elif path.startswith("/hot-tubs/"):
            handler._serve_hot_tub_detail(path.split("/")[2])
        else:
            return False
        return True

    def dispatch_post(
        self,
        handler: object,
        path: str,
        form: dict[str, list[str]],
    ) -> bool:
        """Dispatch a hot-tub POST request, returning whether it matched."""
        if path in ("/hot-tubs/save", "/hot-tubs"):
            handler._save_hot_tub(form)
        elif path.startswith("/hot-tubs/") and path.endswith("/delete"):
            handler._delete_record("hot_tubs", path.split("/")[2], "/hot-tubs", form, "hot tub")
        else:
            return False
        return True

HOT_TUB_BLUEPRINT = HotTubBlueprint()
