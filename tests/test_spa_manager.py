"""Focused tests for SpaManager storage and security."""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import tarfile
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from flask import abort
from jinja2 import Environment, FileSystemLoader
from werkzeug.serving import make_server as make_werkzeug_server

from app import MAX_REQUEST_BYTES, create_app, main
from config import (
    ApplicationSettings,
    load_settings,
    load_service_prices,
)
from spa_manager_backup import DATABASE_FILE as BACKUP_DATABASE_FILE, create_backup
from spa_manager_csv import _load_env_file, export_records, import_records
from spa_manager_migrate import migrate_json_records
from spa_manager_views import (
    SpaManagerApplication,
    _customer_context,
    _property_customer_name,
)
from spa_manager_security import (
    MANAGER,
    LOGIN_ATTEMPT_LIMIT,
    LOGIN_WINDOW_SECONDS,
    LoginThrottle,
    SecretManager,
    SessionStore,
    hash_password,
    login_required,
    protect_route,
    UNUSABLE_PASSWORD_HASH,
    USER,
    verify_password,
)
from spa_manager_storage import (
    BACKUPS_DISABLED_FILE,
    DATABASE_FILE,
    DataValidationError,
    SqliteRepository,
    _next_visit_date,
)


def make_server(application: SpaManagerApplication) -> object:
    """Build a Werkzeug server for HTTP integration tests."""
    return make_werkzeug_server(
        application.settings.host,
        application.settings.port,
        create_app(application),
        threaded=True,
    )


def _write_raw_record(
    data_directory: Path,
    entity_name: str,
    record_id: str,
    record_text: str,
) -> None:
    """Store record text directly, bypassing repository validation."""
    with closing(sqlite3.connect(data_directory / DATABASE_FILE)) as connection, connection:
        connection.execute(
            f"INSERT OR REPLACE INTO {entity_name} (id, record) VALUES (?, ?)",
            (record_id, record_text),
        )


TEMPLATES_DIRECTORY = Path(__file__).resolve().parents[1] / "templates"


def _render_macro(template_name: str, macro_name: str, *arguments: object) -> str:
    """Render one macro from a template with autoescaping, as the app does."""
    environment = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIRECTORY)),
        autoescape=True,
    )
    placeholders = ", ".join(f"arg{index}" for index in range(len(arguments)))
    template = environment.from_string(
        f"{{% from '{template_name}' import {macro_name} %}}"
        f"{{{{ {macro_name}({placeholders}) }}}}"
    )
    return template.render({f"arg{index}": value for index, value in enumerate(arguments)})


def _render_customer_card(context: dict[str, str]) -> str:
    """Render the read-only customer card used on hot-tub forms."""
    environment = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIRECTORY)),
        autoescape=True,
    )
    template = environment.from_string(
        "{% from 'components/customer_context_card.html' import customer_context_card %}"
        "{{ customer_context_card(card) }}"
    )
    return template.render(card=context)


