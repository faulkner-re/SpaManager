#!/usr/bin/env python3
"""
Customer feature blueprint and route registration.
"""

from __future__ import annotations
from collections.abc import Mapping

class CustomerBlueprint:
    """Route customer requests to the shared HTTP handler implementation."""

    template_directory = "customers"

    def dispatch_get(
        self,
        handler: object,
        path: str,
        query: Mapping[str, list[str]],
    ) -> bool:
        """Dispatch a customer GET request, returning whether it matched."""
        del query
        if path == "/customers":
            handler._serve_customer_list()
        elif path == "/customers/new":
            handler._serve_customer_form(None)
        elif path.startswith("/customers/") and path.endswith("/edit"):
            handler._serve_customer_form(path.split("/")[2])
        elif path.startswith("/customers/"):
            handler._serve_customer_detail(path.split("/")[2])
        else:
            return False
        return True

    def dispatch_post(
        self,
        handler: object,
        path: str,
        form: dict[str, list[str]],
    ) -> bool:
        """Dispatch a customer POST request, returning whether it matched."""
        if path in ("/customers/save", "/customers"):
            handler._save_customer(form)
        elif path.startswith("/customers/") and path.endswith("/delete"):
            handler._delete_record("customers", path.split("/")[2], "/customers", form, "customer")
        else:
            return False
        return True

CUSTOMER_BLUEPRINT = CustomerBlueprint()
