#!/usr/bin/env python3
"""Export business records to CSV files and import them again.

    python spa_manager_csv.py export <directory>
    python spa_manager_csv.py import <directory>

Users are left out, so password hashes never reach a spreadsheet. Gate and
lockbox codes stay encrypted.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sqlite3
import sys
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

from config import APP_ROOT, load_settings
from spa_manager_security import SecretManager
from spa_manager_storage import (
    DATABASE_FILE,
    RECORD_ID_PATTERN,
    SCHEMA_VERSION,
    DataValidationError,
    SqliteRepository,
    _utc_timestamp,
)
from spa_manager_views import VISIT_STATUSES

# Parents come first, so a new customer and its property can share one import.
COLUMNS = {
    "customers": (
        "id", "first_name", "last_name", "phone", "email",
        "preferred_contact_method", "lead_status", "referral_source",
        "billing_preference", "start_date", "notes", "created_at", "updated_at",
    ),
    "properties": (
        "id", "customer_id", "site_nickname", "street_address", "street_address_2",
        "city", "state", "zip_code", "access_code", "pets", "pets_note", "parking",
        "visit_frequency", "water_access", "water_access_note", "power_access",
        "power_access_note", "notes", "created_at", "updated_at",
    ),
    "hot_tubs": (
        "id", "property_id", "equipment_type", "tub_nickname", "make", "model", "serial_number",
        "year", "gallons", "primary_sanitizer_type", "secondary_sanitizers",
        "cover_width_inches", "cover_height_inches", "cover_depth_inches",
        "warranty_details", "notes", "created_at", "updated_at",
    ),
    "visits": (
        "id", "customer_id", "property_id", "hot_tub_id", "date", "time", "status",
        "service_sku", "billable_value", "ph_value", "free_chlorine",
        "total_chlorine", "total_alkalinity", "water_temperature",
        "calcium_hardness", "work_notes", "next_visit_id", "timestamp", "created_at", "updated_at",
    ),
}
# Derived or constant, except assigned_to: it is a username, and those stay out
# of CSV files. Importing over an existing visit keeps its assignment.
OMITTED_FIELDS = frozenset({"name", "schema_version", "assigned_to"})
CHECKBOX_COLUMNS = frozenset({"pets", "water_access", "power_access"})
CHECKBOX_VALUES = {"yes": True, "true": True, "no": False, "false": False, "": False}
TIMESTAMP_COLUMNS = frozenset({"created_at", "updated_at", "timestamp"})
LIST_SEPARATOR = "; "
# Spreadsheets run text that starts like this as a formula. Export puts an
# apostrophe in front of it, and import takes one off again.
FORMULA_PATTERN = re.compile(r"'*[=+\-@]")


def export_records(repository: SqliteRepository, directory: Path) -> dict[str, int]:
    """Write one CSV file per collection.

    Args:
        repository: The record store to read.
        directory: Destination, created if missing.

    Returns:
        The number of records written for each collection.

    Raises:
        DataValidationError: If a CSV file already exists or a record is invalid.
    """
    for entity_name in COLUMNS:
        if _csv_path(directory, entity_name).exists():
            raise DataValidationError(
                f"{_csv_path(directory, entity_name)} already exists; use an empty directory"
            )
    with closing(repository._connect()) as connection:
        # One transaction, so the files agree even if someone saves meanwhile.
        connection.execute("BEGIN")
        collections = {
            entity_name: [
                # Validated but not decrypted: codes must stay unreadable.
                repository._validate_stored_record(entity_name, row_id, record_text)
                for row_id, record_text in connection.execute(
                    f"SELECT id, record FROM {entity_name} ORDER BY id"
                )
            ]
            for entity_name in COLUMNS
        }
    directory.mkdir(parents=True, exist_ok=True)
    for entity_name, records in collections.items():
        _write_csv(_csv_path(directory, entity_name), entity_name, records)
    return {entity_name: len(records) for entity_name, records in collections.items()}


def import_records(
    repository: SqliteRepository,
    directory: Path,
) -> dict[str, dict[str, int]]:
    """Add or update records from CSV files in one transaction.

    A row whose ID exists updates that record. Any other row adds one, with a
    generated ID if the cell is blank. Columns left out of a file keep their
    saved values. Nothing is deleted.

    Args:
        repository: The record store to change.
        directory: Directory with any of the files that export writes.

    Returns:
        Counts of added, updated, and unchanged records for each file found.

    Raises:
        DataValidationError: If no file is found or any row is invalid. Nothing
            is saved in that case.
    """
    counts: dict[str, dict[str, int]] = {}
    with repository._transaction() as connection:
        for entity_name in COLUMNS:
            path = _csv_path(directory, entity_name)
            if path.exists():
                counts[entity_name] = _import_file(repository, connection, entity_name, path)
        if not counts:
            raise DataValidationError(f"No CSV files found in {directory}")
    return counts


def _csv_path(directory: Path, entity_name: str) -> Path:
    """Return the CSV path for a collection."""
    return directory / f"{entity_name}.csv"


def _write_csv(path: Path, entity_name: str, records: list[dict[str, object]]) -> None:
    """Write one collection, warning about fields that have no column."""
    columns = COLUMNS[entity_name]
    extra_fields = {
        field_name
        for record in records
        for field_name, value in record.items()
        if value not in ("", None)
    }.difference(columns, OMITTED_FIELDS)
    if extra_fields:
        print(
            f"WARNING: {entity_name} fields not exported: {', '.join(sorted(extra_fields))}",
            file=sys.stderr,
        )
    # The BOM makes Excel read the file as UTF-8.
    with path.open("x", encoding="utf-8-sig", newline="") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(columns)
        for record in records:
            writer.writerow([_to_cell(record.get(column)) for column in columns])


def _to_cell(value: object) -> str:
    """Return the CSV text for a stored value."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return LIST_SEPARATOR.join(str(item) for item in value)
    text = str(value)
    return f"'{text}" if FORMULA_PATTERN.match(text) else text