class SqliteRepositoryTests(unittest.TestCase):
    """Test file-backed domain persistence."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_directory = Path(self.temporary_directory.name) / "data"
        self.secret_manager = SecretManager.create(
            self.data_directory / ".secret-key",
            Fernet.generate_key().decode("ascii"),
        )
        self.repository = SqliteRepository(
            self.data_directory,
            self.secret_manager,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_shared_form_controls_use_uniform_box_sizing(self) -> None:
        stylesheet = (
            Path(__file__).resolve().parent
            .parent
            / "static"
            / "styles.css"
        ).read_text(encoding="utf-8")

        self.assertIn("box-sizing: border-box;", stylesheet)
        self.assertIn("input,\nselect {\n  height: 44px;", stylesheet)
        self.assertIn("border: 1px solid var(--control-border);", stylesheet)
        self.assertIn("color: var(--placeholder);", stylesheet)
        self.assertNotIn(".visit-form input", stylesheet)

    def test_blueprint_pages_are_rendered_from_templates(self) -> None:
        repository_root = Path(__file__).resolve().parent.parent
        for feature in ("customers", "hot_tubs", "visits"):
            for page in ("list.html", "detail.html", "form.html"):
                self.assertTrue(
                    (repository_root / "templates" / feature / page).is_file()
                )
        app_source = (repository_root / "app.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("def create_app(", app_source)
        self.assertIn("@app.get(\"/customers\")", app_source)

    def test_customer_context_updates_are_live(self) -> None:
        context_card = _render_customer_card(
            _customer_context(
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                }
            )
        )

        self.assertIn('aria-live="polite"', context_card)
        self.assertIn('aria-atomic="true"', context_card)
        self.assertIn("data-customer-context-status", context_card)

    def test_identity_fields_use_autocomplete_tokens(self) -> None:
        customer_form = _render_macro(
            "components/forms.html",
            "text_field",
            "first_name",
            "First Name",
            "",
            True,
            "given-name",
        )
        property_form = _render_macro(
            "components/forms.html",
            "text_field",
            "street_address",
            "Street Address",
            "",
            True,
            "street-address",
        )

        self.assertIn('autocomplete="given-name"', customer_form)
        self.assertNotIn("aria-describedby", customer_form)
        self.assertIn('autocomplete="street-address"', property_form)

    def test_numeric_field_supports_light_placeholder_text(self) -> None:
        rendered_field = _render_macro(
            "components/forms.html",
            "number_field",
            "ph_value",
            "pH Value",
            "",
            "0",
            "14",
            "0.1",
            "Typical 7.2-7.6",
        )

        self.assertIn('placeholder="Typical 7.2-7.6"', rendered_field)
        self.assertIn('min="0"', rendered_field)
        self.assertIn('max="14"', rendered_field)
        self.assertIn('step="0.1"', rendered_field)

    def test_relational_records_and_visit_history(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {
                "first_name": "Alex",
                "last_name": "Customer",
                "phone": "555-0100",
            },
        )
        second_customer = self.repository.create_record(
            "customers",
            {
                "first_name": "Sam",
                "last_name": "Customer",
                "phone": "555-0101",
            },
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
                "access_code": "Gate-123",
            },
        )
        hot_tub = self.repository.create_record(
            "hot_tubs",
            {
                "property_id": prop["id"],
                "make": "Example",
                "model": "Seven",
            },
        )
        visit = self.repository.create_record(
            "visits",
            {
                "customer_id": customer["id"],
                "property_id": prop["id"],
                "hot_tub_id": hot_tub["id"],
                "date": "2026-12-12",
                "timestamp": "2026-12-12T13:00:00+00:00",
                "service_sku": "BASIC_SERVICE",
                "billable_value": 75.0,
                "ph_value": "7.4",
                "free_chlorine": "3.0",
                "total_chlorine": "3.2",
                "total_alkalinity": "80",
                "water_temperature": "102.5",
                "calcium_hardness": "250",
                "work_notes": "Cleaned filter",
                "task_checklist": "Skim surface",
            },
        )

        self.repository.update_record(
            "properties",
            str(prop["id"]),
            {
                "customer_id": second_customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
            },
        )

        loaded_visit = self.repository.get_record("visits", str(visit["id"]))
        loaded_property = self.repository.get_record("properties", str(prop["id"]))
        self.assertIsNotNone(loaded_visit)
        self.assertIsNotNone(loaded_property)
        self.assertEqual(str(visit["customer_id"]), str(customer["id"]))
        self.assertEqual(str(loaded_visit["customer_id"]), str(customer["id"]))
        self.assertEqual(str(loaded_property["customer_id"]), str(second_customer["id"]))
        self.assertEqual(loaded_property["access_code"], "Gate-123")
        self.assertEqual(loaded_visit["service_sku"], "BASIC_SERVICE")
        self.assertEqual(loaded_visit["billable_value"], 75.0)
        self.assertEqual(loaded_visit["free_chlorine"], "3.0")
        self.assertEqual(loaded_visit["total_chlorine"], "3.2")
        self.assertEqual(loaded_visit["total_alkalinity"], "80")
        self.assertEqual(loaded_visit["water_temperature"], "102.5")
        self.assertEqual(loaded_visit["calcium_hardness"], "250")

    def test_sensitive_property_fields_are_encrypted_in_database(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
                "access_code": "Gate-123 / Lock-456",
            },
        )
        database_path = self.data_directory / DATABASE_FILE
        with closing(sqlite3.connect(database_path)) as connection:
            row = connection.execute(
                "SELECT record FROM properties WHERE id = ?", (prop["id"],)
            ).fetchone()
        raw_record = json.loads(row[0])

        self.assertNotIn(b"Gate-123 / Lock-456", database_path.read_bytes())
        self.assertTrue(raw_record["access_code"].startswith("encrypted:v1:"))

        loaded = self.repository.get_record("properties", str(prop["id"]))
        self.assertEqual(loaded["access_code"], "Gate-123 / Lock-456")

    def test_property_checklist_fields_store_flags_and_notes(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
                "pets": True,
                "pets_note": "Two small dogs",
                "water_access": True,
                "water_access_note": "Spigot behind house",
                "power_access": False,
                "power_access_note": "",
            },
        )

        loaded = self.repository.get_record("properties", str(prop["id"]))
        self.assertTrue(loaded["pets"])
        self.assertEqual(loaded["pets_note"], "Two small dogs")
        self.assertTrue(loaded["water_access"])
        self.assertEqual(loaded["water_access_note"], "Spigot behind house")
        self.assertFalse(loaded["power_access"])
        self.assertEqual(loaded["power_access_note"], "")

    def test_hot_tub_customer_context_card(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {
                "first_name": "Alex",
                "last_name": "Customer",
                "phone": "(555) 010-1000",
                "email": "alex@example.com",
                "preferred_contact_method": "Text",
                "lead_status": "Active Customer",
                "billing_preference": "ACH",
            },
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
            },
        )

        self.assertEqual(
            _property_customer_name(self.repository, prop),
            "Alex Customer",
        )
        context_card = _render_customer_card(_customer_context(customer))
        self.assertIn("Customer Information", context_card)
        self.assertIn("Alex Customer", context_card)
        self.assertIn("(555) 010-1000", context_card)
        self.assertIn("alex@example.com", context_card)
        self.assertIn("Active Customer", context_card)
        self.assertIn("ACH", context_card)
        self.assertNotIn("<input", context_card)

    def test_property_address_fields(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "site_nickname": "The Back Yard",
                "street_address": "123 Water Way",
                "street_address_2": "Suite 4",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027-1234",
            },
        )
        loaded = self.repository.get_record("properties", str(prop["id"]))
        self.assertEqual(loaded["street_address"], "123 Water Way")
        self.assertEqual(loaded["site_nickname"], "The Back Yard")
        self.assertEqual(loaded["street_address_2"], "Suite 4")
        self.assertEqual(loaded["city"], "Issaquah")
        self.assertEqual(loaded["state"], "WA")
        self.assertEqual(loaded["zip_code"], "98027-1234")

        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "properties",
                {
                    "customer_id": customer["id"],
                    "street_address": "123 Water Way",
                    "city": "Issaquah",
                    "state": "WA",
                    "zip_code": "invalid",
                },
            )


    def test_malformed_json_is_reported(self) -> None:
        _write_raw_record(self.data_directory, "customers", "broken", "{broken")
        with self.assertRaises(DataValidationError):
            self.repository.list_records("customers")

    def _create_property(self) -> tuple[dict[str, object], dict[str, object]]:
        customer = self.repository.create_record(
            "customers", {"first_name": "Alex", "last_name": "Customer"}
        )
        prop = self.repository.create_record(
            "properties",
            {"customer_id": customer["id"], "street_address": "1 Main", "city": "Town"},
        )
        return customer, prop

    def test_records_survive_reopening_the_database(self) -> None:
        customer, prop = self._create_property()

        reopened = SqliteRepository(self.data_directory, self.secret_manager)

        self.assertEqual(
            reopened.get_record("customers", str(customer["id"])),
            self.repository.get_record("customers", str(customer["id"])),
        )
        self.assertEqual(len(reopened.list_records("properties")), 1)
        self.assertEqual(reopened.list_records("properties")[0]["id"], prop["id"])

    def test_failed_write_leaves_the_database_unchanged(self) -> None:
        customer, _prop = self._create_property()
        customer_id = str(customer["id"])
        before = self.repository.get_record("customers", customer_id)

        with self.assertRaises(DataValidationError):
            self.repository.update_record(
                "customers", customer_id, {"first_name": "Sam", "phone": "bad"}
            )
        with self.assertRaises(RuntimeError):
            with self.repository._transaction() as connection:
                connection.execute("DELETE FROM properties")
                raise RuntimeError("interrupted")

        self.assertEqual(self.repository.get_record("customers", customer_id), before)
        self.assertEqual(len(self.repository.list_records("properties")), 1)

    def test_links_to_missing_or_used_records_are_refused(self) -> None:
        customer, prop = self._create_property()

        with self.assertRaises(DataValidationError):
            self.repository.create_record("hot_tubs", {"property_id": "missing"})
        with self.assertRaises(DataValidationError):
            self.repository.delete_record("customers", str(customer["id"]))
        # The database refuses too, without help from the Python checks.
        for statement in (
            "DELETE FROM customers",
            "UPDATE properties SET record = json_set(record, '$.customer_id', 'missing')",
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    with self.repository._transaction() as connection:
                        connection.execute(statement)
        self.assertEqual(
            self.repository.get_record("properties", str(prop["id"]))["customer_id"],
            customer["id"],
        )

    def test_concurrent_updates_keep_every_change(self) -> None:
        customer, _prop = self._create_property()
        customer_id = str(customer["id"])
        changes = [{f"field_{number}": number} for number in range(8)]
        threads = [
            threading.Thread(
                target=self.repository.update_record,
                args=("customers", customer_id, change),
            )
            for change in changes
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        loaded = self.repository.get_record("customers", customer_id)
        for change in changes:
            self.assertLessEqual(change.items(), loaded.items())

    def test_link_and_username_lookups_use_indexes(self) -> None:
        with closing(sqlite3.connect(self.data_directory / DATABASE_FILE)) as connection:
            for table, column in (
                ("properties", "customer_id"),
                ("hot_tubs", "property_id"),
                ("visits", "customer_id"),
                ("visits", "property_id"),
                ("visits", "hot_tub_id"),
                ("users", "username"),
            ):
                with self.subTest(table=table, column=column):
                    plan = connection.execute(
                        f"EXPLAIN QUERY PLAN SELECT 1 FROM {table} WHERE {column} = 'x'"
                    ).fetchone()
                    self.assertIn(f"{table}_{column}", plan[-1])

    def test_note_fields_reject_more_than_512_characters(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {
                "first_name": "Alex",
                "last_name": "Customer",
                "notes": "x" * 512,
            },
        )
        self.assertEqual(len(customer["notes"]), 512)

        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "notes": "x" * 513,
                },
            )

        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "notes": "y" * 512,
            },
        )
        self.assertEqual(len(prop["notes"]), 512)

        hot_tub = self.repository.create_record(
            "hot_tubs",
            {
                "property_id": prop["id"],
                "notes": "z" * 512,
            },
        )
        self.assertEqual(len(hot_tub["notes"]), 512)

    def test_customer_field_validation(self) -> None:
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {"first_name": "Alex", "last_name": "", "phone": "555-0100"},
            )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "phone": "not-a-phone",
                },
            )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "email": "invalid-email",
                },
            )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "referral_source": "Unknown",
                },
            )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "billing_preference": "Card",
                },
            )

        customer = self.repository.create_record(
            "customers",
            {
                "first_name": "Alex",
                "last_name": "Customer",
                "phone": "(555) 010-1000",
                "email": "alex@example.com",
                "referral_source": "Facebook",
                "billing_preference": "ACH",
                "preferred_contact_method": "Email",
                "start_date": "2026-12-12",
            },
        )
        self.assertEqual(customer["first_name"], "Alex")
        self.assertEqual(customer["last_name"], "Customer")
        self.assertEqual(customer["billing_preference"], "ACH")
        self.assertEqual(customer["preferred_contact_method"], "Email")

        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "preferred_contact_method": "Fax",
                },
            )

    def test_preferred_contact_method_defaults_to_text(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        self.assertEqual(customer["preferred_contact_method"], "Text")

    def test_property_visit_frequency_validation(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "properties",
                {
                    "customer_id": customer["id"],
                    "street_address": "123 Water Way",
                    "city": "Issaquah",
                    "visit_frequency": "Daily",
                },
            )

        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "visit_frequency": "Bi-Weekly",
            },
        )
        self.assertEqual(prop["visit_frequency"], "Bi-Weekly")

    def test_hot_tub_cover_dimensions_validation(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
            },
        )

        hot_tub = self.repository.create_record(
            "hot_tubs",
            {
                "property_id": prop["id"],
                "tub_nickname": "Main Spa",
                "cover_width_inches": "84",
                "cover_height_inches": "84",
                "cover_depth_inches": "34.5",
            },
        )
        loaded = self.repository.get_record("hot_tubs", str(hot_tub["id"]))
        self.assertEqual(loaded["cover_width_inches"], "84")
        self.assertEqual(loaded["tub_nickname"], "Main Spa")
        self.assertEqual(loaded["cover_height_inches"], "84")
        self.assertEqual(loaded["cover_depth_inches"], "34.5")

        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "hot_tubs",
                {
                    "property_id": prop["id"],
                    "cover_width_inches": "-1",
                },
            )

    def test_hot_tub_sanitizer_types_validation(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
            },
        )
        hot_tub = self.repository.create_record(
            "hot_tubs",
            {
                "property_id": prop["id"],
                "primary_sanitizer_type": "Chlorine",
                "secondary_sanitizers": ["UV-C Light", "Mineral System"],
            },
        )
        loaded = self.repository.get_record("hot_tubs", str(hot_tub["id"]))
        self.assertEqual(loaded["primary_sanitizer_type"], "Chlorine")
        self.assertEqual(
            loaded["secondary_sanitizers"],
            ["UV-C Light", "Mineral System"],
        )

        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "hot_tubs",
                {
                    "property_id": prop["id"],
                    "primary_sanitizer_type": "Other",
                },
            )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "hot_tubs",
                {
                    "property_id": prop["id"],
                    "secondary_sanitizers": ["Unknown"],
                },
            )


    def test_customer_lead_status_validation(self) -> None:
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "lead_status": "Unknown",
                },
            )

        customer = self.repository.create_record(
            "customers",
            {
                "first_name": "Alex",
                "last_name": "Customer",
                "lead_status": "Active Customer",
            },
        )
        self.assertEqual(customer["lead_status"], "Active Customer")


    def test_visit_date_and_time_validation(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "site_nickname": "Backyard Spa",
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
                "visit_frequency": "Bi-Weekly",
            },
        )
        hot_tub = self.repository.create_record(
            "hot_tubs",
            {
                "property_id": prop["id"],
                "make": "Example",
            },
        )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "visits",
                {
                    "customer_id": customer["id"],
                    "property_id": prop["id"],
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "25:00",
                    "ph_value": "14.5",
                },
            )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "visits",
                {
                    "customer_id": customer["id"],
                    "property_id": prop["id"],
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "12:00",
                    "ph_value": "14.5",
                },
            )

        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "visits",
                {
                    "customer_id": customer["id"],
                    "property_id": prop["id"],
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "12:00",
                    "free_chlorine": "-1",
                },
            )
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "visits",
                {
                    "customer_id": customer["id"],
                    "property_id": prop["id"],
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "12:00",
                    "water_temperature": "221",
                },
            )

    def test_delete_blocked_by_child_record(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
            },
        )
        with self.assertRaises(DataValidationError):
            self.repository.delete_record("customers", str(customer["id"]))
        self.repository.delete_record("properties", str(prop["id"]))
        self.assertIsNone(
            self.repository.get_record("properties", str(prop["id"]))
        )

    def test_user_role_is_required_and_known_on_write(self) -> None:
        user = {"username": "staff", "password_hash": hash_password("test-password")}
        for bad_role in ({}, {"role": ""}, {"role": "owner"}, {"role": ["admin"]}):
            with self.subTest(bad_role=bad_role):
                with self.assertRaises(DataValidationError):
                    self.repository.create_record("users", {**user, **bad_role})
        self.assertFalse(self.repository.has_users())

    def test_password_hash_round_trip(self) -> None:
        password_hash = hash_password("test-password")
        self.assertTrue(verify_password("test-password", password_hash))
        self.assertFalse(verify_password("wrong-password", password_hash))
        self.assertNotIn("test-password", password_hash)

    def test_service_prices_load_from_sku_file(self) -> None:
        sku_file = Path(__file__).resolve().parents[1] / "sku.ini"
        prices = load_service_prices(sku_file)
        self.assertEqual(prices["HOURLY_SERVICE"], "85")
        self.assertEqual(prices["BASIC_SERVICE"], "120")

    def test_visit_service_fields_are_validated(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "zip_code": "98027",
            },
        )
        hot_tub = self.repository.create_record(
            "hot_tubs",
            {"property_id": prop["id"], "make": "Example"},
        )
        visit = self.repository.create_record(
            "visits",
            {
                "customer_id": customer["id"],
                "property_id": prop["id"],
                "hot_tub_id": hot_tub["id"],
                "date": "2026-12-12",
                "service_sku": "PREMIUM_SERVICE",
                "billable_value": 125.0,
            },
        )
        self.assertEqual(visit["service_sku"], "PREMIUM_SERVICE")
        self.assertEqual(visit["billable_value"], 125.0)

        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "visits",
                {
                    "customer_id": customer["id"],
                    "property_id": prop["id"],
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "service_sku": "PREMIUM_SERVICE",
                    "billable_value": -1,
                },
            )

    def test_spa_manager_environment_names(self) -> None:
        environment_names = (
            "SPA_MANAGER_HOST",
            "SPA_MANAGER_PORT",
            "SPA_MANAGER_DATA_DIRECTORY",
            "SPA_MANAGER_SESSION_MINUTES",
        )
        previous_environment = {
            name: os.environ.get(name)
            for name in environment_names
        }
        try:
            os.environ["SPA_MANAGER_HOST"] = "127.0.0.2"
            os.environ["SPA_MANAGER_PORT"] = "8090"
            os.environ["SPA_MANAGER_DATA_DIRECTORY"] = "test-data"
            os.environ["SPA_MANAGER_SESSION_MINUTES"] = "30"
            settings = load_settings()
            self.assertEqual(settings.host, "127.0.0.2")
            self.assertEqual(settings.port, 8090)
            self.assertEqual(settings.session_lifetime_seconds, 1800)
            self.assertTrue(settings.data_directory.name == "test-data")
        finally:
            for name, previous_value in previous_environment.items():
                if previous_value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = previous_value


class HttpApplicationTests(unittest.TestCase):
    """Test the unauthenticated setup and authenticated smoke route."""

    def test_setup_login_and_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_directory = Path(temporary_directory) / "data"
            secret_manager = SecretManager.create(
                data_directory / ".secret-key",
                Fernet.generate_key().decode("ascii"),
            )
            repository = SqliteRepository(data_directory, secret_manager)
            session_store = SessionStore(60)
            settings = ApplicationSettings(
                host="127.0.0.1",
                port=0,
                data_directory=data_directory,
                session_lifetime_seconds=60,
                sku_file=Path(__file__).resolve().parents[1] / "sku.ini",
            )
            application = SpaManagerApplication(
                settings=settings,
                repository=repository,
                session_store=session_store,
                service_prices=load_service_prices(settings.sku_file),
            )
            server = make_server(application)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = int(server.server_address[1])

            import http.client
            import urllib.parse

            unauthenticated_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            unauthenticated_connection.request("GET", "/settings")
            unauthenticated_response = unauthenticated_connection.getresponse()
            unauthenticated_response.read()
            unauthenticated_location = unauthenticated_response.getheader("Location")
            unauthenticated_connection.close()
            self.assertEqual(unauthenticated_response.status, 303)
            self.assertEqual(unauthenticated_location, "/login")

            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            setup_body = urllib.parse.urlencode(
                {
                    "username": "admin",
                    "password": "test-password",
                    "confirmation": "test-password",
                }
            ).encode("ascii")
            connection.request(
                "POST",
                "/setup",
                body=setup_body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            response = connection.getresponse()
            set_cookie = response.getheader("Set-Cookie")
            response.read()
            self.assertEqual(response.status, 303)
            self.assertTrue(set_cookie)
            session_cookie = set_cookie.split(";", 1)[0]

            settings_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            settings_connection.request(
                "GET",
                "/settings",
                headers={"Cookie": session_cookie},
            )
            settings_response = settings_connection.getresponse()
            settings_body = settings_response.read().decode("utf-8")
            settings_connection.close()
            self.assertEqual(settings_response.status, 200)
            self.assertIn("config.ini", settings_body)
            self.assertIn("<h3>server</h3>", settings_body)
            self.assertIn(">host</td>", settings_body)
            self.assertIn(">127.0.0.1</td>", settings_body)
            self.assertIn(">session_minutes</td>", settings_body)
            self.assertIn("sku.ini", settings_body)
            self.assertIn(">HOURLY_SERVICE</td>", settings_body)
            self.assertIn(">BASIC_SERVICE</td>", settings_body)
            self.assertIn(">120</td>", settings_body)

            connection.close()
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request(
                "GET",
                "/dashboard",
                headers={"Cookie": session_cookie},
            )
            response = connection.getresponse()
            dashboard_body = response.read().decode("utf-8")
            connection.close()

            customer = repository.create_record(
                "customers",
                {
                    "first_name": "Alex",
                    "last_name": "Customer",
                    "phone": "(555) 010-1000",
                },
            )
            prop = repository.create_record(
                "properties",
                {
                    "customer_id": customer["id"],
                    "street_address": "123 Water Way",
                    "city": "Issaquah",
                    "state": "WA",
                    "zip_code": "98027",
                    "visit_frequency": "Bi-Weekly",
                },
            )
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request(
                "GET",
                "/properties",
                headers={"Cookie": session_cookie},
            )
            properties_response = connection.getresponse()
            properties_body = properties_response.read().decode("utf-8")
            connection.close()
            self.assertEqual(properties_response.status, 200)
            self.assertIn('<th scope="col">Visit Frequency</th>', properties_body)
            self.assertIn(">Bi-Weekly</td>", properties_body)
            hot_tub = repository.create_record(
                "hot_tubs",
                {
                    "property_id": prop["id"],
                    "make": "Example",
                    "model": "Seven",
                    "serial_number": "SN-123",
                    "cover_width_inches": "84",
                    "cover_height_inches": "84",
                    "cover_depth_inches": "34.5",
                },
            )

            visit_form_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            visit_form_connection.request(
                "GET",
                f"/visits/new?hot_tub_id={hot_tub['id']}",
                headers={"Cookie": session_cookie},
            )
            visit_form_response = visit_form_connection.getresponse()
            visit_form_body = visit_form_response.read().decode("utf-8")
            visit_form_connection.close()
            self.assertEqual(visit_form_response.status, 200)
            self.assertIn('name="service_sku"', visit_form_body)
            self.assertIn('value="BASIC_SERVICE"', visit_form_body)
            self.assertIn("Basic Service", visit_form_body)
            self.assertIn('name="work_notes"', visit_form_body)
            self.assertNotIn('name="task_checklist"', visit_form_body)

            csrf_marker = 'name="csrf_token" value="'
            csrf_start = visit_form_body.index(csrf_marker) + len(csrf_marker)
            csrf_end = visit_form_body.index('"', csrf_start)
            csrf_token = visit_form_body[csrf_start:csrf_end]
            invalid_visit_body = urllib.parse.urlencode(
                {
                    "csrf_token": csrf_token,
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "09:30",
                    "status": "Completed",
                    "service_sku": "UNKNOWN_SERVICE",
                }
            ).encode("ascii")
            invalid_visit_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            invalid_visit_connection.request(
                "POST",
                "/visits/save",
                body=invalid_visit_body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": session_cookie,
                },
            )
            invalid_visit_response = invalid_visit_connection.getresponse()
            invalid_visit_error = invalid_visit_response.read().decode("utf-8")
            invalid_visit_connection.close()
            self.assertIn("Select a valid service/SKU.", invalid_visit_error)

            valid_visit_body = urllib.parse.urlencode(
                {
                    "csrf_token": csrf_token,
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "09:30",
                    "status": "Completed",
                    "service_sku": "BASIC_SERVICE",
                }
            ).encode("ascii")
            valid_visit_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            valid_visit_connection.request(
                "POST",
                "/visits/save",
                body=valid_visit_body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": session_cookie,
                },
            )
            valid_visit_response = valid_visit_connection.getresponse()
            valid_visit_response.read()
            valid_visit_connection.close()
            self.assertEqual(valid_visit_response.status, 303)
            saved_visits = [
                saved_visit
                for saved_visit in repository.list_records("visits")
                if str(saved_visit.get("hot_tub_id")) == str(hot_tub["id"])
                and str(saved_visit.get("service_sku")) == "BASIC_SERVICE"
                # Completing a Bi-Weekly visit also schedules the next one.
                and str(saved_visit.get("status")) == "Completed"
            ]
            self.assertEqual(len(saved_visits), 1)
            self.assertEqual(saved_visits[0]["billable_value"], 120.0)
            repository.update_record(
                "visits",
                str(saved_visits[0]["id"]),
                {
                    "task_checklist": "Skim surface",
                },
            )
            edit_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            edit_connection.request(
                "GET",
                f"/visits/{saved_visits[0]['id']}/edit",
                headers={"Cookie": session_cookie},
            )
            edit_response = edit_connection.getresponse()
            edit_body = edit_response.read().decode("utf-8")
            edit_connection.close()
            self.assertEqual(edit_response.status, 200)
            self.assertNotIn('name="task_checklist"', edit_body)
            self.assertIn('name="work_notes"', edit_body)
            edit_visit_body = urllib.parse.urlencode(
                {
                    "csrf_token": csrf_token,
                    "id": saved_visits[0]["id"],
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "09:30",
                    "status": "Completed",
                    "service_sku": "BASIC_SERVICE",
                    "work_notes": "Updated work note",
                }
            ).encode("ascii")
            edit_save_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            edit_save_connection.request(
                "POST",
                "/visits/save",
                body=edit_visit_body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": session_cookie,
                },
            )
            edit_save_response = edit_save_connection.getresponse()
            edit_save_response.read()
            edit_save_connection.close()
            self.assertEqual(edit_save_response.status, 303)
            edited_visit = repository.get_record(
                "visits",
                str(saved_visits[0]["id"]),
            )
            self.assertEqual(edited_visit["task_checklist"], "Skim surface")
            self.assertEqual(edited_visit["work_notes"], "Updated work note")
            detail_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            detail_connection.request(
                "GET",
                f"/visits/{saved_visits[0]['id']}",
                headers={"Cookie": session_cookie},
            )
            service_detail_response = detail_connection.getresponse()
            service_detail_body = service_detail_response.read().decode("utf-8")
            detail_connection.close()
            self.assertEqual(service_detail_response.status, 200)
            self.assertIn("Basic Service", service_detail_body)
            self.assertIn("$120.00", service_detail_body)
            self.assertNotIn("Water Readings", service_detail_body)
            self.assertNotIn("Chemical Notes", service_detail_body)
            self.assertIn("pH Value", service_detail_body)
            self.assertIn("Free Chlorine (FC)", service_detail_body)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request(
                "GET",
                "/hot-tubs",
                headers={"Cookie": session_cookie},
            )
            hot_tubs_response = connection.getresponse()
            hot_tubs_body = hot_tubs_response.read().decode("utf-8")
            connection.close()
            self.assertEqual(hot_tubs_response.status, 200)
            self.assertIn('<th scope="col">Visit Frequency</th>', hot_tubs_body)
            self.assertIn(">Bi-Weekly</td>", hot_tubs_body)
            self.assertNotIn("<th>Serial</th>", hot_tubs_body)
            visit = repository.create_record(
                "visits",
                {
                    "customer_id": customer["id"],
                    "property_id": prop["id"],
                    "hot_tub_id": hot_tub["id"],
                    "date": "2026-12-12",
                    "time": "09:30",
                    "status": "Completed",
                },
            )

            detail_routes = (
                (
                    f"/customers/{customer['id']}",
                    "Customer Details",
                    "customers-blueprint",
                ),
                (f"/properties/{prop['id']}", "Property Details", None),
                (
                    f"/hot-tubs/{hot_tub['id']}",
                    "Hot Tub Details",
                    "hot-tubs-blueprint",
                ),
                (f"/visits/{visit['id']}", "Visit Details", "visits-blueprint"),
            )
            for detail_route, expected_title, expected_blueprint in detail_routes:
                detail_connection = http.client.HTTPConnection(
                    "127.0.0.1",
                    port,
                    timeout=5,
                )
                detail_connection.request(
                    "GET",
                    detail_route,
                    headers={"Cookie": session_cookie},
                )
                detail_response = detail_connection.getresponse()
                detail_body = detail_response.read().decode("utf-8")
                detail_connection.close()
                self.assertEqual(detail_response.status, 200)
                self.assertIn(expected_title, detail_body)
                if expected_blueprint:
                    self.assertIn(expected_blueprint, detail_body)
                if detail_route == f"/hot-tubs/{hot_tub['id']}":
                    self.assertIn("<dt>Cover Measurements</dt>", detail_body)
                    self.assertNotIn("<dt>Cover Width (inches)</dt>", detail_body)
                if detail_route == f"/properties/{prop['id']}":
                    self.assertLess(
                        detail_body.index("Site Nickname"),
                        detail_body.index("Visit Frequency"),
                    )
                    self.assertLess(
                        detail_body.index("Visit Frequency"),
                        detail_body.index("Street Address"),
                    )
                    for label in ("Pets", "Parking", "Water Access", "Power Access"):
                        self.assertNotIn(f"<dt>{label}</dt>", detail_body)

            form_connection = http.client.HTTPConnection(
                "127.0.0.1",
                port,
                timeout=5,
            )
            form_connection.request(
                "GET",
                f"/hot-tubs/{hot_tub['id']}/edit",
                headers={"Cookie": session_cookie},
            )
            form_response = form_connection.getresponse()
            form_body = form_response.read().decode("utf-8")
            form_connection.close()
            self.assertEqual(form_response.status, 200)
            self.assertIn(
                '<fieldset class="cover-dimensions" data-fits-types="Hot Tub|Pool">',
                form_body,
            )
            self.assertIn('name="cover_width_inches"', form_body)
            self.assertIn('name="cover_height_inches"', form_body)
            self.assertIn('name="cover_depth_inches"', form_body)

            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

            self.assertEqual(response.status, 200)
            self.assertIn("Welcome, admin", dashboard_body)
            self.assertIn("Customers", dashboard_body)


class AccessibilityHttpTests(unittest.TestCase):
    """Test skip links, navigation state, table markup, notices, and delete confirmation."""

    def setUp(self) -> None:
        import http.client
        import urllib.parse

        self.http_client = http.client
        self.url_parser = urllib.parse
        self.temporary_directory = tempfile.TemporaryDirectory()
        data_directory = Path(self.temporary_directory.name) / "data"
        secret_manager = SecretManager.create(
            data_directory / ".secret-key",
            Fernet.generate_key().decode("ascii"),
        )
        self.repository = SqliteRepository(data_directory, secret_manager)
        self.session_store = SessionStore(60)
        settings = ApplicationSettings(
            host="127.0.0.1",
            port=0,
            data_directory=data_directory,
            session_lifetime_seconds=60,
            sku_file=Path(__file__).resolve().parents[1] / "sku.ini",
        )
        self.application = SpaManagerApplication(
            settings=settings,
            repository=self.repository,
            session_store=self.session_store,
            service_prices=load_service_prices(settings.sku_file),
        )
        self.server = make_server(self.application)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = int(self.server.server_address[1])
        self.session_cookie = self._create_session_cookie()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temporary_directory.cleanup()

    def _create_session_cookie(self) -> str:
        form = {
            "username": "admin",
            "password": "test-password",
            "confirmation": "test-password",
        }
        status, _, _, set_cookie = self._request("POST", "/setup", form, cookie="")
        self.assertEqual(status, 303)
        self.assertTrue(set_cookie)
        return set_cookie.split(";", 1)[0]

    def _csrf_token(self) -> str:
        token = self.session_cookie.partition("=")[2]
        return self.session_store.get(token).csrf_token

    def _request(
        self,
        method: str,
        path: str,
        form: dict[str, str] | None = None,
        cookie: str | None = None,
    ) -> tuple[int, str | None, str, str | None]:
        """Send a request and return status, Location, body, and Set-Cookie."""
        connection = self.http_client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Cookie": self.session_cookie if cookie is None else cookie}
        body = None
        if form is not None:
            body = self.url_parser.urlencode(form).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        response_body = response.read().decode("utf-8")
        result = (
            response.status,
            response.getheader("Location"),
            response_body,
            response.getheader("Set-Cookie"),
        )
        connection.close()
        return result

    def test_record_values_are_escaped_by_jinja(self) -> None:
        self.repository.create_record(
            "customers",
            {
                "first_name": '<script>alert("x")</script>',
                "last_name": "Customer",
                "phone": "555-0100",
                "lead_status": "Active Customer",
            },
        )

        _, _, body, _ = self._request("GET", "/customers")

        self.assertIn("&lt;script&gt;alert(", body)
        self.assertNotIn("<script>alert", body)

    def test_pages_have_skip_link_focus_target_and_current_navigation(self) -> None:
        _, _, body, _ = self._request("GET", "/customers")

        self.assertIn('<a class="skip-link" href="#main-content">', body)
        self.assertIn('<main id="main-content"', body)
        self.assertIn('<a href="/customers" aria-current="page">', body)
        self.assertNotIn('<a href="/properties" aria-current="page">', body)

    def test_error_page_has_alert_and_in_app_back_link(self) -> None:
        status, _, body, _ = self._request(
            "POST",
            "/customers/save",
            {"csrf_token": self._csrf_token(), "first_name": "", "last_name": ""},
        )

        self.assertEqual(status, 400)
        self.assertIn('role="alert"', body)
        self.assertIn('href="/dashboard"', body)
        self.assertNotIn("history.back", body)

    def test_customer_table_has_scoped_headers_and_caption(self) -> None:
        self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer", "phone": "(555) 010-1000"},
        )

        _, _, body, _ = self._request("GET", "/customers")

        self.assertIn('<caption class="sr-only">Customers</caption>', body)
        self.assertIn('<th scope="col">Name</th>', body)
        self.assertIn('aria-label="View customer: Alex Customer"', body)
        self.assertIn('aria-label="Edit customer: Alex Customer"', body)

    def test_delete_requires_confirmation_then_reports_success(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer", "phone": "(555) 010-1000"},
        )
        delete_path = f"/customers/{customer['id']}/delete"
        csrf_token = self._csrf_token()

        status, location, body, _ = self._request(
            "POST", delete_path, {"csrf_token": csrf_token}
        )
        self.assertEqual(status, 200)
        self.assertIn("Confirm delete", body)
        self.assertIsNotNone(self.repository.get_record("customers", customer["id"]))
        self.assertIsNone(location)

        status, location, _, _ = self._request(
            "POST",
            delete_path,
            {"csrf_token": csrf_token, "confirm_delete": "yes"},
        )
        self.assertEqual(status, 303)
        self.assertEqual(location, "/customers?notice=deleted")
        self.assertIsNone(self.repository.get_record("customers", customer["id"]))

        _, _, body, _ = self._request("GET", location)
        self.assertIn('<p role="status" class="notice">Record deleted.</p>', body)

    def test_successful_customer_save_redirects_with_status_notice(self) -> None:
        status, location, _, _ = self._request(
            "POST",
            "/customers/save",
            {"csrf_token": self._csrf_token(), "first_name": "Jo", "last_name": "Saver"},
        )

        self.assertEqual(status, 303)
        self.assertEqual(location, "/customers?notice=saved")
        _, _, body, _ = self._request("GET", location)
        self.assertIn("Record saved.", body)


class SignedInTestCase(unittest.TestCase):
    """Provide an app with a signed-in manager and one staff user."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_directory = Path(self.temporary_directory.name) / "data"
        secret_manager = SecretManager.create(
            self.data_directory / ".secret-key",
            Fernet.generate_key().decode("ascii"),
        )
        self.repository = SqliteRepository(self.data_directory, secret_manager)
        settings = ApplicationSettings(
            host="127.0.0.1",
            port=0,
            data_directory=self.data_directory,
            session_lifetime_seconds=60,
            sku_file=Path(__file__).resolve().parents[1] / "sku.ini",
        )
        self.session_store = SessionStore(60)
        self.app = create_app(
            SpaManagerApplication(
                settings=settings,
                repository=self.repository,
                session_store=self.session_store,
                service_prices=load_service_prices(settings.sku_file),
            )
        )
        self.client = self.app.test_client()
        self.manager = self._create_user("boss", MANAGER)
        self.staff = self._create_user("staff", USER)
        self.token = self._sign_in("boss")

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _create_user(self, username: str, role: str) -> dict[str, object]:
        return self.repository.create_record(
            "users",
            {
                "username": username,
                "password_hash": hash_password("test-password"),
                "role": role,
            },
        )

    def _sign_in(self, username: str) -> str:
        token, _ = self.session_store.create(username)
        self.client.set_cookie("spa_manager_session", token)
        return token

    def _post(self, path: str, **form: str) -> object:
        session = self.session_store.get(self.client.get_cookie("spa_manager_session").value)
        return self.client.post(path, data={"csrf_token": session.csrf_token, **form})

    def _new_user_form(self, **changes: str) -> dict[str, str]:
        return {
            "username": "newhire",
            "password": "new-password",
            "confirmation": "new-password",
            "role": USER,
            **changes,
        }

    def _user(self, username: str) -> dict[str, object]:
        return self.repository.find_user(username)


