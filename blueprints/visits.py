#!/usr/bin/env python3
"""
Visit feature blueprint and route registration.
"""

from __future__ import annotations
from collections.abc import Mapping

class VisitBlueprint:
    """Route visit requests to the shared HTTP handler implementation."""

    template_directory = "visits"

    def dispatch_get(
        self,
        handler: object,
        path: str,
        query: Mapping[str, list[str]],
    ) -> bool:
        """Dispatch a visit GET request, returning whether it matched."""
        if path == "/visits":
            handler._serve_visit_list(query)
        elif path == "/visits/new":
            handler._serve_visit_form(None, query)
        elif path.startswith("/visits/") and path.endswith("/edit"):
            handler._serve_visit_form(path.split("/")[2], query)
        elif path.startswith("/visits/"):
            handler._serve_visit_detail(path.split("/")[2])
        else:
            return False
        return True

    def dispatch_post(
        self,
        handler: object,
        path: str,
        form: dict[str, list[str]],
    ) -> bool:
        """Dispatch a visit POST request, returning whether it matched."""
        if path in ("/visits/save", "/visits"):
            handler._save_visit(form)
        elif path.startswith("/visits/") and path.endswith("/delete"):
            handler._delete_record("visits", path.split("/")[2], "/visits", form, "visit")
        else:
            return False
        return True

VISIT_BLUEPRINT = VisitBlueprint()
