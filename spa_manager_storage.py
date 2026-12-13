#!/usr/bin/env python3
"""JSON file storage for SpaManager records."""

from __future__ import annotations

import json
import math
import os
import re
import threading
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from spa_manager_security import SecretManager

SCHEMA_VERSION = 1

REMOVED_VISIT_FIELDS = frozenset(("water_readings", "chemical_notes"))
NOTE_MAX_LENGTH = 512
REFERRAL_SOURCES = frozenset(
    {
        "Cold Call",
        "Paper Ad",
        "Facebook",
        "Instagram",
        "Other",
    }
)
LEAD_STATUSES = frozenset(
    {
        "Lead",
        "Active Customer",
        "Inactive Customer",
        "Do Not Contact",
    }
)
BILLING_PREFERENCES = frozenset(
    {
        "Cash",
        "Check",
        "ACH",
        "Other",
    }
)
PREFERRED_CONTACT_METHODS = frozenset(
    {
        "Text",
        "Phone Call",
        "Email",
    }
)
VISIT_FREQUENCIES = frozenset(
    {
        "Weekly",
        "Bi-Weekly",
        "Monthly",
        "One Off",
    }
)
US_STATES = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
        "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
        "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
        "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
        "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    }
)
PRIMARY_SANITIZER_TYPES = frozenset(
    {
        "Bromine",
        "Chlorine",
        "Saltwater System",
        "Biguanide",
    }
)
SECONDARY_SANITIZER_TYPES = frozenset(
    {
        "UV-C Light",
        "OZone",
        "Mineral System",
    }
)
ENTITY_NAMES = frozenset(
    {
        "customers",
        "properties",
        "hot_tubs",
        "visits",
        "users",
    }
)


class DataValidationError(ValueError):
    """Raised when JSON data is malformed or violates the domain model."""