class UserManagementTests(SignedInTestCase):
    """Test the manager-only user pages."""

    def test_pages_show_role_labels_and_never_hashes_or_passwords(self) -> None:
        for path in ("/users", "/users/new", f"/users/{self.staff['id']}/edit"):
            with self.subTest(path=path):
                response = self.client.get(path)
                body = response.get_data(as_text=True)

                self.assertEqual(response.status_code, 200)
                self.assertNotIn("pbkdf2", body)
                self.assertNotRegex(body, r'type="password"[^>]*value=')

        body = self.client.get("/users").get_data(as_text=True)
        self.assertIn(">Manager</td>", body)
        self.assertIn(">User</td>", body)

    def test_create_user(self) -> None:
        response = self._post("/users/save", **self._new_user_form())

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/users?notice=saved")
        created = self._user("newhire")
        self.assertEqual(created["role"], USER)
        self.assertTrue(verify_password("new-password", str(created["password_hash"])))

    def test_create_rejects_bad_input_and_duplicates_ignoring_case(self) -> None:
        bad_changes = (
            {"username": "ab"},
            {"password": "short", "confirmation": "short"},
            {"confirmation": "different-password"},
            {"role": "owner"},
            {"username": "STAFF"},
        )
        for changes in bad_changes:
            with self.subTest(changes=changes):
                response = self._post("/users/save", **self._new_user_form(**changes))

                self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.repository.list_records("users")), 2)

    def test_role_change_keeps_username_password_and_session(self) -> None:
        old_hash = self.staff["password_hash"]
        staff_token, _ = self.session_store.create("staff")

        response = self._post(
            "/users/save",
            id=str(self.staff["id"]),
            username="renamed",
            password_hash="injected",
            role=MANAGER,
        )

        self.assertEqual(response.status_code, 303)
        updated = self._user("staff")
        self.assertEqual(updated["role"], MANAGER)
        self.assertEqual(updated["password_hash"], old_hash)
        self.assertIsNotNone(self.session_store.get(staff_token))

    def test_password_reset_ends_that_users_sessions(self) -> None:
        staff_token, _ = self.session_store.create("staff")

        response = self._post(
            "/users/save",
            id=str(self.staff["id"]),
            role=USER,
            password="reset-password",
            confirmation="reset-password",
        )

        self.assertEqual(response.status_code, 303)
        self.assertTrue(
            verify_password("reset-password", str(self._user("staff")["password_hash"]))
        )
        self.assertIsNone(self.session_store.get(staff_token))
        self.assertIsNotNone(self.session_store.get(self.token))

    def test_manager_resets_own_password_but_not_role(self) -> None:
        own_id = str(self.manager["id"])

        response = self._post("/users/save", id=own_id, role=USER)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._user("boss")["role"], MANAGER)

        response = self._post(
            "/users/save",
            id=own_id,
            password="reset-password",
            confirmation="reset-password",
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self._user("boss")["role"], MANAGER)
        self.assertIsNone(self.session_store.get(self.token))

    def test_delete_requires_confirmation_and_ends_sessions(self) -> None:
        staff_token, _ = self.session_store.create("staff")
        path = f"/users/{self.staff['id']}/delete"

        response = self._post(path)

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'href="/users/{self.staff["id"]}/edit">Cancel',
            response.get_data(as_text=True),
        )
        self.assertIsNotNone(self._user("staff"))

        response = self._post(path, confirm_delete="yes")

        self.assertEqual(response.headers["Location"], "/users?notice=deleted")
        self.assertIsNone(self._user("staff"))
        self.assertIsNone(self.session_store.get(staff_token))

    def test_manager_cannot_delete_themselves(self) -> None:
        own_id = str(self.manager["id"])
        for record_id in (own_id, own_id.upper()):
            for form in ({}, {"confirm_delete": "yes"}):
                with self.subTest(record_id=record_id, form=form):
                    response = self._post(f"/users/{record_id}/delete", **form)

                    self.assertIn(response.status_code, (400, 404))
        self.assertIsNotNone(self._user("boss"))
        body = self.client.get(f"/users/{own_id}/edit").get_data(as_text=True)
        self.assertNotIn(f"/users/{own_id}/delete", body)

    def test_legacy_role_is_repaired_and_defaults_to_user(self) -> None:
        record = {**self.staff, "role": "owner"}
        _write_raw_record(
            self.data_directory, "users", str(self.staff["id"]), json.dumps(record)
        )

        body = self.client.get(f"/users/{self.staff['id']}/edit").get_data(as_text=True)

        self.assertIn(f'value="{USER}" selected', body)
        response = self._post("/users/save", id=str(self.staff["id"]), role=USER)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self._user("staff")["role"], USER)

    def test_user_role_is_forbidden_from_every_user_route(self) -> None:
        self._sign_in("staff")
        record_path = f"/users/{self.manager['id']}"

        for path in ("/users", "/users/new", f"{record_path}/edit"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 403)
        for path in ("/users", "/users/save", f"{record_path}/delete"):
            with self.subTest(path=path):
                response = self._post(path, confirm_delete="yes", **self._new_user_form())

                self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self.repository.list_records("users")), 2)

    def test_pages_show_only_the_controls_each_role_can_use(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"first_name": "Alex", "last_name": "Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "street_address": "123 Water Way",
                "city": "Issaquah",
                "state": "WA",
                "access_code": "gate-4321",
            },
        )
        hot_tub = self.repository.create_record(
            "hot_tubs",
            {"property_id": prop["id"], "make": "Acme"},
        )
        visit = self.repository.create_record(
            "visits",
            {
                "hot_tub_id": hot_tub["id"],
                "property_id": prop["id"],
                "customer_id": customer["id"],
                "date": "2099-01-01",
                "time": "10:00",
            },
        )
        record_paths = (
            ("/customers", customer),
            ("/properties", prop),
            ("/hot-tubs", hot_tub),
        )
        visit_path = f"/visits/{visit['id']}"
        pages = ["/dashboard", "/visits", visit_path, f"{visit_path}/edit"]
        manager_controls = [
            'href="/users"',
            'href="/settings"',
            f'formaction="{visit_path}/delete"',
        ]
        for base_path, record in record_paths:
            pages += [base_path, f"{base_path}/{record['id']}"]
            manager_controls += [
                f'href="{base_path}/new',
                f'href="{base_path}/{record["id"]}/edit"',
            ]

        def rendered_pages() -> str:
            bodies = []
            for path in pages:
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, path)
                bodies.append(response.get_data(as_text=True))
            return "".join(bodies)

        manager_html = rendered_pages()
        self._sign_in("staff")
        staff_html = rendered_pages()

        for control in manager_controls:
            with self.subTest(control=control):
                self.assertIn(control, manager_html)
                self.assertNotIn(control, staff_html)
        for control in ('href="/visits/new', f'href="{visit_path}/edit"'):
            with self.subTest(control=control):
                self.assertIn(control, staff_html)
        self.assertIn("gate-4321", staff_html)

    def test_pages_without_a_manager_session_hide_manager_links(self) -> None:
        self._sign_in("staff")
        responses = [self.client.get("/settings"), self.client.get("/missing")]
        self.client.delete_cookie("spa_manager_session")
        responses.append(
            self.client.post("/setup", data={"username": "intruder"})
        )

        self.assertEqual([item.status_code for item in responses], [403, 404, 409])
        for response in responses:
            body = response.get_data(as_text=True)
            self.assertNotIn('href="/users"', body)
            self.assertNotIn('href="/settings"', body)

    def test_manager_toggles_daily_backups(self) -> None:
        flag_path = self.data_directory / BACKUPS_DISABLED_FILE
        self.assertIn(
            "Turn off daily backups",
            self.client.get("/settings").get_data(as_text=True),
        )
        # Repeating a choice must not flip it back.
        for choice, opposite in (("off", "on"), ("off", "on"), ("on", "off"), ("on", "off")):
            response = self._post("/settings/backups", backups=choice)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(flag_path.exists(), choice == "off")
            body = self.client.get(response.headers["Location"]).get_data(as_text=True)
            self.assertIn(f"Daily backups are {choice}.", body)
            self.assertIn(f"Turn {opposite} daily backups", body)

    def test_backup_toggle_rejects_bad_requests(self) -> None:
        flag_path = self.data_directory / BACKUPS_DISABLED_FILE
        self.assertEqual(self._post("/settings/backups", backups="maybe").status_code, 400)
        self.client.post("/settings/backups", data={"backups": "off"})
        self.assertFalse(flag_path.exists())
        self._sign_in("staff")
        self.assertEqual(self._post("/settings/backups", backups="off").status_code, 403)
        self.assertFalse(flag_path.exists())

    def test_backup_unit_checks_the_flag_file(self) -> None:
        unit_path = (
            Path(__file__).resolve().parents[1]
            / "example_data"
            / "spa_manager-backup.service"
        )
        self.assertIn(
            f"ConditionPathExists=!/opt/spa_manager/data/{BACKUPS_DISABLED_FILE}\n",
            unit_path.read_text(encoding="utf-8"),
        )

    def test_user_posts_require_csrf(self) -> None:
        for path, form in (
            ("/users/save", self._new_user_form()),
            (f"/users/{self.staff['id']}/delete", {"confirm_delete": "yes"}),
        ):
            with self.subTest(path=path):
                response = self.client.post(path, data={**form, "csrf_token": "wrong"})

                self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.repository.list_records("users")), 2)