def _import_file(
    repository: SqliteRepository,
    connection: sqlite3.Connection,
    entity_name: str,
    path: Path,
) -> dict[str, int]:
    """Import one CSV file and return its counts."""
    counts = {"added": 0, "updated": 0, "unchanged": 0}
    seen_ids: set[str] = set()
    for row_number, row in enumerate(_read_rows(entity_name, path), start=2):
        try:
            fields = _parse_row(repository, entity_name, row)
            record_id = str(fields["id"])
            if record_id in seen_ids:
                raise DataValidationError("id is used by an earlier row")
            seen_ids.add(record_id)
            counts[_save_row(repository, connection, entity_name, fields)] += 1
        except KeyError as error:
            raise DataValidationError(
                f"{path.name} row {row_number}: {error.args[0]} is required"
            ) from error
        except (ValueError, sqlite3.Error) as error:
            raise DataValidationError(f"{path.name} row {row_number}: {error}") from error
    return counts


def _read_rows(entity_name: str, path: Path) -> list[dict[str, str]]:
    """Read a CSV file, checking its header and the length of every row."""
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as csv_file:
            lines = list(csv.reader(csv_file, strict=True))
    except UnicodeDecodeError as error:
        raise DataValidationError(f"{path.name}: save the file as CSV UTF-8") from error
    except csv.Error as error:
        raise DataValidationError(f"{path.name}: {error}") from error
    header = [name.strip() for name in lines[0]] if lines else []
    unknown_columns = sorted(set(header).difference(COLUMNS[entity_name]))
    if unknown_columns:
        raise DataValidationError(
            f"{path.name} row 1: unknown column: {', '.join(unknown_columns)}"
        )
    if "id" not in header or len(set(header)) != len(header):
        raise DataValidationError(f"{path.name} row 1: needs an id column and no repeats")
    rows: list[dict[str, str]] = []
    for row_number, cells in enumerate(lines[1:], start=2):
        if cells and len(cells) != len(header):
            raise DataValidationError(
                f"{path.name} row {row_number}: has {len(cells)} cells, expected {len(header)}"
            )
        rows.append(dict(zip(header, cells)))
    return rows


def _parse_row(
    repository: SqliteRepository,
    entity_name: str,
    row: dict[str, str],
) -> dict[str, object]:
    """Convert CSV cells to record values, with the access code decrypted."""
    if not any(cell.strip() for cell in row.values()):
        raise DataValidationError("is empty; delete the row")
    fields: dict[str, object] = {}
    for column, cell in row.items():
        text = cell.strip()
        if text.startswith("'") and FORMULA_PATTERN.match(text):
            text = text[1:]
        fields[column] = _from_cell(repository, column, text)
    if not fields["id"]:
        fields["id"] = str(uuid.uuid4())
    if RECORD_ID_PATTERN.fullmatch(str(fields["id"])) is None:
        raise DataValidationError("id is invalid")
    status = fields.get("status")
    if entity_name == "visits" and status and status not in VISIT_STATUSES:
        raise DataValidationError("status is invalid")
    return fields


