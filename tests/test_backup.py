"""Backup/restore regression checks for SQLite deployments."""
import sqlite3

import backup


def test_sqlite_backup_can_be_restored_without_losing_rows(tmp_path, monkeypatch):
    database_path = tmp_path / "friday.db"
    conn = sqlite3.connect(database_path)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO notes (value) VALUES (?)", ("preservar dados",))
    conn.commit()
    conn.close()

    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(backup, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(backup, "DB_FILE", str(database_path))
    monkeypatch.setattr(backup, "BACKUP_DIR", str(backup_dir))
    monkeypatch.setattr(backup, "KEEP", 7)
    monkeypatch.setenv("DATABASE_URL", "")

    assert backup.main() == 0

    backup_files = list(backup_dir.glob("friday_*.db"))
    assert len(backup_files) == 1

    restored_path = tmp_path / "restored.db"
    source = sqlite3.connect(backup_files[0])
    restored = sqlite3.connect(restored_path)
    try:
        source.backup(restored)
    finally:
        restored.close()
        source.close()

    restored = sqlite3.connect(restored_path)
    try:
        row = restored.execute("SELECT value FROM notes").fetchone()
    finally:
        restored.close()
    assert row == ("preservar dados",)