class JsonRepository:
    """Store one human-readable JSON file per record."""

    def __init__(self, data_directory: Path, secret_manager: SecretManager) -> None:
        self.data_directory = data_directory
        self.secret_manager = secret_manager
        self._directory_locks: dict[str, threading.RLock] = {}
        self._directory_locks_guard = threading.RLock()
        for entity_name in ENTITY_NAMES:
            (self.data_directory / entity_name).mkdir(parents=True, exist_ok=True)

    def list_records(self, entity_name: str) -> list[dict[str, object]]:
        """Load and validate every record in an entity collection.

        Args:
            entity_name: One of the supported JSON collection names.

        Returns:
            Records sorted by stable display fields.

        Raises:
            DataValidationError: If a file is malformed or fails validation.
        """
        self._validate_entity_name(entity_name)
        records: list[dict[str, object]] = []
        directory = self.data_directory / entity_name
        lock = self._get_directory_lock(entity_name)
        with lock:
            for record_path in sorted(directory.glob("*.json")):
                record = self._read_record_file(record_path)
                records.append(record)
        records.sort(
            key=lambda record: str(
                record.get("name")
                or f"{record.get('first_name', '')} {record.get('last_name', '')}".strip()
                or record.get("id")
                or ""
            )
        )
        return records

    def get_record(
        self,
        entity_name: str,
        record_id: str,
    ) -> Optional[dict[str, object]]:
        """Load one record by ID."""
        self._validate_entity_name(entity_name)
        record_path = self._record_path(entity_name, record_id)
        if not record_path.exists():
            return None
        lock = self._get_directory_lock(entity_name)
        with lock:
            return self._read_record_file(record_path)

    def create_record(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> dict[str, object]:
        """Create a record with generated ID and timestamps."""
        self._validate_entity_name(entity_name)
        now = _utc_timestamp()
        new_record = deepcopy(record)
        if entity_name == "visits":
            for field_name in REMOVED_VISIT_FIELDS:
                new_record.pop(field_name, None)
        if entity_name == "customers":
            new_record["preferred_contact_method"] = str(
                new_record.get("preferred_contact_method")
                or new_record.get("preferred_contact")
                or "Text"
            ).strip()
            new_record.pop("preferred_contact", None)
        new_record["id"] = str(uuid.uuid4())
        new_record["schema_version"] = SCHEMA_VERSION
        new_record["created_at"] = now
        new_record["updated_at"] = now
        self._validate_relationships(entity_name, new_record)
        self._write_record(entity_name, new_record)
        return deepcopy(new_record)

    def update_record(
        self,
        entity_name: str,
        record_id: str,
        changes: dict[str, object],
    ) -> dict[str, object]:
        """Update one record while preserving immutable IDs and timestamps."""
        self._validate_entity_name(entity_name)
        existing = self.get_record(entity_name, record_id)
        if existing is None:
            raise KeyError(f"{entity_name} record not found: {record_id}")
        updated = deepcopy(existing)
        updated.update(deepcopy(changes))
        if entity_name == "visits":
            for field_name in REMOVED_VISIT_FIELDS:
                updated.pop(field_name, None)
        if entity_name == "customers":
            updated["preferred_contact_method"] = str(
                updated.get("preferred_contact_method")
                or updated.get("preferred_contact")
                or "Text"
            ).strip()
            updated.pop("preferred_contact", None)
        updated.pop("_legacy_customer_format", None)
        updated["id"] = record_id
        updated["schema_version"] = SCHEMA_VERSION
        updated["updated_at"] = _utc_timestamp()
        self._validate_relationships(entity_name, updated)
        self._write_record(entity_name, updated)
        return deepcopy(updated)

    def delete_record(self, entity_name: str, record_id: str) -> None:
        """Delete a record after checking required child relationships."""
        self._validate_entity_name(entity_name)
        record = self.get_record(entity_name, record_id)
        if record is None:
            raise KeyError(f"{entity_name} record not found: {record_id}")
        self._validate_delete(entity_name, record_id)
        record_path = self._record_path(entity_name, record_id)
        lock = self._get_directory_lock(entity_name)
        with lock:
            record_path.unlink(missing_ok=True)

    def has_users(self) -> bool:
        """Return whether at least one user record exists."""
        return bool(self.list_records("users"))

    def find_user(self, username: str) -> Optional[dict[str, object]]:
        """Find a user by exact username."""
        for user in self.list_records("users"):
            if str(user.get("username", "")) == username:
                return user
        return None

    def _read_record_file(self, record_path: Path) -> dict[str, object]:
        """Read and validate one JSON record file."""
        try:
            with record_path.open("r", encoding="utf-8") as record_file:
                record = json.load(record_file)
        except json.JSONDecodeError as error:
            raise DataValidationError(
                f"Malformed JSON in {record_path.name}: {error.msg}"
            ) from error
        if not isinstance(record, dict):
            raise DataValidationError(
                f"{record_path.name} must contain a JSON object"
            )
        entity_name = record_path.parent.name
        if entity_name == "visits":
            for field_name in REMOVED_VISIT_FIELDS:
                record.pop(field_name, None)
        if record.get("schema_version") != SCHEMA_VERSION:
            raise DataValidationError(
                f"{record_path.name} has unsupported schema_version"
            )
        record_id = record.get("id")
        if not isinstance(record_id, str) or not record_id:
            raise DataValidationError(f"{record_path.name} has no valid id")
        if entity_name == "customers":
            record = _normalize_customer_record(record)
        elif entity_name == "properties":
            record = _normalize_property_record(record)
        elif entity_name == "hot_tubs":
            record = _normalize_hot_tub_record(record)
        self._validate_record(entity_name, record)
        self._validate_relationships(entity_name, record)
        decrypted_record = self._decrypt_sensitive_fields(entity_name, record)
        if entity_name == "properties":
            return _normalize_property_record(decrypted_record)
        return decrypted_record

    def _write_record(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> None:
        """Validate and atomically write one JSON record."""
        if entity_name == "visits":
            for field_name in REMOVED_VISIT_FIELDS:
                record.pop(field_name, None)
        record_id = str(record["id"])
        self._validate_record(entity_name, record)
        stored_record = self._encrypt_sensitive_fields(entity_name, record)
        if entity_name == "hot_tubs":
            stored_record = _normalize_hot_tub_record(stored_record)
        record_path = self._record_path(entity_name, record_id)
        lock = self._get_directory_lock(entity_name)
        with lock:
            with self._file_lock(record_path.with_suffix(".lock")):
                temporary_path = record_path.with_name(
                    f".{record_path.name}.{uuid.uuid4().hex}.tmp"
                )
                try:
                    with temporary_path.open("w", encoding="utf-8") as record_file:
                        json.dump(
                            stored_record,
                            record_file,
                            indent=2,
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        record_file.write("\n")
                        record_file.flush()
                        os.fsync(record_file.fileno())
                    os.replace(temporary_path, record_path)
                finally:
                    temporary_path.unlink(missing_ok=True)

    def _validate_entity_name(self, entity_name: str) -> None:
        """Validate a supported collection name."""
        if entity_name not in ENTITY_NAMES:
            raise DataValidationError(f"Unsupported entity: {entity_name}")

    def _record_path(self, entity_name: str, record_id: str) -> Path:
        """Return the safe path for a record ID."""
        if not record_id or "/" in record_id or "\\" in record_id:
            raise DataValidationError("Invalid record id")
        return self.data_directory / entity_name / f"{record_id}.json"

    def _validate_record(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> None:
        """Validate required fields for an entity."""
        note_fields = {
            "customers": ("notes",),
            "properties": ("notes", "pets_note", "water_access_note", "power_access_note"),
            "hot_tubs": ("notes",),
            "visits": (
                "work_notes",
                "task_checklist",
            ),
        }.get(entity_name, ())
        for note_field in note_fields:
            note_value = record.get(note_field)
            if note_value not in ("", None):
                if not isinstance(note_value, str):
                    raise DataValidationError(f"{note_field} must be text")
                if len(note_value) > NOTE_MAX_LENGTH:
                    raise DataValidationError(
                        f"{note_field} must be 512 characters or fewer"
                    )
        if entity_name == "customers":
            self._require_text(record, "first_name")
            if not record.pop("_legacy_customer_format", False):
                self._require_text(record, "last_name")
            phone = record.get("phone")
            if phone is not None and phone != "":
                if not isinstance(phone, str) or not _is_valid_phone(phone):
                    raise DataValidationError("Phone Number is invalid")
            email = record.get("email")
            if email is not None and email != "":
                if not isinstance(email, str) or not _is_valid_email(email):
                    raise DataValidationError("Email is invalid")
            referral_source = record.get("referral_source")
            if referral_source not in ("", None) and referral_source not in REFERRAL_SOURCES:
                raise DataValidationError("Referral Source is invalid")
            lead_status = record.get("lead_status")
            if lead_status not in ("", None) and lead_status not in LEAD_STATUSES:
                raise DataValidationError("Lead Status is invalid")
            billing_preference = record.get("billing_preference")
            if billing_preference not in ("", None) and billing_preference not in BILLING_PREFERENCES:
                raise DataValidationError("Billing Preference is invalid")
            preferred_contact_method = record.get("preferred_contact_method")
            if preferred_contact_method not in ("", None) and preferred_contact_method not in PREFERRED_CONTACT_METHODS:
                raise DataValidationError("Preferred Contact Method is invalid")
            start_date = record.get("start_date")
            if start_date not in ("", None):
                if not isinstance(start_date, str) or not _is_valid_iso_date(start_date):
                    raise DataValidationError("Start Date is invalid")
        elif entity_name == "properties":
            self._require_text(record, "customer_id")
            site_nickname = record.get("site_nickname")
            if site_nickname is not None and not isinstance(site_nickname, str):
                raise DataValidationError("Site Nickname must be text")
            visit_frequency = record.get("visit_frequency")
            if visit_frequency not in ("", None) and visit_frequency not in VISIT_FREQUENCIES:
                raise DataValidationError("Visit Frequency is invalid")
            if not record.pop("_legacy_property_format", False):
                self._require_text(record, "street_address")
                self._require_text(record, "city")
            state = record.get("state")
            if state not in ("", None) and state not in US_STATES:
                raise DataValidationError("State is invalid")
            zip_code = record.get("zip_code")
            if zip_code not in ("", None):
                if not isinstance(zip_code, str) or not re.fullmatch(
                    r"\d{5}(?:-\d{4})?",
                    zip_code,
                ):
                    raise DataValidationError("ZIP is invalid")
            for field_name in ("pets", "water_access", "power_access"):
                value = record.get(field_name)
                if value not in (None, True, False, "") and not isinstance(value, str):
                    raise DataValidationError(f"{field_name} must be a checkbox value")
                note_name = f"{field_name}_note"
                note = record.get(note_name)
                if note is not None:
                    if not isinstance(note, str):
                        raise DataValidationError(f"{note_name} must be text")
                    if len(note) > 120:
                        raise DataValidationError(f"{note_name} must be 120 characters or fewer")
        elif entity_name == "hot_tubs":
            self._require_text(record, "property_id")
            tub_nickname = record.get("tub_nickname")
            if tub_nickname is not None and not isinstance(tub_nickname, str):
                raise DataValidationError("Tub Nickname must be text")
            primary_sanitizer = record.get("primary_sanitizer_type")
            if primary_sanitizer not in ("", None) and primary_sanitizer not in PRIMARY_SANITIZER_TYPES:
                raise DataValidationError("Primary Sanitizer Type is invalid")
            secondary_sanitizers = record.get("secondary_sanitizers", [])
            if not isinstance(secondary_sanitizers, list):
                raise DataValidationError("Secondary Sanitizer Types must be a list")
            if any(
                sanitizer not in SECONDARY_SANITIZER_TYPES
                for sanitizer in secondary_sanitizers
            ):
                raise DataValidationError("Secondary Sanitizer Type is invalid")
            for dimension_name in (
                "cover_width_inches",
                "cover_height_inches",
                "cover_depth_inches",
            ):
                dimension_value = record.get(dimension_name)
                if dimension_value not in ("", None):
                    if not isinstance(dimension_value, str):
                        raise DataValidationError(
                            f"{dimension_name} must be an inch value"
                        )
                    try:
                        numeric_dimension = float(dimension_value)
                    except ValueError as error:
                        raise DataValidationError(
                            f"{dimension_name} must be an inch value"
                        ) from error
                    if numeric_dimension < 0.0:
                        raise DataValidationError(
                            f"{dimension_name} must be a positive inch value"
                        )
        elif entity_name == "visits":
            self._require_text(record, "hot_tub_id")
            self._require_text(record, "property_id")
            self._require_text(record, "customer_id")
            self._require_text(record, "date")
            service_sku = record.get("service_sku")
            if service_sku not in ("", None):
                if not isinstance(service_sku, str):
                    raise DataValidationError("Service/SKU must be text")
            billable_value = record.get("billable_value")
            if billable_value not in ("", None):
                if isinstance(billable_value, bool) or not isinstance(
                    billable_value,
                    (int, float),
                ):
                    raise DataValidationError("Billable Value must be numeric")
                if not math.isfinite(float(billable_value)) or float(billable_value) < 0.0:
                    raise DataValidationError("Billable Value must be positive")
            if service_sku not in ("", None) and billable_value in ("", None):
                raise DataValidationError("Billable Value is required for a service/SKU")
            if billable_value not in ("", None) and service_sku in ("", None):
                raise DataValidationError("Service/SKU is required for a billable value")
            visit_date = record.get("date")
            if not isinstance(visit_date, str) or not _is_valid_iso_date(visit_date):
                raise DataValidationError("Visit Date is invalid")
            visit_time = record.get("time")
            if visit_time not in ("", None):
                if not isinstance(visit_time, str) or not re.fullmatch(
                    r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",
                    visit_time,
                ):
                    raise DataValidationError("Visit Time is invalid")
            ph_value = record.get("ph_value")
            if ph_value not in ("", None):
                if not isinstance(ph_value, str):
                    raise DataValidationError("pH Value is invalid")
                try:
                    numeric_ph = float(ph_value)
                except ValueError as error:
                    raise DataValidationError("pH Value is invalid") from error
                if numeric_ph < 0.0 or numeric_ph > 14.0:
                    raise DataValidationError("pH Value is invalid")
            chemistry_ranges = {
                "free_chlorine": (0.0, None),
                "total_chlorine": (0.0, None),
                "total_alkalinity": (0.0, None),
                "water_temperature": (-50.0, 220.0),
                "calcium_hardness": (0.0, None),
            }
            for field_name, (minimum_value, maximum_value) in chemistry_ranges.items():
                field_value = record.get(field_name)
                if field_value in ("", None):
                    continue
                if not isinstance(field_value, str):
                    raise DataValidationError(f"{field_name} must be numeric")
                try:
                    numeric_value = float(field_value)
                except ValueError as error:
                    raise DataValidationError(f"{field_name} must be numeric") from error
                if not math.isfinite(numeric_value):
                    raise DataValidationError(f"{field_name} must be numeric")
                if numeric_value < minimum_value:
                    raise DataValidationError(f"{field_name} is below the allowed range")
                if maximum_value is not None and numeric_value > maximum_value:
                    raise DataValidationError(f"{field_name} is above the allowed range")
        elif entity_name == "users":
            self._require_text(record, "username")
            self._require_text(record, "password_hash")

    def _validate_relationships(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> None:
        """Verify foreign-key relationships that the JSON files express."""
        if entity_name == "properties":
            customer_id = str(record["customer_id"])
            if self.get_record("customers", customer_id) is None:
                raise DataValidationError("Property references an unknown customer")
        elif entity_name == "hot_tubs":
            property_id = str(record["property_id"])
            if self.get_record("properties", property_id) is None:
                raise DataValidationError("Hot tub references an unknown property")
        elif entity_name == "visits":
            for relationship_name in ("customer_id", "property_id", "hot_tub_id"):
                relationship_id = str(record[relationship_name])
                target_entity = {
                    "customer_id": "customers",
                    "property_id": "properties",
                    "hot_tub_id": "hot_tubs",
                }[relationship_name]
                if self.get_record(target_entity, relationship_id) is None:
                    raise DataValidationError(
                        f"Visit references an unknown {relationship_name}"
                    )

    def _validate_delete(self, entity_name: str, record_id: str) -> None:
        """Prevent deleting a record that still has required children."""
        relationship_targets = {
            "customers": ("properties", "customer_id"),
            "properties": ("hot_tubs", "property_id"),
            "hot_tubs": ("visits", "hot_tub_id"),
        }
        if entity_name not in relationship_targets:
            return
        child_entity, relationship_field = relationship_targets[entity_name]
        for child in self.list_records(child_entity):
            if str(child.get(relationship_field)) == record_id:
                raise DataValidationError(
                    f"Cannot delete {entity_name[:-1]} while child records exist"
                )

    def _encrypt_sensitive_fields(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> dict[str, object]:
        """Return a copy with encrypted property access fields."""
        stored = deepcopy(record)
        if entity_name != "properties":
            return stored
        for legacy_field_name in ("gate_code", "lockbox_code"):
            stored.pop(legacy_field_name, None)
        access_code = stored.get("access_code")
        if isinstance(access_code, str) and access_code:
            stored["access_code"] = self.secret_manager.encrypt(access_code)
        return stored

    def _decrypt_sensitive_fields(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> dict[str, object]:
        """Return a copy with decrypted property access fields."""
        loaded = deepcopy(record)
        if entity_name != "properties":
            return loaded
        access_code = loaded.get("access_code")
        if isinstance(access_code, str) and access_code:
            loaded["access_code"] = self.secret_manager.decrypt(access_code)
        for legacy_field_name in ("gate_code", "lockbox_code"):
            legacy_value = loaded.get(legacy_field_name)
            if isinstance(legacy_value, str) and legacy_value:
                loaded[legacy_field_name] = self.secret_manager.decrypt(legacy_value)
        return loaded

    @staticmethod
    def _require_text(record: dict[str, object], field_name: str) -> None:
        """Require a non-empty text field."""
        value = record.get(field_name)
        if not isinstance(value, str) or not value.strip():
            raise DataValidationError(f"{field_name} is required")

    def _get_directory_lock(self, entity_name: str) -> threading.RLock:
        """Return an in-process lock for an entity directory."""
        with self._directory_locks_guard:
            lock = self._directory_locks.get(entity_name)
            if lock is None:
                lock = threading.RLock()
                self._directory_locks[entity_name] = lock
            return lock

    @contextmanager
    def _file_lock(self, lock_path: Path) -> Iterator[None]:
        """Serialize writes to one record on Windows or POSIX."""
        lock_path.touch(exist_ok=True)
        with lock_path.open("r+", encoding="ascii") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                if lock_file.read(1) == "":
                    lock_file.write("\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _utc_timestamp() -> str:
    """Return an ISO-8601 UTC timestamp."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_customer_record(record: dict[str, object]) -> dict[str, object]:
    """Normalize legacy customer records in memory."""
    normalized = deepcopy(record)
    has_first_name = "first_name" in normalized
    has_last_name = "last_name" in normalized
    if not has_first_name and not has_last_name:
        normalized["_legacy_customer_format"] = True
    first_name = str(normalized.get("first_name", "")).strip()
    last_name = str(normalized.get("last_name", "")).strip()
    if not first_name and not last_name:
        legacy_name = str(normalized.get("name", "")).strip()
        name_parts = legacy_name.rsplit(" ", 1)
        if len(name_parts) == 2:
            first_name = name_parts[0].strip()
            last_name = name_parts[1].strip()
        elif len(name_parts) == 1:
            first_name = name_parts[0].strip()
            last_name = ""
    normalized["first_name"] = first_name
    normalized["last_name"] = last_name
    normalized["name"] = f"{first_name} {last_name}".strip()
    normalized["lead_status"] = str(
        normalized.get("lead_status")
        or normalized.get("status")
        or ""
    ).strip()
    normalized["preferred_contact_method"] = str(
        normalized.get("preferred_contact_method")
        or normalized.get("preferred_contact")
        or "Text"
    ).strip()
    return normalized


def _normalize_hot_tub_record(record: dict[str, object]) -> dict[str, object]:
    """Normalize legacy hot-tub cover size fields."""
    normalized = deepcopy(record)
    normalized["tub_nickname"] = str(normalized.get("tub_nickname", "")).strip()
    normalized["primary_sanitizer_type"] = str(
        normalized.get("primary_sanitizer_type")
        or normalized.get("sanitizer_type")
        or ""
    ).strip()
    secondary_sanitizers = normalized.get("secondary_sanitizers", [])
    if not isinstance(secondary_sanitizers, list):
        secondary_sanitizers = []
    normalized["secondary_sanitizers"] = [
        sanitizer
        for sanitizer in secondary_sanitizers
        if sanitizer in SECONDARY_SANITIZER_TYPES
    ]
    for dimension_name in (
        "cover_width_inches",
        "cover_height_inches",
        "cover_depth_inches",
    ):
        normalized[dimension_name] = str(normalized.get(dimension_name, "")).strip()
    return normalized


def _normalize_property_record(record: dict[str, object]) -> dict[str, object]:
    """Normalize legacy property access fields in memory."""
    normalized = deepcopy(record)
    normalized["site_nickname"] = str(normalized.get("site_nickname", "")).strip()
    has_structured_address = "street_address" in normalized
    if not has_structured_address:
        normalized["_legacy_property_format"] = True
    street_address = str(normalized.get("street_address", "")).strip()
    if not street_address:
        street_address = str(normalized.get("service_address", "")).strip()
    normalized["street_address"] = street_address
    normalized["street_address_2"] = str(normalized.get("street_address_2", "")).strip()
    normalized["city"] = str(normalized.get("city", "")).strip()
    normalized["state"] = str(normalized.get("state", "WA") or "WA").strip() or "WA"
    normalized["zip_code"] = str(normalized.get("zip_code", "")).strip()
    access_code = str(normalized.get("access_code", "")).strip()
    if not access_code:
        gate_code = str(normalized.get("gate_code", "")).strip()
        lockbox_code = str(normalized.get("lockbox_code", "")).strip()
        access_code = gate_code or lockbox_code
    normalized["access_code"] = access_code
    normalized.pop("gate_code", None)
    normalized.pop("lockbox_code", None)
    for field_name in ("pets", "water_access", "power_access"):
        note_name = f"{field_name}_note"
        value = normalized.get(field_name)
        if isinstance(value, bool):
            normalized[field_name] = value
            if not value:
                normalized[note_name] = ""
        elif isinstance(value, str):
            legacy_note = value.strip()
            normalized[field_name] = bool(legacy_note)
            normalized[note_name] = legacy_note
        else:
            normalized[field_name] = False
            normalized[note_name] = ""
    return normalized


def _is_valid_phone(phone: str) -> bool:
    """Return whether a phone value contains 7 to 15 digits."""
    digits = re.sub(r"\D", "", phone)
    allowed_characters = re.fullmatch(r"[0-9+(). -]+", phone)
    return allowed_characters is not None and 7 <= len(digits) <= 15


def _is_valid_email(email: str) -> bool:
    """Return whether an email value passes a basic format check."""
    return re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) is not None


def _is_valid_iso_date(date_value: str) -> bool:
    """Return whether a date value is a valid ISO-8601 date."""
    try:
        datetime.strptime(date_value, "%Y-%m-%d")
        return True
    except ValueError:
        return False
