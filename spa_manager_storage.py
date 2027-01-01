#!/usr/bin/env python3
"""
SQLite storage for SpaManager records.
"""

from __future__ import annotations

import calendar
import json
import math
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

from spa_manager_security import USER_ROLES, SecretManager

SCHEMA_VERSION = 1
DATABASE_FILE = "spa_manager.db"
RECORD_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")

NOTE_MAX_LENGTH = 512
# spa_manager-backup.service skips its run while this file exists in the data
# directory. Keep the name in sync with ConditionPathExists in that unit.
BACKUPS_DISABLED_FILE = ".backups-disabled"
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
# "One Off" is left out on purpose: it never repeats.
WEEKLY_INTERVAL_DAYS = {"Weekly": 7, "Bi-Weekly": 14}
MONTHLY_FREQUENCY = "Monthly"
VISIT_SCHEDULED = "Scheduled"
VISIT_COMPLETED = "Completed"
# Closed visits keep the name of a deleted user. Any other status is open.
CLOSED_VISIT_STATUSES = (VISIT_COMPLETED, "Cancelled")
US_STATES = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
        "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
        "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
        "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
        "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    }
)
# Stored in the hot_tubs collection, which predates pools and fountains. Records
# without a type are hot tubs.
DEFAULT_EQUIPMENT_TYPE = "Hot Tub"
EQUIPMENT_TYPES = (DEFAULT_EQUIPMENT_TYPE, "Pool", "Fountain")
COVERED_EQUIPMENT_TYPES = (DEFAULT_EQUIPMENT_TYPE, "Pool")
COVER_FIELDS = ("cover_width_inches", "cover_height_inches", "cover_depth_inches")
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

