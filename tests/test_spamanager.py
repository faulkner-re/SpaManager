"""Focused tests for SpaManager JSON storage and security."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from spamanager_app import (
    ApplicationSettings,
    SpaManagerApplication,
    load_service_prices,
    make_server,
)
from spamanager_security import (
    SecretManager,
    SessionStore,
    hash_password,
    verify_password,
)
from spamanager_storage import (
    DataValidationError,
    JsonRepository,
)


class JsonRepositoryTests(unittest.TestCase):
    """Test file-backed domain persistence."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_directory = Path(self.temporary_directory.name) / "data"
        self.secret_manager = SecretManager.create(
            self.data_directory / ".secret-key",
            Fernet.generate_key().decode("ascii"),
        )
        self.repository = JsonRepository(
            self.data_directory,
            self.secret_manager,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_relational_records_and_visit_history(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"name": "Alex Customer", "phone": "555-0100"},
        )
        second_customer = self.repository.create_record(
            "customers",
            {"name": "Sam Customer", "phone": "555-0101"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "service_address": "123 Water Way",
                "gate_code": "Gate-123",
                "lockbox_code": "Lock-456",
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
                "water_readings": "pH 7.4",
                "chemical_notes": "Added chlorine",
                "work_notes": "Cleaned filter",
                "task_checklist": "Skim surface",
            },
        )

        self.repository.update_record(
            "properties",
            str(prop["id"]),
            {
                "customer_id": second_customer["id"],
                "service_address": "123 Water Way",
            },
        )

        loaded_visit = self.repository.get_record("visits", str(visit["id"]))
        loaded_property = self.repository.get_record("properties", str(prop["id"]))
        self.assertIsNotNone(loaded_visit)
        self.assertIsNotNone(loaded_property)
        self.assertEqual(str(visit["customer_id"]), str(customer["id"]))
        self.assertEqual(str(loaded_visit["customer_id"]), str(customer["id"]))
        self.assertEqual(str(loaded_property["customer_id"]), str(second_customer["id"]))
        self.assertEqual(loaded_property["gate_code"], "Gate-123")

    def test_sensitive_property_fields_are_encrypted_in_json(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"name": "Alex Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "service_address": "123 Water Way",
                "gate_code": "Gate-123",
                "lockbox_code": "Lock-456",
            },
        )
        record_path = self.data_directory / "properties" / f"{prop['id']}.json"
        raw_record = json.loads(record_path.read_text(encoding="utf-8"))

        self.assertNotIn("Gate-123", record_path.read_text(encoding="utf-8"))
        self.assertNotIn("Lock-456", record_path.read_text(encoding="utf-8"))
        self.assertTrue(raw_record["gate_code"].startswith("encrypted:v1:"))
        self.assertTrue(raw_record["lockbox_code"].startswith("encrypted:v1:"))

        loaded = self.repository.get_record("properties", str(prop["id"]))
        self.assertEqual(loaded["gate_code"], "Gate-123")
        self.assertEqual(loaded["lockbox_code"], "Lock-456")

    def test_malformed_json_is_reported(self) -> None:
        customer_directory = self.data_directory / "customers"
        (customer_directory / "broken.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(DataValidationError):
            self.repository.list_records("customers")

    def test_delete_blocked_by_child_record(self) -> None:
        customer = self.repository.create_record(
            "customers",
            {"name": "Alex Customer"},
        )
        prop = self.repository.create_record(
            "properties",
            {
                "customer_id": customer["id"],
                "service_address": "123 Water Way",
            },
        )
        with self.assertRaises(DataValidationError):
            self.repository.delete_record("customers", str(customer["id"]))
        self.repository.delete_record("properties", str(prop["id"]))
        self.assertIsNone(
            self.repository.get_record("properties", str(prop["id"]))
        )

    def test_password_hash_round_trip(self) -> None:
        password_hash = hash_password("test-password")
        self.assertTrue(verify_password("test-password", password_hash))
        self.assertFalse(verify_password("wrong-password", password_hash))
        self.assertNotIn("test-password", password_hash)

    def test_service_prices_load_from_sku_file(self) -> None:
        sku_file = Path(__file__).resolve().parents[1] / "sku.ini"
        prices = load_service_prices(sku_file)
        self.assertEqual(prices["HOURLY_SERVICE"], "25")
        self.assertEqual(prices["BASIC_SERVICE"], "75")


class HttpApplicationTests(unittest.TestCase):
    """Test the unauthenticated setup and authenticated smoke route."""

    def test_setup_login_and_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_directory = Path(temporary_directory) / "data"
            secret_manager = SecretManager.create(
                data_directory / ".secret-key",
                Fernet.generate_key().decode("ascii"),
            )
            repository = JsonRepository(data_directory, secret_manager)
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
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

            self.assertEqual(response.status, 200)
            self.assertIn("Welcome, admin", dashboard_body)
            self.assertIn("Customers", dashboard_body)


if __name__ == "__main__":
    unittest.main()