def _from_cell(repository: SqliteRepository, column: str, text: str) -> object:
    """Return the record value for one cell."""
    if column in CHECKBOX_COLUMNS:
        if text.lower() not in CHECKBOX_VALUES:
            raise DataValidationError(f"{column} must be yes or no")
        return CHECKBOX_VALUES[text.lower()]
    if column == "secondary_sanitizers":
        return [item.strip() for item in text.split(";") if item.strip()]
    if not text:
        return ""
    if column == "billable_value":
        try:
            return float(text)
        except ValueError as error:
            raise DataValidationError("billable_value must be a number") from error
    if column in TIMESTAMP_COLUMNS:
        try:
            datetime.fromisoformat(text)
        except ValueError as error:
            raise DataValidationError(f"{column} must be an ISO 8601 time") from error
    if column == "access_code":
        try:
            return repository.secret_manager.decrypt(text)
        except ValueError as error:
            raise DataValidationError(
                "access_code must be blank or an exported value made with the same "
                "encryption key; enter new codes in the app"
            ) from error
    return text


def _save_row(
    repository: SqliteRepository,
    connection: sqlite3.Connection,
    entity_name: str,
    fields: dict[str, object],
) -> str:
    """Save one parsed row and return which count it belongs to."""
    existing = repository._load_record(connection, entity_name, str(fields["id"]))
    now = _utc_timestamp()
    if existing is None:
        record = {**fields, "schema_version": SCHEMA_VERSION}
        record["created_at"] = fields.get("created_at") or now
        record["updated_at"] = fields.get("updated_at") or now
    else:
        # The app owns the timestamps of a record it already has.
        changes = {
            name: value
            for name, value in fields.items()
            if name not in ("created_at", "updated_at")
            and value != (existing.get(name) if existing.get(name) is not None else "")
        }
        if not changes:
            return "unchanged"
        record = {**existing, **changes, "updated_at": now}
    if entity_name == "customers" and not record.get("preferred_contact_method"):
        record["preferred_contact_method"] = "Text"
    repository._validate_relationships(connection, entity_name, record)
    repository._write_record(connection, entity_name, record)
    return "added" if existing is None else "updated"


def _load_env_file(path: Path) -> None:
    """Add SPA_MANAGER_* settings from .env, which systemd reads for the app."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and name.startswith("SPA_MANAGER_"):
            os.environ.setdefault(name, value.strip().strip("\"'"))


def _open_repository() -> SqliteRepository:
    """Open the configured database, which must already exist."""
    _load_env_file(APP_ROOT / ".env")
    data_directory = load_settings().data_directory
    # Creating it here, perhaps as root, could leave a file the app cannot open.
    if not (data_directory / DATABASE_FILE).exists():
        raise DataValidationError(
            f"{data_directory / DATABASE_FILE} not found; start SpaManager once first"
        )
    secret_manager = SecretManager.create(
        data_directory / ".secret-key",
        os.environ.get("SPA_MANAGER_DATA_KEY"),
    )
    return SqliteRepository(data_directory, secret_manager)


def main() -> None:
    """Run an export or import from the command line."""
    parser = argparse.ArgumentParser(description="Export or import SpaManager records as CSV.")
    parser.add_argument("action", choices=("export", "import"))
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args()
    os.umask(0o077)
    try:
        repository = _open_repository()
        if arguments.action == "export":
            for entity_name, count in export_records(repository, arguments.directory).items():
                print(f"{entity_name}: {count}")
            return
        for entity_name, counts in import_records(repository, arguments.directory).items():
            summary = ", ".join(f"{count} {label}" for label, count in counts.items())
            print(f"{entity_name}: {summary}")
    except (ValueError, OSError, sqlite3.Error) as error:
        note = " Nothing was saved." if arguments.action == "import" else ""
        sys.exit(f"{arguments.action.capitalize()} failed.{note} {error}")


if __name__ == "__main__":
    main()