# Each record is one JSON document, so a new field needs no table change. SQLite
# derives the link columns from it, so they cannot disagree with the document.
DATABASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY NOT NULL,
    record TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS properties (
    id TEXT PRIMARY KEY NOT NULL,
    record TEXT NOT NULL,
    customer_id TEXT NOT NULL REFERENCES customers (id)
        GENERATED ALWAYS AS (json_extract(record, '$.customer_id')) STORED
);
CREATE TABLE IF NOT EXISTS hot_tubs (
    id TEXT PRIMARY KEY NOT NULL,
    record TEXT NOT NULL,
    property_id TEXT NOT NULL REFERENCES properties (id)
        GENERATED ALWAYS AS (json_extract(record, '$.property_id')) STORED
);
CREATE TABLE IF NOT EXISTS visits (
    id TEXT PRIMARY KEY NOT NULL,
    record TEXT NOT NULL,
    customer_id TEXT NOT NULL REFERENCES customers (id)
        GENERATED ALWAYS AS (json_extract(record, '$.customer_id')) STORED,
    property_id TEXT NOT NULL REFERENCES properties (id)
        GENERATED ALWAYS AS (json_extract(record, '$.property_id')) STORED,
    hot_tub_id TEXT NOT NULL REFERENCES hot_tubs (id)
        GENERATED ALWAYS AS (json_extract(record, '$.hot_tub_id')) STORED
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY NOT NULL,
    record TEXT NOT NULL,
    username TEXT NOT NULL
        GENERATED ALWAYS AS (json_extract(record, '$.username')) STORED
);
CREATE INDEX IF NOT EXISTS properties_customer_id ON properties (customer_id);
CREATE INDEX IF NOT EXISTS hot_tubs_property_id ON hot_tubs (property_id);
CREATE INDEX IF NOT EXISTS visits_customer_id ON visits (customer_id);
CREATE INDEX IF NOT EXISTS visits_property_id ON visits (property_id);
CREATE INDEX IF NOT EXISTS visits_hot_tub_id ON visits (hot_tub_id);
CREATE INDEX IF NOT EXISTS users_username ON users (username);
"""

class DataValidationError(ValueError):
    """Raised when a record is malformed or violates the domain model."""

def has_unmigrated_json(data_directory: Path) -> bool:
    """Return whether old JSON records exist without a database."""
    if (data_directory / DATABASE_FILE).exists():
        return False
    return any(
        record_path
        for entity_name in ENTITY_NAMES
        for record_path in (data_directory / entity_name).glob("*.json")
    )

class SqliteRepository:
    """Store records in one SQLite database file.

    Every operation opens its own connection, so request threads share none.
    """

    def __init__(self, data_directory: Path, secret_manager: SecretManager) -> None:
        self.data_directory = data_directory
        self.secret_manager = secret_manager
        self.data_directory.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(DATABASE_SCHEMA)

    def list_records(self, entity_name: str) -> list[dict[str, object]]:
        """Load and validate every record in an entity collection.
        Args:
            entity_name: One of the supported collection names.
        Returns:
            Records sorted by stable display fields.
        Raises:
            DataValidationError: If a record is malformed or fails validation.
        """
        self._validate_entity_name(entity_name)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"SELECT id, record FROM {entity_name} ORDER BY id"
            ).fetchall()
        records = [
            self._parse_record(entity_name, row_id, record_text)
            for row_id, record_text in rows
        ]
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
        """Load one record by ID. A malformed ID is treated as not found."""
        self._validate_entity_name(entity_name)
        with closing(self._connect()) as connection:
            return self._load_record(connection, entity_name, record_id)

    def create_record(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> dict[str, object]:
        """Create a record with generated ID and timestamps."""
        self._validate_entity_name(entity_name)
        with self._transaction() as connection:
            return self._create(connection, entity_name, record)

    def _create(
        self,
        connection: sqlite3.Connection,
        entity_name: str,
        record: dict[str, object],
    ) -> dict[str, object]:
        """Create a record inside the caller's transaction."""
        now = _utc_timestamp()
        new_record = deepcopy(record)
        if entity_name == "customers":
            new_record["preferred_contact_method"] = str(
                new_record.get("preferred_contact_method") or "Text"
            ).strip()
        new_record["id"] = str(uuid.uuid4())
        new_record["schema_version"] = SCHEMA_VERSION
        new_record["created_at"] = now
        new_record["updated_at"] = now
        self._validate_relationships(connection, entity_name, new_record)
        self._write_record(connection, entity_name, new_record)
        return deepcopy(new_record)

    def update_record(
        self,
        entity_name: str,
        record_id: str,
        changes: dict[str, object],
    ) -> dict[str, object]:
        """Update one record while preserving immutable IDs and timestamps."""
        self._validate_entity_name(entity_name)
        with self._transaction() as connection:
            existing = self._load_record(connection, entity_name, record_id)
            if existing is None:
                raise KeyError(f"{entity_name} record not found: {record_id}")
            return self._update(connection, entity_name, existing, changes)

    def _update(
        self,
        connection: sqlite3.Connection,
        entity_name: str,
        existing: dict[str, object],
        changes: dict[str, object],
    ) -> dict[str, object]:
        """Save changes to a loaded record inside the caller's transaction."""
        updated = deepcopy(existing)
        updated.update(deepcopy(changes))
        if entity_name == "customers":
            updated["preferred_contact_method"] = str(
                updated.get("preferred_contact_method") or "Text"
            ).strip()
        updated["id"] = existing["id"]
        updated["schema_version"] = SCHEMA_VERSION
        updated["updated_at"] = _utc_timestamp()
        self._validate_relationships(connection, entity_name, updated)
        self._write_record(connection, entity_name, updated)
        return deepcopy(updated)

    def save_visit(
        self,
        record_id: str,
        fields: dict[str, object],
        today: str,
    ) -> bool:
        """Create or update a visit, and schedule the next one when completed.

        The assigned user must exist. A closed visit may keep a deleted user's
        name, but loses it when reopened.

        Args:
            record_id: The visit to update, or an empty string to create one.
            fields: The visit's fields. An update keeps its first timestamp.
            today: The current local ISO date. The next visit is always later.

        Returns:
            Whether a next visit was created.

        Raises:
            KeyError: If the visit to update does not exist.
            DataValidationError: If a field or link is invalid.
        """
        with self._transaction() as connection:
            existing: dict[str, object] = {}
            if record_id:
                existing = self._load_record(connection, "visits", record_id) or {}
                if not existing:
                    raise KeyError("Visit not found")
                timestamp = existing.get("timestamp") or fields.get("timestamp")
                fields = {**fields, "timestamp": timestamp}
            assigned_to = self._visit_assignee(connection, existing, fields)
            fields = {**fields, "assigned_to": assigned_to}
            if existing:
                visit = self._update(connection, "visits", existing, fields)
            else:
                visit = self._create(connection, "visits", fields)
            just_completed = (
                visit.get("status") == VISIT_COMPLETED
                and existing.get("status") != VISIT_COMPLETED
                # Set once, so reopening and completing again adds nothing.
                and not visit.get("next_visit_id")
            )
            if not just_completed:
                return False
            # A technician may enter the day the work was done while completing.
            # The saved date is the scheduled one, and the schedule follows it.
            return self._schedule_next_visit(
                connection,
                visit,
                str(existing.get("date") or visit["date"]),
                str(existing.get("time") or visit.get("time") or ""),
                today,
            )

    def _visit_assignee(
        self,
        connection: sqlite3.Connection,
        existing: dict[str, object],
        fields: dict[str, object],
    ) -> str:
        """Return the username to save on a visit, or an empty string."""
        current = str(existing.get("assigned_to") or "")
        username = str(fields.get("assigned_to", current) or "")
        if not username or self._username_exists(connection, username):
            return username
        if username != current:
            raise DataValidationError("Assigned user not found")
        status = fields.get("status", existing.get("status"))
        return username if status in CLOSED_VISIT_STATUSES else ""

    def _username_exists(self, connection: sqlite3.Connection, username: str) -> bool:
        """Return whether a user has exactly this username."""
        row = connection.execute(
            "SELECT 1 FROM users WHERE username = ? LIMIT 1", (username,)
        ).fetchone()
        return row is not None

    def _schedule_next_visit(
        self,
        connection: sqlite3.Connection,
        visit: dict[str, object],
        scheduled_date: str,
        scheduled_time: str,
        today: str,
    ) -> bool:
        """Create the visit that follows a completed one, if it repeats.

        An open visit already due by then takes its place. Otherwise an extra
        visit between two scheduled ones would start a second schedule.
        """
        prop = self._load_record(connection, "properties", str(visit["property_id"])) or {}
        done_by = max(today, str(visit["date"]))
        next_date = _next_visit_date(
            scheduled_date, str(prop.get("visit_frequency") or ""), done_by
        )
        if not next_date:
            return False
        row = connection.execute(
            "SELECT id FROM visits WHERE hot_tub_id = ? AND id != ? "
            "AND json_extract(record, '$.status') IN ('Scheduled', 'In progress') "
            "AND json_extract(record, '$.date') > ? AND json_extract(record, '$.date') <= ? "
            "ORDER BY json_extract(record, '$.date') LIMIT 1",
            (visit["hot_tub_id"], visit["id"], done_by, next_date),
        ).fetchone()
        if row is not None:
            next_visit_id = row[0]
        else:
            next_visit = {
                name: visit.get(name, "")
                for name in (
                    "hot_tub_id", "property_id", "customer_id", "service_sku", "billable_value"
                )
            }
            assigned_to = str(visit.get("assigned_to") or "")
            if not self._username_exists(connection, assigned_to):
                assigned_to = ""
            next_visit.update(
                assigned_to=assigned_to,
                date=next_date,
                time=scheduled_time,
                status=VISIT_SCHEDULED,
                timestamp=_utc_timestamp(),
            )
            next_visit_id = self._create(connection, "visits", next_visit)["id"]
        self._update(connection, "visits", visit, {"next_visit_id": next_visit_id})
        return row is None

    def delete_record(self, entity_name: str, record_id: str) -> None:
        """Delete a record after checking required child relationships."""
        self._validate_entity_name(entity_name)
        with self._transaction() as connection:
            if self._load_record(connection, entity_name, record_id) is None:
                raise KeyError(f"{entity_name} record not found: {record_id}")
            self._validate_delete(connection, entity_name, record_id)
            if entity_name == "users":
                connection.execute(
                    "UPDATE visits SET record = "
                    "json_set(record, '$.assigned_to', '', '$.updated_at', ?) "
                    "WHERE json_extract(record, '$.assigned_to') = "
                    "(SELECT username FROM users WHERE id = ?) "
                    "AND coalesce(json_extract(record, '$.status'), '') NOT IN (?, ?)",
                    (_utc_timestamp(), record_id, *CLOSED_VISIT_STATUSES),
                )
            connection.execute(f"DELETE FROM {entity_name} WHERE id = ?", (record_id,))

    def backups_enabled(self) -> bool:
        """Return whether the daily backup job is allowed to run."""
        return not (self.data_directory / BACKUPS_DISABLED_FILE).exists()

    def set_backups_enabled(self, enabled: bool) -> None:
        """Allow or block the daily backup job.

        Args:
            enabled: True to let the job run, False to make systemd skip it.

        Raises:
            OSError: If the flag file cannot be created or removed.
        """
        flag_path = self.data_directory / BACKUPS_DISABLED_FILE
        if enabled:
            flag_path.unlink(missing_ok=True)
        else:
            flag_path.touch()

    def has_users(self) -> bool:
        """Return whether at least one user record exists."""
        with closing(self._connect()) as connection:
            return connection.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def list_usernames(self) -> list[str]:
        """Return every username, without loading the user records."""
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT username FROM users").fetchall()
        return sorted((username for (username,) in rows), key=str.casefold)

    def find_user(self, username: str) -> Optional[dict[str, object]]:
        """Find a user by exact username."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT id, record FROM users WHERE username = ? ORDER BY id LIMIT 1",
                (username,),
            ).fetchone()
        if row is None:
            return None
        return self._parse_record("users", *row)

    def _connect(self) -> sqlite3.Connection:
        """Open a connection that enforces relationships. The caller closes it."""
        connection = sqlite3.connect(
            self.data_directory / DATABASE_FILE,
            isolation_level=None,
        )
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a block as the only writer and commit it if nothing raises.

        Closing the connection without a commit rolls the changes back.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")

    def _load_record(
        self,
        connection: sqlite3.Connection,
        entity_name: str,
        record_id: str,
    ) -> Optional[dict[str, object]]:
        """Load one record by ID on an open connection."""
        if RECORD_ID_PATTERN.fullmatch(record_id) is None:
            return None
        row = connection.execute(
            f"SELECT id, record FROM {entity_name} WHERE id = ?",
            (record_id,),
        ).fetchone()
        if row is None:
            return None
        return self._parse_record(entity_name, *row)

    def _parse_record(
        self,
        entity_name: str,
        row_id: str,
        record_text: str,
    ) -> dict[str, object]:
        """Parse, validate, and decrypt one stored record."""
        record = self._validate_stored_record(entity_name, row_id, record_text)
        decrypted_record = self._decrypt_sensitive_fields(entity_name, record)
        if entity_name == "properties":
            return _normalize_property_record(decrypted_record)
        return decrypted_record

    def _validate_stored_record(
        self,
        entity_name: str,
        row_id: str,
        record_text: str,
    ) -> dict[str, object]:
        """Parse and validate stored text, leaving sensitive fields encrypted.

        Relationships are not checked here: the database enforces them.
        """
        label = f"{entity_name} record {row_id}"
        try:
            record = json.loads(record_text)
        except json.JSONDecodeError as error:
            raise DataValidationError(f"Malformed JSON in {label}: {error.msg}") from error
        if not isinstance(record, dict):
            raise DataValidationError(f"{label} must contain a JSON object")
        if record.get("schema_version") != SCHEMA_VERSION:
            raise DataValidationError(f"{label} has unsupported schema_version")
        record_id = record.get("id")
        if not isinstance(record_id, str) or not record_id:
            raise DataValidationError(f"{label} has no valid id")
        if entity_name == "customers":
            record = _normalize_customer_record(record)
        elif entity_name == "properties":
            record = _normalize_property_record(record)
        elif entity_name == "hot_tubs":
            record = _normalize_hot_tub_record(record)
        self._validate_record(entity_name, record)
        return record

    def _write_record(
        self,
        connection: sqlite3.Connection,
        entity_name: str,
        record: dict[str, object],
    ) -> None:
        """Validate and save one record inside the caller's transaction."""
        record_id = str(record["id"])
        self._validate_record(entity_name, record)
        # Checked on write only: _validate_record also runs on read, where one bad
        # user record would make list_records("users") fail and break user management.
        if entity_name == "users" and str(record.get("role", "")) not in USER_ROLES:
            raise DataValidationError("Role is invalid")
        stored_record = self._encrypt_sensitive_fields(entity_name, record)
        if entity_name == "hot_tubs":
            stored_record = _normalize_hot_tub_record(stored_record)
        connection.execute(
            f"INSERT INTO {entity_name} (id, record) VALUES (?, ?) "
            "ON CONFLICT (id) DO UPDATE SET record = excluded.record",
            (record_id, json.dumps(stored_record, ensure_ascii=False, sort_keys=True)),
        )

    def _validate_entity_name(self, entity_name: str) -> None:
        """Validate a supported collection name."""
        if entity_name not in ENTITY_NAMES:
            raise DataValidationError(f"Unsupported entity: {entity_name}")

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
            equipment_type = record.get("equipment_type")
            if equipment_type not in ("", None) and equipment_type not in EQUIPMENT_TYPES:
                raise DataValidationError("Equipment Type is invalid")
            tub_nickname = record.get("tub_nickname")
            if tub_nickname is not None and not isinstance(tub_nickname, str):
                raise DataValidationError("Nickname must be text")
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
            for dimension_name in COVER_FIELDS:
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
            assigned_to = record.get("assigned_to")
            if assigned_to is not None and not isinstance(assigned_to, str):
                raise DataValidationError("Assigned user must be text")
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
        connection: sqlite3.Connection,
        entity_name: str,
        record: dict[str, object],
    ) -> None:
        """Verify that the records this one links to exist."""
        if entity_name == "properties":
            customer_id = str(record["customer_id"])
            if self._load_record(connection, "customers", customer_id) is None:
                raise DataValidationError("Property references an unknown customer")
        elif entity_name == "hot_tubs":
            property_id = str(record["property_id"])
            if self._load_record(connection, "properties", property_id) is None:
                raise DataValidationError("Equipment references an unknown property")
        elif entity_name == "visits":
            for relationship_name in ("customer_id", "property_id", "hot_tub_id"):
                relationship_id = str(record[relationship_name])
                target_entity = {
                    "customer_id": "customers",
                    "property_id": "properties",
                    "hot_tub_id": "hot_tubs",
                }[relationship_name]
                if self._load_record(connection, target_entity, relationship_id) is None:
                    raise DataValidationError(
                        f"Visit references an unknown {relationship_name}"
                    )

    def _validate_delete(
        self,
        connection: sqlite3.Connection,
        entity_name: str,
        record_id: str,
    ) -> None:
        """Prevent deleting a record that other records still reference.

        Visits keep the property and customer from the day of the visit, which
        can differ from the hot tub's current ones.
        """
        relationship_targets = {
            "customers": (("properties", "customer_id"), ("visits", "customer_id")),
            "properties": (("hot_tubs", "property_id"), ("visits", "property_id")),
            "hot_tubs": (("visits", "hot_tub_id"),),
        }
        for child_entity, relationship_field in relationship_targets.get(entity_name, ()):
            child = connection.execute(
                f"SELECT 1 FROM {child_entity} WHERE {relationship_field} = ? LIMIT 1",
                (record_id,),
            ).fetchone()
            if child is not None:
                label = "equipment" if entity_name == "hot_tubs" else entity_name[:-1]
                raise DataValidationError(
                    f"Cannot delete {label} while child records exist"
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
        return loaded

    @staticmethod
    def _require_text(record: dict[str, object], field_name: str) -> None:
        """Require a non-empty text field."""
        value = record.get(field_name)
        if not isinstance(value, str) or not value.strip():
            raise DataValidationError(f"{field_name} is required")


def _utc_timestamp() -> str:
    """Return an ISO-8601 UTC timestamp."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _next_visit_date(scheduled_date: str, frequency: str, done_by: str) -> str:
    """Return the first repeat of a scheduled date after another date.

    Counting from the scheduled date keeps weekly customers on their weekday
    even when a visit is done early or late.

    Args:
        scheduled_date: ISO date the finished visit was planned for.
        frequency: The property's visit frequency.
        done_by: ISO date the next visit must come after.

    Returns:
        An ISO date, or an empty string if the frequency does not repeat.

    Raises:
        DataValidationError: If the next date is beyond the calendar.
    """
    start = date.fromisoformat(scheduled_date)
    after = date.fromisoformat(done_by)
    try:
        if frequency in WEEKLY_INTERVAL_DAYS:
            interval = WEEKLY_INTERVAL_DAYS[frequency]
            repeats = max(1, (after - start).days // interval + 1)
            return (start + timedelta(days=interval * repeats)).isoformat()
        if frequency == MONTHLY_FREQUENCY:
            months = max(1, (after.year - start.year) * 12 + after.month - start.month)
            next_date = _add_months(start, months)
            if next_date <= after:
                next_date = _add_months(start, months + 1)
            return next_date.isoformat()
    except (OverflowError, ValueError) as error:
        raise DataValidationError("Visit Date is too far in the future") from error
    return ""

def _add_months(start: date, months: int) -> date:
    """Return the same day in a later month, or that month's last day."""
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(start.day, last_day))