class MigrationAndBackupTests(unittest.TestCase):
    """Test the move from JSON files and the daily backup script."""

    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name)
        self.data_directory = self.root / "data"
        self.secret_manager = SecretManager.create(
            self.data_directory / ".secret-key",
            Fernet.generate_key().decode("ascii"),
        )
        common = {
            "schema_version": 1,
            "created_at": "2026-01-02T03:04:05+00:00",
            "updated_at": "2026-02-03T04:05:06+00:00",
        }
        self.records = {
            "customers": {
                **common,
                "id": "customer-1",
                "first_name": "Zo\u00eb",
                "last_name": "Customer",
            },
            "properties": {
                **common,
                "id": "property-1",
                "customer_id": "customer-1",
                "street_address": "1 Main",
                "city": "Town",
                "access_code": self.secret_manager.encrypt("Gate-123"),
            },
            "hot_tubs": {**common, "id": "tub-1", "property_id": "property-1"},
            "visits": {
                **common,
                "id": "visit-1",
                "customer_id": "customer-1",
                "property_id": "property-1",
                "hot_tub_id": "tub-1",
                "date": "2026-01-01",
            },
            # An invalid role must not stop the move.
            "users": {
                **common,
                "id": "user-1",
                "username": "boss",
                "password_hash": hash_password("test-password"),
                "role": "owner",
            },
        }
        for entity_name, record in self.records.items():
            self._write_json(entity_name, record)

    def _write_json(self, entity_name: str, record: dict[str, object]) -> Path:
        record_path = self.data_directory / entity_name / f"{record['id']}.json"
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        return record_path

    def _assert_records_match(self, data_directory: Path) -> None:
        repository = SqliteRepository(data_directory, self.secret_manager)
        for entity_name, original in self.records.items():
            with self.subTest(entity_name=entity_name):
                loaded = repository.get_record(entity_name, str(original["id"]))
                expected = dict(original)
                if entity_name == "properties":
                    expected["access_code"] = "Gate-123"
                self.assertLessEqual(expected.items(), loaded.items())
        user = repository.find_user("boss")
        self.assertTrue(verify_password("test-password", str(user["password_hash"])))

    def test_migration_copies_every_record_unchanged(self) -> None:
        counts = migrate_json_records(self.data_directory)

        self.assertEqual(counts, dict.fromkeys(self.records, 1))
        self._assert_records_match(self.data_directory)
        self.assertTrue((self.data_directory / "users" / "user-1.json").exists())
        with self.assertRaisesRegex(DataValidationError, "already exists"):
            migrate_json_records(self.data_directory)

    def test_migration_names_a_bad_file_and_saves_nothing(self) -> None:
        cases = {
            "malformed": ("customers", "{broken"),
            "invalid": ("customers", json.dumps({"schema_version": 1, "id": "bad"})),
            "orphan": (
                "hot_tubs",
                json.dumps({"schema_version": 1, "id": "bad", "property_id": "missing"}),
            ),
            "wrong name": (
                "customers",
                json.dumps({**self.records["customers"], "id": "other"}),
            ),
        }
        for label, (entity_name, text) in cases.items():
            with self.subTest(label=label):
                bad_path = self.data_directory / entity_name / "bad.json"
                bad_path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(DataValidationError, "bad.json"):
                    migrate_json_records(self.data_directory)
                bad_path.unlink()
                self.assertFalse((self.data_directory / DATABASE_FILE).exists())
                self.assertEqual(list(self.data_directory.glob(".migrate-*")), [])

    def test_app_refuses_to_start_before_the_migration(self) -> None:
        environment = {"SPA_MANAGER_DATA_DIRECTORY": str(self.data_directory)}
        with mock.patch.dict(os.environ, environment):
            with self.assertRaisesRegex(SystemExit, "spa_manager_migrate.py"):
                create_app()
            self.assertFalse((self.data_directory / DATABASE_FILE).exists())
            migrate_json_records(self.data_directory)
            create_app()

    def test_backup_during_a_write_restores_every_record(self) -> None:
        migrate_json_records(self.data_directory)
        (self.data_directory / ".secret-key").write_text("secret", encoding="utf-8")
        backup_directory = self.root / "backups"
        backup_directory.mkdir()
        repository = SqliteRepository(self.data_directory, self.secret_manager)

        with repository._transaction() as connection:
            connection.execute("DELETE FROM visits")
            archive_path = create_backup(self.data_directory, backup_directory)

        self.assertEqual(list(backup_directory.iterdir()), [archive_path])
        with tarfile.open(archive_path) as archive:
            names = archive.getnames()
            self.assertNotIn("data/.secret-key", names)
            self.assertEqual(names.count(f"data/{DATABASE_FILE}"), 1)
            restored = self.root / "restored"
            restored.mkdir()
            (restored / DATABASE_FILE).write_bytes(
                archive.extractfile(f"data/{DATABASE_FILE}").read()
            )
        self._assert_records_match(restored)

    def test_backup_script_uses_the_application_database_name(self) -> None:
        self.assertEqual(BACKUP_DATABASE_FILE, DATABASE_FILE)


