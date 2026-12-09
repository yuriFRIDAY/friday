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


def test_postgres_backup_uses_pg_dump_without_exposing_password(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setenv("DATABASE_URL", "postgresql://friday:p%40ss@db.example:5432/friday_db?sslmode=require")
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(backup, "KEEP", 7)
    monkeypatch.setattr(backup.shutil, "which", lambda name: "/usr/bin/pg_dump")

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["env"] = kwargs["env"]
        with open(command[-1], "wb") as output:
            output.write(b"postgres dump")

    monkeypatch.setattr(backup.subprocess, "run", fake_run)

    assert backup.main() == 0
    assert calls["env"]["PGPASSWORD"] == "p@ss"
    assert calls["env"]["PGSSLMODE"] == "require"
    assert "p@ss" not in " ".join(calls["command"])
    assert list((tmp_path / "backups").glob("friday_*.dump"))


def test_postgres_backup_fails_clearly_when_pg_dump_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://friday:secret@db.example:5432/friday_db")
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(backup.shutil, "which", lambda name: None)

    assert backup.main() == 1
    assert not (tmp_path / "backups").exists()


def test_postgres_backup_uses_pg_dump_without_exposing_password(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setenv("DATABASE_URL", "postgresql://friday:p%40ss@db.example:5432/friday_db?sslmode=require")
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(backup, "KEEP", 7)
    monkeypatch.setattr(backup.shutil, "which", lambda name: "/usr/bin/pg_dump")

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["env"] = kwargs["env"]
        with open(command[-1], "wb") as output:
            output.write(b"postgres dump")

    monkeypatch.setattr(backup.subprocess, "run", fake_run)

    assert backup.main() == 0
    assert calls["env"]["PGPASSWORD"] == "p@ss"
    assert calls["env"]["PGSSLMODE"] == "require"
    assert "p@ss" not in " ".join(calls["command"])
    assert list((tmp_path / "backups").glob("friday_*.dump"))


def test_postgres_backup_fails_clearly_when_pg_dump_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://friday:secret@db.example:5432/friday_db")
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(backup.shutil, "which", lambda name: None)

    assert backup.main() == 1
    assert not (tmp_path / "backups").exists()


def test_sqlite_database_path_refuses_ambiguous_files(tmp_path):
    repository_dir = tmp_path / "repository"
    data_dir = tmp_path / "persistent"
    repository_dir.mkdir()
    data_dir.mkdir()
    (repository_dir / "friday.db").write_bytes(b"legacy")
    (data_dir / "friday.db").write_bytes(b"persistent")

    assert backup._resolve_sqlite_db_file(data_dir, repository_dir) is None
    assert backup._resolve_sqlite_db_file(data_dir, repository_dir, str(data_dir / "friday.db")) == str(data_dir / "friday.db")


def test_sqlite_database_path_uses_only_existing_candidate(tmp_path):
    repository_dir = tmp_path / "repository"
    data_dir = tmp_path / "persistent"
    repository_dir.mkdir()
    data_dir.mkdir()
    (data_dir / "friday.db").write_bytes(b"persistent")

    assert backup._resolve_sqlite_db_file(data_dir, repository_dir) == str(data_dir / "friday.db")