def _normalize_customer_record(record: dict[str, object]) -> dict[str, object]:
    """Normalize customer text fields and derive the display name."""
    normalized = deepcopy(record)
    first_name = str(normalized.get("first_name", "")).strip()
    last_name = str(normalized.get("last_name", "")).strip()
    normalized["first_name"] = first_name
    normalized["last_name"] = last_name
    normalized["name"] = f"{first_name} {last_name}".strip()
    normalized["lead_status"] = str(normalized.get("lead_status") or "").strip()
    normalized["preferred_contact_method"] = str(
        normalized.get("preferred_contact_method") or "Text"
    ).strip()
    return normalized

def _normalize_hot_tub_record(record: dict[str, object]) -> dict[str, object]:
    """Normalize equipment text and sanitizer fields, and drop unfitting ones."""
    normalized = deepcopy(record)
    normalized["equipment_type"] = (
        str(normalized.get("equipment_type") or "").strip() or DEFAULT_EQUIPMENT_TYPE
    )
    normalized["tub_nickname"] = str(normalized.get("tub_nickname", "")).strip()
    normalized["primary_sanitizer_type"] = str(
        normalized.get("primary_sanitizer_type") or ""
    ).strip()
    secondary_sanitizers = normalized.get("secondary_sanitizers", [])
    if not isinstance(secondary_sanitizers, list):
        secondary_sanitizers = []
    normalized["secondary_sanitizers"] = [
        sanitizer
        for sanitizer in secondary_sanitizers
        if sanitizer in SECONDARY_SANITIZER_TYPES
    ]
    has_cover = normalized["equipment_type"] in COVERED_EQUIPMENT_TYPES
    for dimension_name in COVER_FIELDS:
        normalized[dimension_name] = (
            str(normalized.get(dimension_name, "")).strip() if has_cover else ""
        )
    return normalized

def _normalize_property_record(record: dict[str, object]) -> dict[str, object]:
    """Normalize property address, access, and site-note fields."""
    normalized = deepcopy(record)
    normalized["site_nickname"] = str(normalized.get("site_nickname", "")).strip()
    normalized["street_address"] = str(normalized.get("street_address", "")).strip()
    normalized["street_address_2"] = str(normalized.get("street_address_2", "")).strip()
    normalized["city"] = str(normalized.get("city", "")).strip()
    normalized["state"] = str(normalized.get("state", "WA") or "WA").strip() or "WA"
    normalized["zip_code"] = str(normalized.get("zip_code", "")).strip()
    normalized["access_code"] = str(normalized.get("access_code", "")).strip()
    for field_name in ("pets", "water_access", "power_access"):
        note_name = f"{field_name}_note"
        value = normalized.get(field_name)
        if isinstance(value, bool):
            normalized[field_name] = value
            if not value:
                normalized[note_name] = ""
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