class CsvTests(unittest.TestCase):
    """Test CSV export and import."""

    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name)
        self.csv_directory = self.root / "csv"
        self.secret_manager = SecretManager(Fernet(Fernet.generate_key()))
        self.repository = SqliteRepository(self.root / "data", self.secret_manager)
        self.customer = self.repository.create_record(
            "customers",
            {
                "first_name": "Zo\u00eb",
                "last_name": "O'Neil, \"Jr\"",
                "phone": "+1 555 010 1000",
                "notes": "Line one\r\nLine two, \u6c34\n=1+1",
            },
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": self.customer["id"],
                "street_address": "1 Main",
                "city": "Town",
                "state": "WA",
                "zip_code": "01234",
                "access_code": "Gate-123",
                "pets": True,
                "pets_note": "'=quoted",
            },
        )
        tub = self.repository.create_record(
            "hot_tubs",
            {
                "property_id": prop["id"],
                "secondary_sanitizers": ["OZone", "UV-C Light"],
            },
        )
        self.repository.create_record(
            "visits",
            {
                "customer_id": self.customer["id"],
                "property_id": prop["id"],
                "hot_tub_id": tub["id"],
                "date": "2026-01-01",
                "status": "Scheduled",
                "service_sku": "BASIC",
                "billable_value": 99.5,
                "water_temperature": "-5",
                "work_notes": "=HYPERLINK(1)",
            },
        )
        self.repository.create_record(
            "users",
            {"username": "boss", "password_hash": "hash-value", "role": MANAGER},
        )

    def _write_csv(self, entity_name: str, *rows: list[str]) -> None:
        self.csv_directory.mkdir(exist_ok=True)
        path = self.csv_directory / f"{entity_name}.csv"
        with path.open("w", encoding="utf-8", newline="") as csv_file:
            csv.writer(csv_file).writerows(rows)

    def _meaningful(self, repository: SqliteRepository) -> dict[str, object]:
        """Return every record without blank fields, which CSV cannot tell from missing."""
        return {
            entity_name: [
                {name: value for name, value in record.items() if value not in ("", None)}
                for record in repository.list_records(entity_name)
            ]
            for entity_name in ("customers", "properties", "hot_tubs", "visits")
        }

    def test_export_and_import_into_an_empty_database_match(self) -> None:
        export_records(self.repository, self.csv_directory)
        restored = SqliteRepository(self.root / "restored", self.secret_manager)

        counts = import_records(restored, self.csv_directory)

        self.assertEqual(self._meaningful(restored), self._meaningful(self.repository))
        self.assertEqual(
            counts,
            dict.fromkeys(
                ("customers", "properties", "hot_tubs", "visits"),
                {"added": 1, "updated": 0, "unchanged": 0},
            ),
        )
        self.assertFalse(restored.has_users())

    def test_export_hides_secrets_and_formulas(self) -> None:
        export_records(self.repository, self.csv_directory)

        text = "".join(
            path.read_text(encoding="utf-8-sig") for path in self.csv_directory.iterdir()
        )
        for secret in ("Gate-123", "boss", "hash-value"):
            self.assertNotIn(secret, text)
        self.assertIn(",'=HYPERLINK(1),", text)
        self.assertIn(",'+1 555 010 1000,", text)
        with self.assertRaisesRegex(DataValidationError, "already exists"):
            export_records(self.repository, self.csv_directory)

    def test_import_updates_adds_and_keeps_missing_columns(self) -> None:
        export_records(self.repository, self.csv_directory)
        before = self._meaningful(self.repository)
        counts = import_records(self.repository, self.csv_directory)
        self.assertTrue(all(count["unchanged"] == 1 for count in counts.values()))
        self.assertEqual(self._meaningful(self.repository), before)
        for path in self.csv_directory.iterdir():
            path.unlink()
        customer_id = str(self.customer["id"])
        self._write_csv(
            "customers",
            ["id", "first_name", "last_name"],
            [customer_id, "Sam", "Customer"],
            ["new-1", "New", "Person"],
            ["", "Generated", "Id"],
        )
        self._write_csv(
            "properties",
            ["id", "customer_id", "street_address", "city"],
            ["", "new-1", "2 Main", "Town"],
        )

        counts = import_records(self.repository, self.csv_directory)

        self.assertEqual(counts["customers"], {"added": 2, "updated": 1, "unchanged": 0})
        self.assertEqual(counts["properties"]["added"], 1)
        updated = self.repository.get_record("customers", customer_id)
        self.assertEqual(updated["first_name"], "Sam")
        self.assertEqual(updated["phone"], "+1 555 010 1000")
        self.assertEqual(updated["created_at"], self.customer["created_at"])
        self.assertEqual(len(self.repository.list_records("customers")), 3)

    def test_one_bad_row_saves_nothing_and_is_named(self) -> None:
        good_customer = ["good", "Good", "Customer"]
        header = ["id", "street_address", "city"]
        cases = {
            "customers.csv row 3: last_name": (
                "customers", ["id", "first_name", "last_name"], good_customer, ["x", "No", ""]
            ),
            "customers.csv row 3: id is used": (
                "customers", ["id", "first_name", "last_name"], good_customer, good_customer
            ),
            "customers.csv row 3: has 2 cells": (
                "customers", ["id", "first_name", "last_name"], good_customer, ["x", "y"]
            ),
            "customers.csv row 1: unknown column: nickname": (
                "customers", ["id", "nickname"], ["x", "y"]
            ),
            "properties.csv row 2: customer_id is required": (
                "properties", header, ["x", "1 Main", "Town"]
            ),
            "properties.csv row 2: Property references an unknown customer": (
                "properties", [*header, "customer_id"], ["x", "1 Main", "Town", "missing"]
            ),
            "properties.csv row 2: access_code must be": (
                "properties",
                [*header, "customer_id", "access_code"],
                ["x", "1 Main", "Town", str(self.customer["id"]), "1234"],
            ),
            "properties.csv row 2: pets must be": (
                "properties", [*header, "pets"], ["x", "1 Main", "Town", "maybe"]
            ),
            "visits.csv row 2: status": ("visits", ["id", "status"], ["x", "Bogus"]),
        }
        before = self._meaningful(self.repository)
        for message, (entity_name, *rows) in cases.items():
            with self.subTest(message=message):
                self._write_csv("customers", ["id", "first_name", "last_name"], good_customer)
                self._write_csv(entity_name, *rows)
                with self.assertRaisesRegex(DataValidationError, message):
                    import_records(self.repository, self.csv_directory)
                self.assertEqual(self._meaningful(self.repository), before)
                (self.csv_directory / f"{entity_name}.csv").unlink()

    def test_env_file_supplies_the_key_without_overriding(self) -> None:
        env_path = self.root / ".env"
        env_path.write_text(
            "# comment\nSPA_MANAGER_DATA_KEY=abc=\nSPA_MANAGER_PORT=1\nPATH=bad\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"SPA_MANAGER_PORT": "2", "PATH": "ok"}, clear=True):
            _load_env_file(env_path)
            self.assertEqual(
                dict(os.environ),
                {"SPA_MANAGER_DATA_KEY": "abc=", "SPA_MANAGER_PORT": "2", "PATH": "ok"},
            )


class EquipmentTypeTests(SignedInTestCase):
    """Test hot tubs, pools, and fountains."""

    def setUp(self) -> None:
        super().setUp()
        customer = self.repository.create_record(
            "customers", {"first_name": "Alex", "last_name": "Customer"}
        )
        self.property = self.repository.create_record(
            "properties",
            {"customer_id": customer["id"], "street_address": "1 Main", "city": "Town"},
        )

    def _save(self, **fields: str) -> object:
        return self._post("/hot-tubs/save", property_id=str(self.property["id"]), **fields)

    def _body(self, path: str) -> str:
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_each_type_can_be_created_edited_viewed_and_visited(self) -> None:
        for equipment_type, has_cover in (("Hot Tub", True), ("Pool", True), ("Fountain", False)):
            with self.subTest(equipment_type=equipment_type):
                name = f"My {equipment_type}"
                response = self._save(
                    equipment_type=equipment_type, tub_nickname=name, cover_width_inches="84"
                )
                self.assertEqual(response.status_code, 303)
                record = next(
                    record
                    for record in self.repository.list_records("hot_tubs")
                    if record["tub_nickname"] == name
                )
                self.assertEqual(record["equipment_type"], equipment_type)
                self.assertEqual(record["cover_width_inches"], "84" if has_cover else "")
                path = f"/hot-tubs/{record['id']}"
                body = self._body(path)
                self.assertIn(f"{equipment_type} Details", body)
                self.assertEqual("Cover Measurements" in body, has_cover)
                self.assertIn(
                    f'value="{equipment_type}" selected', self._body(f"{path}/edit")
                )
                self._save(id=str(record["id"]), equipment_type=equipment_type, make="New make")
                edited = self.repository.get_record("hot_tubs", str(record["id"]))
                self.assertEqual(edited["make"], "New make")
                self.assertEqual(edited["equipment_type"], equipment_type)

                self._save(
                    id=str(record["id"]), equipment_type=equipment_type, tub_nickname=name
                )
                label = f"{name} ({equipment_type})"
                self.assertIn(label, self._body("/visits/new"))
                response = self._post(
                    "/visits/save", hot_tub_id=str(record["id"]), service_sku=self._any_sku()
                )
                self.assertEqual(response.status_code, 303)
                visit = next(
                    visit
                    for visit in self.repository.list_records("visits")
                    if visit["hot_tub_id"] == record["id"]
                )
                self.assertIn(label, self._body(f"/visits/{visit['id']}"))

    def _any_sku(self) -> str:
        return next(iter(self.client.application.extensions["spa_manager"].service_prices))

    def test_changing_to_a_fountain_drops_the_cover(self) -> None:
        self._save(equipment_type="Pool", cover_width_inches="84")
        record_id = str(self.repository.list_records("hot_tubs")[0]["id"])

        self._save(id=record_id, equipment_type="Fountain", cover_width_inches="84")

        record = self.repository.get_record("hot_tubs", record_id)
        self.assertEqual(record["cover_width_inches"], "")

    def test_unknown_type_is_refused(self) -> None:
        self.assertEqual(self._save(equipment_type="Sauna").status_code, 400)
        with self.assertRaises(DataValidationError):
            self.repository.create_record(
                "hot_tubs", {"property_id": self.property["id"], "equipment_type": "Sauna"}
            )
        self.assertEqual(self.repository.list_records("hot_tubs"), [])

    def test_record_from_before_types_opens_as_a_hot_tub(self) -> None:
        old_record = {
            "schema_version": 1,
            "id": "old",
            "property_id": self.property["id"],
            "make": "Acme",
            "cover_width_inches": "84",
        }
        _write_raw_record(
            self.data_directory, "hot_tubs", "old", json.dumps(old_record)
        )
        self.repository.create_record(
            "visits",
            {
                "customer_id": self.property["customer_id"],
                "property_id": self.property["id"],
                "hot_tub_id": "old",
                "date": "2026-01-01",
            },
        )

        body = self._body("/hot-tubs/old")
        self.assertIn("Hot Tub Details", body)
        self.assertIn("Width: 84 inches", body)
        self.assertIn('<td data-label="Type">Hot Tub</td>', self._body("/hot-tubs"))
        self.assertIn("2026-01-01", self._body("/visits?hot_tub_id=old"))


class RecurringScheduleTestCase(SignedInTestCase):
    """Provide weekly equipment and a fixed date of 2026-01-07."""

    def setUp(self) -> None:
        super().setUp()
        today = mock.patch("spa_manager_views._today_string", return_value="2026-01-07")
        today.start()
        self.addCleanup(today.stop)
        self.customer = self.repository.create_record(
            "customers", {"first_name": "Alex", "last_name": "Customer"}
        )
        self._add_equipment("Weekly")

    def _add_equipment(self, frequency: str) -> None:
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": self.customer["id"],
                "street_address": "1 Main",
                "city": "Town",
                "visit_frequency": frequency,
            },
        )
        self.tub_id = str(
            self.repository.create_record("hot_tubs", {"property_id": prop["id"]})["id"]
        )

    def _save(self, **fields: str) -> object:
        response = self._post(
            "/visits/save",
            **{
                "hot_tub_id": self.tub_id,
                "service_sku": "BASIC_SERVICE",
                "time": "09:00",
                **fields,
            },
        )
        self.assertEqual(response.status_code, 303)
        return response

    def _visits(self) -> list[dict[str, object]]:
        return sorted(
            (
                visit
                for visit in self.repository.list_records("visits")
                if visit["hot_tub_id"] == self.tub_id
            ),
            key=lambda visit: str(visit["date"]),
        )

    def _dates(self) -> list[str]:
        return [str(visit["date"]) for visit in self._visits()]


