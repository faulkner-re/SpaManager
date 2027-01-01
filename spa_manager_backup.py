#!/usr/bin/env python3
"""Write one dated backup archive. Run by spa_manager-backup.service.

    python spa_manager_backup.py <data directory> <backup directory>

Uses only the standard library and is safe while the app is running.
"""

from __future__ import annotations

import sqlite3
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Optional

# Kept apart from spa_manager_storage so a backup needs no installed packages.
DATABASE_FILE = "spa_manager.db"
# The key is left out on purpose: store it separately. The live database and its
# journal are left out because a plain copy can be broken; a snapshot goes in.
EXCLUDED_NAMES = frozenset({".secret-key", DATABASE_FILE, f"{DATABASE_FILE}-journal"})
EXCLUDED_SUFFIXES = (".lock", ".tmp")


def create_backup(data_directory: Path, backup_directory: Path) -> Path:
    """Archive the data directory with a consistent copy of the database.

    Args:
        data_directory: The application's data directory.
        backup_directory: Existing directory that receives the archive.

    Returns:
        The path of the finished archive.

    Raises:
        OSError: If a file cannot be read or written.
        sqlite3.Error: If the database is missing or cannot be copied.
    """
    archive_path = backup_directory / f"spa_manager-{date.today().isoformat()}.tar.gz"
    partial_path = archive_path.with_name(f"{archive_path.name}.partial")
    database_uri = f"{(data_directory / DATABASE_FILE).resolve().as_uri()}?mode=ro"
    with tempfile.TemporaryDirectory() as staging:
        snapshot_path = Path(staging) / DATABASE_FILE
        with closing(sqlite3.connect(database_uri, uri=True)) as source:
            with closing(sqlite3.connect(snapshot_path)) as snapshot:
                source.backup(snapshot)
        with tarfile.open(partial_path, "w:gz") as archive:
            archive.add(data_directory, arcname="data", filter=_keep_member)
            archive.add(snapshot_path, arcname=f"data/{DATABASE_FILE}")
    partial_path.replace(archive_path)
    return archive_path


def _keep_member(member: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
    """Drop the key, the live database, and temporary files."""
    name = Path(member.name).name
    if name in EXCLUDED_NAMES or name.endswith(EXCLUDED_SUFFIXES):
        return None
    return member


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: spa_manager_backup.py <data directory> <backup directory>")
    print(f"Wrote {create_backup(Path(sys.argv[1]), Path(sys.argv[2]))}")
