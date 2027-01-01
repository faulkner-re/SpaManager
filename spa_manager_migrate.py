#!/usr/bin/env python3
"""One-time copy of the old JSON record files into the SQLite database.

    python spa_manager_migrate.py [data directory]

The JSON files are only read. Nothing is saved unless every file is valid.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from config import load_settings
from spa_manager_security import SecretManager
from spa_manager_storage import DATABASE_FILE, DataValidationError, SqliteRepository

# Parents come first: the database refuses links to records it does not have yet.
ENTITY_ORDER = ("customers", "properties", "hot_tubs", "visits", "users")


def migrate_json_records(data_directory: Path) -> dict[str, int]:
    """Copy every JSON record into a new database.

    Args:
        data_directory: Directory that holds the JSON collections. The database
            is created in the same place.

    Returns:
        The number of records copied for each collection.

    Raises:
        DataValidationError: If the database already exists or a file is invalid.
    """
    database_path = data_directory / DATABASE_FILE
    if database_path.exists():
        raise DataValidationError(f"{database_path} already exists; nothing was changed")
    # Build elsewhere and rename, so a failure cannot leave a partial database.
    with tempfile.TemporaryDirectory(prefix=".migrate-", dir=data_directory) as staging:
        # Codes are copied while still encrypted, so the real key is not needed.
        repository = SqliteRepository(
            Path(staging),
            SecretManager(Fernet(Fernet.generate_key())),
        )
        with repository._transaction() as connection:
            counts = {
                entity_name: _copy_collection(
                    repository, connection, data_directory / entity_name
                )
                for entity_name in ENTITY_ORDER
            }
        os.replace(Path(staging) / DATABASE_FILE, database_path)
    return counts


def _copy_collection(
    repository: SqliteRepository,
    connection: sqlite3.Connection,
    directory: Path,
) -> int:
    """Copy one collection and return its record count."""
    record_paths = sorted(directory.glob("*.json"))
    for record_path in record_paths:
        try:
            record_text = record_path.read_text(encoding="utf-8")
            record = repository._validate_stored_record(
                directory.name, record_path.stem, record_text
            )
            if record["id"] != record_path.stem:
                raise DataValidationError("id does not match the file name")
            connection.execute(
                f"INSERT INTO {directory.name} (id, record) VALUES (?, ?)",
                (record_path.stem, record_text),
            )
        except sqlite3.IntegrityError as error:
            raise DataValidationError(
                f"{record_path}: links to a record that does not exist"
            ) from error
        except (OSError, ValueError, sqlite3.Error) as error:
            raise DataValidationError(f"{record_path}: {error}") from error
    return len(record_paths)


def main() -> None:
    """Run the migration and report the result."""
    os.umask(0o077)
    if len(sys.argv) > 1:
        data_directory = Path(sys.argv[1])
    else:
        data_directory = load_settings().data_directory
    try:
        counts = migrate_json_records(data_directory)
    except (DataValidationError, OSError) as error:
        sys.exit(f"Migration failed, nothing was saved. {error}")
    for entity_name, count in counts.items():
        print(f"{entity_name}: {count}")
    print(f"Created {data_directory / DATABASE_FILE}. The JSON files were not changed.")


if __name__ == "__main__":
    main()