class RecurringScheduleTests(RecurringScheduleTestCase):
    """Test the visit created when a visit is completed."""

    def test_next_date_follows_the_scheduled_date(self) -> None:
        for scheduled, frequency, done_by, expected in (
            ("2026-01-05", "Weekly", "2026-01-05", "2026-01-12"),
            ("2026-01-05", "Weekly", "2026-01-03", "2026-01-12"),
            ("2026-01-05", "Weekly", "2026-01-07", "2026-01-12"),
            ("2026-01-05", "Weekly", "2026-01-12", "2026-01-19"),
            ("2026-01-05", "Weekly", "2026-02-10", "2026-02-16"),
            ("2026-01-05", "Bi-Weekly", "2026-01-05", "2026-01-19"),
            ("2026-01-15", "Monthly", "2026-01-15", "2026-02-15"),
            ("2026-01-31", "Monthly", "2026-01-31", "2026-02-28"),
            ("2026-01-31", "Monthly", "2026-02-28", "2026-03-31"),
            ("2026-12-15", "Monthly", "2026-12-20", "2027-01-15"),
            ("2026-01-15", "Monthly", "2026-04-20", "2026-05-15"),
            ("2026-01-15", "One Off", "2026-01-15", ""),
            ("2026-01-15", "", "2026-01-15", ""),
        ):
            with self.subTest(scheduled=scheduled, frequency=frequency, done_by=done_by):
                self.assertEqual(_next_visit_date(scheduled, frequency, done_by), expected)
        for frequency in ("Weekly", "Monthly"):
            with self.assertRaises(DataValidationError):
                _next_visit_date("9999-12-31", frequency, "9999-12-31")

    def test_completing_creates_one_next_visit(self) -> None:
        self._save(date="2026-01-05", status="Scheduled")
        visit_id = str(self._visits()[0]["id"])
        self.assertEqual(self._dates(), ["2026-01-05"])

        # Done two days late at another time: the schedule must not move.
        completed = {
            "id": visit_id,
            "date": "2026-01-07",
            "time": "14:30",
            "status": "Completed",
            "ph_value": "7.4",
            "work_notes": "Done",
        }
        response = self._save(**completed)

        self.assertIn("notice=saved-next", response.headers["Location"])
        self.assertEqual(self._dates(), ["2026-01-07", "2026-01-12"])
        next_visit = self._visits()[1]
        self.assertEqual(next_visit["status"], "Scheduled")
        self.assertEqual(next_visit["time"], "09:00")
        self.assertEqual(next_visit["service_sku"], "BASIC_SERVICE")
        self.assertFalse(next_visit.get("ph_value") or next_visit.get("work_notes"))

        response = self._save(**completed)
        self.assertTrue(response.headers["Location"].endswith("notice=saved"))
        self._save(**{**completed, "status": "In progress"})
        self._save(**completed)
        self.assertEqual(self._dates(), ["2026-01-07", "2026-01-12"])

        # Adding a visit still copies the last readings, not the blank next visit.
        body = self.client.get(f"/visits/new?hot_tub_id={self.tub_id}").get_data(as_text=True)
        self.assertIn('name="ph_value" value="7.4"', body)

    def test_staff_can_complete_a_new_visit(self) -> None:
        self._sign_in("staff")
        self._save(date="2026-01-07", status="Completed")
        self.assertEqual(self._dates(), ["2026-01-07", "2026-01-14"])

    def test_visits_that_do_not_repeat_create_nothing(self) -> None:
        for frequency, status in (
            ("One Off", "Completed"),
            ("", "Completed"),
            ("Weekly", "Cancelled"),
        ):
            with self.subTest(frequency=frequency, status=status):
                self._add_equipment(frequency)
                self._save(date="2026-01-07", status=status)
                self.assertEqual(self._dates(), ["2026-01-07"])

    def test_extra_visit_does_not_start_a_second_schedule(self) -> None:
        self._save(date="2026-01-12", status="Scheduled")
        self._save(date="2026-01-07", status="Completed")
        self.assertEqual(self._dates(), ["2026-01-07", "2026-01-12"])

    def test_visit_far_ahead_does_not_block_the_schedule(self) -> None:
        self._save(date="2026-10-01", status="Scheduled")
        self._save(date="2026-01-07", status="Completed")
        self.assertEqual(self._dates(), ["2026-01-07", "2026-01-14", "2026-10-01"])

    def test_failed_scheduling_leaves_the_visit_open(self) -> None:
        self._save(date="2026-01-05", status="Scheduled")
        visit = self._visits()[0]
        with mock.patch.object(self.repository, "_schedule_next_visit", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.repository.save_visit(
                    str(visit["id"]), {"status": "Completed"}, "2026-01-07"
                )
        self.assertEqual(self._visits(), [visit])


class VisitAssignmentTests(RecurringScheduleTestCase):
    """Test assigning visits to users."""

    def _delete_staff(self) -> None:
        response = self._post(f"/users/{self.staff['id']}/delete", confirm_delete="yes")
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.repository.find_user("staff"))

    def _by_date(self, date: str) -> dict[str, object]:
        return next(visit for visit in self._visits() if visit["date"] == date)

    def test_users_can_list_only_their_own_visits(self) -> None:
        self._save(date="2026-01-08", status="Scheduled", assigned_to="staff")
        self._save(date="2026-01-09", status="Scheduled", assigned_to="boss")
        self._save(date="2026-01-10", status="Scheduled")
        for username, own_date in (("staff", "2026-01-08"), ("boss", "2026-01-09")):
            with self.subTest(username=username):
                self._sign_in(username)
                body = self.client.get("/visits?assigned=me").get_data(as_text=True)
                for date in ("2026-01-08", "2026-01-09", "2026-01-10"):
                    self.assertEqual(f'"Date">{date}<' in body, date == own_date)
        body = self.client.get(
            f"/visits?hot_tub_id={self.tub_id}&assigned=me"
        ).get_data(as_text=True)
        self.assertIn(f'href="/visits?hot_tub_id={self.tub_id}"', body)
        body = self.client.get("/visits").get_data(as_text=True)
        self.assertEqual(body.count('<td data-label="Date">'), 3)
        self.assertIn('<td data-label="Assigned To">Unassigned</td>', body)
        detail = self.client.get(f"/visits/{self._by_date('2026-01-08')['id']}")
        self.assertIn("<dd>staff</dd>", detail.get_data(as_text=True))

    def test_next_visit_keeps_the_same_user(self) -> None:
        self._save(date="2026-01-07", status="Completed", assigned_to="staff")
        self.assertEqual(self._by_date("2026-01-14")["assigned_to"], "staff")

    def test_unknown_user_is_refused(self) -> None:
        response = self._post(
            "/visits/save",
            hot_tub_id=self.tub_id,
            service_sku="BASIC_SERVICE",
            assigned_to="nobody",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._visits(), [])

    def test_deleting_a_user_unassigns_only_their_open_visits(self) -> None:
        for date, status, username in (
            ("2026-01-02", "Cancelled", "staff"),
            ("2026-01-07", "Completed", "staff"),
            ("2026-01-08", "In progress", "staff"),
            ("2026-01-09", "Scheduled", "boss"),
        ):
            self._save(date=date, status=status, assigned_to=username)
        before = self._by_date("2026-01-08")

        self._delete_staff()

        self.assertEqual(
            {str(visit["date"]): visit["assigned_to"] for visit in self._visits()},
            {
                "2026-01-02": "staff",
                "2026-01-07": "staff",
                "2026-01-08": "",
                "2026-01-09": "boss",
                # Scheduled by completing the visit on the 7th.
                "2026-01-14": "",
            },
        )
        after = self._by_date("2026-01-08")
        self.assertEqual(
            {**after, "assigned_to": "staff", "updated_at": before["updated_at"]}, before
        )

    def test_finished_visit_keeps_a_deleted_user_until_reopened(self) -> None:
        self._save(date="2026-01-07", status="Cancelled", assigned_to="staff")
        visit_id = str(self._visits()[0]["id"])
        self._delete_staff()
        body = self.client.get(f"/visits/{visit_id}/edit").get_data(as_text=True)
        self.assertIn('<option value="staff" selected>staff (deleted user)</option>', body)

        fields = {"id": visit_id, "date": "2026-01-07", "assigned_to": "staff"}
        self._save(**fields, status="Completed")
        self.assertEqual(self._by_date("2026-01-07")["assigned_to"], "staff")
        self.assertEqual(self._by_date("2026-01-14")["assigned_to"], "")

        self._save(**fields, status="Scheduled")
        self.assertEqual(self._by_date("2026-01-07")["assigned_to"], "")

    def test_csv_leaves_out_usernames_and_keeps_assignments(self) -> None:
        self._save(date="2026-01-08", status="Scheduled", assigned_to="staff")
        csv_directory = Path(self.temporary_directory.name) / "csv"
        export_records(self.repository, csv_directory)
        path = csv_directory / "visits.csv"
        text = path.read_text(encoding="utf-8-sig")
        self.assertNotIn("staff", text)
        path.write_text(text.replace("09:00", "10:00"), encoding="utf-8")

        import_records(self.repository, csv_directory)

        visit = self._visits()[0]
        self.assertEqual((visit["time"], visit["assigned_to"]), ("10:00", "staff"))


