"""JSON file storage for SpaManager records."""

from __future__ import annotations

import json
import os
import threading
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from spamanager_security import SecretManager


SCHEMA_VERSION = 1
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
        records.sort(key=lambda record: str(record.get("name") or record.get("id") or ""))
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
        if record.get("schema_version") != SCHEMA_VERSION:
            raise DataValidationError(
                f"{record_path.name} has unsupported schema_version"
            )
        record_id = record.get("id")
        if not isinstance(record_id, str) or not record_id:
            raise DataValidationError(f"{record_path.name} has no valid id")
        entity_name = record_path.parent.name
        self._validate_record(entity_name, record)
        self._validate_relationships(entity_name, record)
        return self._decrypt_sensitive_fields(entity_name, record)

    def _write_record(
        self,
        entity_name: str,
        record: dict[str, object],
    ) -> None:
        """Validate and atomically write one JSON record."""
        record_id = str(record["id"])
        self._validate_record(entity_name, record)
        stored_record = self._encrypt_sensitive_fields(entity_name, record)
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
        if entity_name == "customers":
            self._require_text(record, "name")
        elif entity_name == "properties":
            self._require_text(record, "service_address")
            self._require_text(record, "customer_id")
        elif entity_name == "hot_tubs":
            self._require_text(record, "property_id")
        elif entity_name == "visits":
            self._require_text(record, "hot_tub_id")
            self._require_text(record, "property_id")
            self._require_text(record, "customer_id")
            self._require_text(record, "date")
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
        for field_name in ("gate_code", "lockbox_code"):
            value = stored.get(field_name)
            if isinstance(value, str) and value:
                stored[field_name] = self.secret_manager.encrypt(value)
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
        for field_name in ("gate_code", "lockbox_code"):
            value = loaded.get(field_name)
            if isinstance(value, str) and value:
                loaded[field_name] = self.secret_manager.decrypt(value)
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