class HardeningTests(SignedInTestCase):
    """Test defenses against automated attacks and page-breaking input."""

    REMOTE = {"REMOTE_ADDR": "203.0.113.9"}

    def _remove_users(self) -> None:
        for user in self.repository.list_records("users"):
            self.repository.delete_record("users", str(user["id"]))
        self.client.delete_cookie("spa_manager_session")

    def _create_visit_chain(self) -> tuple[dict[str, object], ...]:
        customer = self.repository.create_record(
            "customers", {"first_name": "Alex", "last_name": "Customer"}
        )
        prop = self.repository.create_record(
            "properties",
            {"customer_id": customer["id"], "street_address": "1 Main", "city": "Town"},
        )
        tub = self.repository.create_record("hot_tubs", {"property_id": prop["id"]})
        visit = self.repository.create_record(
            "visits",
            {
                "customer_id": customer["id"],
                "property_id": prop["id"],
                "hot_tub_id": tub["id"],
                "date": "2026-01-01",
            },
        )
        return customer, prop, tub, visit

    def test_setup_is_refused_to_remote_visitors(self) -> None:
        self._remove_users()
        form = {
            "username": "intruder",
            "password": "test-password",
            "confirmation": "test-password",
        }

        for response in (
            self.client.get("/setup", environ_overrides=self.REMOTE),
            self.client.post("/setup", data=form, environ_overrides=self.REMOTE),
        ):
            self.assertEqual(response.status_code, 403)
        self.assertFalse(self.repository.has_users())
        self.assertEqual(self.client.post("/setup", data=form).status_code, 303)

    def test_other_sites_cannot_post_or_log_out(self) -> None:
        for site in ("cross-site", "same-site"):
            headers = {"Sec-Fetch-Site": site}
            for response in (
                self.client.post("/login", data={}, headers=headers),
                self.client.get("/logout", headers=headers),
            ):
                self.assertEqual(response.status_code, 403)
        self.assertIsNotNone(self.session_store.get(self.token))
        response = self.client.get("/logout", headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.session_store.get(self.token))

    def test_large_requests_are_refused(self) -> None:
        response = self.client.post(
            "/login", data={"username": "a" * (MAX_REQUEST_BYTES + 1)}
        )

        self.assertEqual(response.status_code, 413)

    def test_unknown_username_still_checks_a_password(self) -> None:
        with mock.patch(
            "spa_manager_views.verify_password", return_value=False
        ) as verify, self.assertLogs("spa_manager_views", "WARNING") as logs:
            self.client.post("/login", data={"username": "typed-secret", "password": "x"})

        verify.assert_called_once_with("x", UNUSABLE_PASSWORD_HASH)
        self.assertNotIn("typed-secret", "".join(logs.output))
        self.assertFalse(verify_password("", UNUSABLE_PASSWORD_HASH))

    def test_security_headers(self) -> None:
        response = self.client.get("/customers")
        self.assertEqual(response.headers["Cache-Control"], "private, no-cache")
        self.assertIn("form-action 'self'", response.headers["Content-Security-Policy"])
        self.assertNotIn("Strict-Transport-Security", response.headers)
        secure = self.client.get("/login", base_url="https://localhost")
        self.assertIn("max-age=", secure.headers["Strict-Transport-Security"])

        prop = self._create_visit_chain()[1]
        for path in (f"/properties/{prop['id']}", f"/properties/{prop['id']}/edit"):
            self.assertEqual(self.client.get(path).headers["Cache-Control"], "no-store")

    def test_malformed_ids_and_tokens_are_not_server_errors(self) -> None:
        for record_id in ("a%5Cb", "..", "a" * 400):
            response = self.client.get(f"/customers/{record_id}")
            self.assertEqual(response.status_code, 404)
        response = self.client.post("/customers", data={"csrf_token": "\u00e9"})
        self.assertEqual(response.status_code, 400)

    def test_access_code_that_looks_encrypted_is_still_encrypted(self) -> None:
        prop = self._create_visit_chain()[1]
        code = "encrypted:v1:1234"
        self.repository.update_record("properties", str(prop["id"]), {"access_code": code})

        self.assertEqual(
            self.repository.get_record("properties", str(prop["id"]))["access_code"], code
        )

    def test_records_named_by_old_visits_cannot_be_deleted(self) -> None:
        customer, prop, tub, _visit = self._create_visit_chain()
        new_owner = self.repository.create_record(
            "customers", {"first_name": "New", "last_name": "Owner"}
        )
        new_property = self.repository.create_record(
            "properties",
            {"customer_id": new_owner["id"], "street_address": "2 Main", "city": "Town"},
        )
        self.repository.update_record(
            "hot_tubs", str(tub["id"]), {"property_id": new_property["id"]}
        )
        with self.assertRaises(DataValidationError):
            self.repository.delete_record("properties", str(prop["id"]))
        self.repository.update_record(
            "properties", str(prop["id"]), {"customer_id": new_owner["id"]}
        )
        with self.assertRaises(DataValidationError):
            self.repository.delete_record("customers", str(customer["id"]))
        self.assertEqual(self.client.get("/dashboard").status_code, 200)

    def test_visit_status_must_be_known(self) -> None:
        tub = self._create_visit_chain()[2]
        sku = next(iter(load_service_prices()))
        for status, expected in (("junk", 400), ("Completed", 303)):
            response = self._post(
                "/visits", hot_tub_id=str(tub["id"]), service_sku=sku, status=status
            )
            self.assertEqual(response.status_code, expected)


class RouteProtectionTests(unittest.TestCase):
    """Test reusable authentication and role protection for Flask routes."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        data_directory = Path(self.temporary_directory.name) / "data"
        secret_manager = SecretManager.create(
            data_directory / ".secret-key",
            Fernet.generate_key().decode("ascii"),
        )
        repository = SqliteRepository(data_directory, secret_manager)
        self.data_directory = data_directory
        self.repository = repository
        settings = ApplicationSettings(
            host="127.0.0.1",
            port=0,
            data_directory=data_directory,
            session_lifetime_seconds=60,
            sku_file=Path(__file__).resolve().parents[1] / "sku.ini",
        )
        self.session_store = SessionStore(60)
        application = SpaManagerApplication(
            settings=settings,
            repository=repository,
            session_store=self.session_store,
            service_prices=load_service_prices(settings.sku_file),
        )
        self.app = create_app(application)
        self.client = self.app.test_client()

        @self.app.get("/protected-test")
        @login_required()
        def protected_test() -> str:
            return "authorized"

        @self.app.get("/admin-test")
        @protect_route(MANAGER)
        def admin_test() -> str:
            return "admin authorized"

        @self.app.get("/error-400-test")
        def error_400_test() -> str:
            abort(400)

        @self.app.get("/error-403-test")
        def error_403_test() -> str:
            abort(403)

        @self.app.get("/error-500-test")
        def error_500_test() -> str:
            raise RuntimeError("test failure")

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _create_user(self, username: str, role: str) -> dict[str, object]:
        return self.repository.create_record(
            "users",
            {
                "username": username,
                "password_hash": hash_password("test-password"),
                "role": role,
            },
        )

    def _write_legacy_user(self, username: str, **fields: str) -> None:
        """Write a user record directly, bypassing write-time role validation."""
        record = {
            "schema_version": 1,
            "id": username,
            "username": username,
            "password_hash": hash_password("test-password"),
            **fields,
        }
        _write_raw_record(self.data_directory, "users", username, json.dumps(record))

    def _sign_in(self, username: str) -> None:
        token, _ = self.session_store.create(username)
        self.client.set_cookie("spa_manager_session", token)

    def test_unauthenticated_request_redirects_to_login(self) -> None:
        response = self.client.get("/protected-test")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/login")

    def test_role_protection_requires_a_role(self) -> None:
        with self.assertRaises(ValueError):
            protect_route()

    def test_authenticated_request_is_authorized(self) -> None:
        self._create_user("admin", MANAGER)
        self._sign_in("admin")

        response = self.client.get("/protected-test")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(as_text=True), "authorized")

    def test_authenticated_user_without_required_role_is_forbidden(self) -> None:
        repository = self.app.extensions["spa_manager"].repository
        repository.create_record(
            "users",
            {
                "username": "staff",
                "password_hash": hash_password("test-password"),
                "role": USER,
            },
        )
        token, _ = self.session_store.create("staff")
        self.client.set_cookie("spa_manager_session", token)

        response = self.client.get("/admin-test")

        self.assertEqual(response.status_code, 403)
        self.assertIn("Forbidden", response.get_data(as_text=True))

    def test_missing_role_is_forbidden(self) -> None:
        self._write_legacy_user("legacy")
        self._sign_in("legacy")

        response = self.client.get("/admin-test")

        self.assertEqual(response.status_code, 403)

    def test_login_required_forbids_missing_or_unknown_role(self) -> None:
        self._write_legacy_user("no-role")
        self._write_legacy_user("odd-role", role="owner")
        for username in ("no-role", "odd-role"):
            with self.subTest(username=username):
                self._sign_in(username)

                self.assertEqual(self.client.get("/protected-test").status_code, 403)

    def test_bad_role_file_does_not_block_other_logins(self) -> None:
        self._write_legacy_user("odd-role", role="owner")
        self._create_user("manager", MANAGER)

        response = self.client.post(
            "/login",
            data={"username": "manager", "password": "test-password"},
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/dashboard")
        self.assertEqual(self.client.get("/protected-test").status_code, 200)

    def test_deleted_user_session_is_rejected(self) -> None:
        self._create_user("manager", MANAGER)
        staff = self._create_user("staff", USER)
        self._sign_in("staff")
        self.repository.delete_record("users", str(staff["id"]))

        for path in ("/protected-test", "/admin-test"):
            with self.subTest(path=path):
                self._sign_in("staff")

                response = self.client.get(path)

                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["Location"], "/login")

    def test_deleted_user_does_not_loop_between_login_and_dashboard(self) -> None:
        self._create_user("manager", MANAGER)
        for path in ("/dashboard", "/login"):
            with self.subTest(path=path):
                self._sign_in("staff")

                response = self.client.get(path, follow_redirects=True)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.request.path, "/login")

    def test_admin_role_is_authorized(self) -> None:
        repository = self.app.extensions["spa_manager"].repository
        repository.create_record(
            "users",
            {
                "username": "manager",
                "password_hash": hash_password("test-password"),
                "role": MANAGER,
            },
        )
        token, _ = self.session_store.create("manager")
        self.client.set_cookie("spa_manager_session", token)

        response = self.client.get("/admin-test")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(as_text=True), "admin authorized")

    def test_user_role_can_view_but_not_manage_records(self) -> None:
        repository = self.app.extensions["spa_manager"].repository
        repository.create_record(
            "users",
            {
                "username": "technician",
                "password_hash": hash_password("test-password"),
                "role": USER,
            },
        )
        token, _ = self.session_store.create("technician")
        self.client.set_cookie("spa_manager_session", token)

        self.assertEqual(self.client.get("/customers").status_code, 200)
        self.assertEqual(self.client.get("/visits").status_code, 200)
        self.assertEqual(self.client.get("/settings").status_code, 403)
        self.assertEqual(self.client.get("/customers/new").status_code, 403)
        self.assertEqual(
            self.client.post("/customers", data={}).status_code,
            403,
        )

    def test_http_error_handlers_render_user_facing_pages(self) -> None:
        expected_pages = (
            ("/error-400-test", 400, "Bad request"),
            ("/error-403-test", 403, "Forbidden"),
            ("/missing-test", 404, "Page not found"),
            ("/error-500-test", 500, "Server error"),
        )

        for path, status_code, heading in expected_pages:
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, status_code)
                self.assertIn(heading, response.get_data(as_text=True))


class ServerTests(unittest.TestCase):
    """Test server defaults and the waitress entry point."""

    def test_default_host_and_port(self) -> None:
        for config_file in (Path("missing.ini"), Path(__file__).resolve().parents[1] / "config.ini"):
            settings = load_settings(config_file, environment={})

            self.assertEqual((settings.host, settings.port), ("127.0.0.1", 5280))

    def test_main_serves_with_waitress_behind_local_proxy(self) -> None:
        flask_app = mock.MagicMock()
        settings = flask_app.config["SPA_MANAGER_APPLICATION"].settings
        settings.host, settings.port = "127.0.0.1", 5280
        with mock.patch("app.create_app", return_value=flask_app), mock.patch(
            "app.serve"
        ) as serve, mock.patch("builtins.print"):
            main()

        serve.assert_called_once_with(
            flask_app,
            host="127.0.0.1",
            port=5280,
            trusted_proxy="127.0.0.1",
            trusted_proxy_count=1,
            trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"},
            clear_untrusted_proxy_headers=True,
            max_request_body_size=MAX_REQUEST_BYTES,
        )


class LoginThrottleTests(unittest.TestCase):
    """Test per-address login throttling."""

    def setUp(self) -> None:
        clock = mock.patch("spa_manager_security.time.monotonic", return_value=1000.0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def _exhaust(self, throttle: LoginThrottle, client: str) -> None:
        for _attempt in range(LOGIN_ATTEMPT_LIMIT):
            self.assertTrue(throttle.allow(client))

    def test_limit_is_per_client(self) -> None:
        throttle = LoginThrottle()
        self._exhaust(throttle, "192.0.2.1")

        self.assertFalse(throttle.allow("192.0.2.1"))
        self.assertTrue(throttle.allow("192.0.2.2"))

    def test_ipv6_network_shares_one_limit(self) -> None:
        throttle = LoginThrottle()
        for host in range(LOGIN_ATTEMPT_LIMIT):
            self.assertTrue(throttle.allow(f"2001:db8:1:2::{host:x}"))

        self.assertFalse(throttle.allow("2001:db8:1:2:ffff::1"))
        self.assertTrue(throttle.allow("2001:db8:1:3::1"))
        throttle.clear("2001:db8:1:2::1")
        self.assertTrue(throttle.allow("2001:db8:1:2::2"))

    def test_attempts_expire_and_are_pruned(self) -> None:
        throttle = LoginThrottle()
        self._exhaust(throttle, "192.0.2.1")
        self.clock.return_value += LOGIN_WINDOW_SECONDS

        self.assertTrue(throttle.allow("192.0.2.2"))
        self.assertEqual(list(throttle._attempts), ["192.0.2.2"])
        self.assertTrue(throttle.allow("192.0.2.1"))

    def test_login_returns_429_before_hashing_and_success_resets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_directory = Path(temporary_directory)
            secret_manager = SecretManager.create(data_directory / ".secret-key")
            repository = SqliteRepository(data_directory, secret_manager)
            repository.create_record(
                "users",
                {
                    "username": "admin",
                    "password_hash": hash_password("test-password"),
                    "role": MANAGER,
                },
            )
            settings = load_settings(environment={})
            application = SpaManagerApplication(
                settings=settings,
                repository=repository,
                session_store=SessionStore(60),
                service_prices={},
            )
            client = create_app(application).test_client()

            def log_in(password: str) -> int:
                form = {"username": "admin", "password": password}
                status = client.post("/login", data=form).status_code
                client.delete_cookie("spa_manager_session")
                return status

            with mock.patch("spa_manager_views.verify_password", return_value=False):
                for _attempt in range(LOGIN_ATTEMPT_LIMIT - 1):
                    self.assertEqual(log_in("wrong"), 400)
            self.assertEqual(log_in("test-password"), 303)
            with mock.patch(
                "spa_manager_views.verify_password", return_value=False
            ) as verify:
                for _attempt in range(LOGIN_ATTEMPT_LIMIT):
                    self.assertEqual(log_in("wrong"), 400)
                self.assertEqual(log_in("test-password"), 429)
                self.assertEqual(verify.call_count, LOGIN_ATTEMPT_LIMIT)


if __name__ == "__main__":
    unittest.main()
