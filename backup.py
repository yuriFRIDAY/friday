"""Backup diário de SQLite ou PostgreSQL, com restauração externa documentada.

SQLite: usa a API .backup() para obter uma cópia consistente mesmo com o DB em uso.
PostgreSQL: usa pg_dump em formato custom; a senha é fornecida via PGPASSWORD,
não como argumento de linha de comando.

Variáveis:
    DATA_DIR      — diretório persistente (default: /data se gravável, senão ".")
    BACKUP_KEEP   — quantidade de backups por tipo a manter (default: 7)
    DATABASE_URL  — URL PostgreSQL; se ausente, usa SQLite
"""
import datetime
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import parse_qs, unquote, urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("friday.backup")

from pathlib import Path

REPO_DIR = str(Path(__file__).resolve().parent)
DATA_DIR = os.getenv("DATA_DIR", "/data" if os.path.exists("/data") and os.access("/data", os.W_OK) else REPO_DIR)
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
KEEP = int(os.getenv("BACKUP_KEEP", "7"))


def _resolve_sqlite_db_file(data_dir, repo_dir, explicit=None):
    if explicit:
        return str(Path(explicit).expanduser().resolve())

    data_path = Path(data_dir).expanduser().resolve()
    repo_path = Path(repo_dir).expanduser().resolve()
    candidates = []
    for candidate in (repo_path / "friday.db", data_path / "friday.db"):
        resolved = candidate.resolve()
        if resolved.exists() and resolved not in candidates:
            candidates.append(resolved)

    if len(candidates) > 1:
        return None
    if candidates:
        return str(candidates[0])
    return str(data_path / "friday.db")


DB_FILE = _resolve_sqlite_db_file(DATA_DIR, REPO_DIR, os.getenv("FRIDAY_DB_PATH", "").strip())



def _timestamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")


def _rotate_backups(prefix, extension):
    backups = sorted(
        name for name in os.listdir(BACKUP_DIR)
        if name.startswith(prefix) and name.endswith(extension)
    )
    if KEEP <= 0:
        return
    for old in backups[:-KEEP]:
        try:
            os.remove(os.path.join(BACKUP_DIR, old))
            logger.info("Backup antigo removido pela política de retenção: %s", old)
        except OSError:
            logger.exception("Falha ao rotacionar backup antigo: %s", old)


def _backup_sqlite():
    if not DB_FILE:
        logger.error(
            "Foram encontrados dois bancos SQLite. Defina FRIDAY_DB_PATH após identificar qual contém os dados atuais."
        )
        return 1
    if not os.path.exists(DB_FILE):
        logger.error("Banco SQLite não encontrado: %s", DB_FILE)
        return 1

    os.makedirs(BACKUP_DIR, exist_ok=True)
    destination = os.path.join(BACKUP_DIR, "friday_%s.db" % _timestamp())
    source_conn = sqlite3.connect(DB_FILE)
    backup_conn = sqlite3.connect(destination)
    try:
        source_conn.backup(backup_conn)
        logger.info("Backup SQLite criado: %s", destination)
    except Exception:
        if os.path.exists(destination):
            os.remove(destination)
        logger.exception("Falha ao criar backup SQLite")
        return 1
    finally:
        backup_conn.close()
        source_conn.close()

    _rotate_backups("friday_", ".db")
    return 0


def _backup_postgres(database_url):
    pg_dump = shutil.which("pg_dump")
    if not pg_dump:
        logger.error("pg_dump não está instalado; backup PostgreSQL não foi executado.")
        return 1

    parsed = urlparse(database_url)
    database_name = unquote(parsed.path.lstrip("/"))
    if not parsed.hostname or not parsed.username or not database_name:
        logger.error("DATABASE_URL PostgreSQL inválida para backup.")
        return 1

    env = os.environ.copy()
    env["PGHOST"] = parsed.hostname
    env["PGPORT"] = str(parsed.port or 5432)
    env["PGUSER"] = unquote(parsed.username)
    env["PGPASSWORD"] = unquote(parsed.password or "")
    env["PGDATABASE"] = database_name
    query = parse_qs(parsed.query)
    if query.get("sslmode"):
        env["PGSSLMODE"] = query["sslmode"][0]
    env.setdefault("PGCONNECT_TIMEOUT", "10")

    os.makedirs(BACKUP_DIR, exist_ok=True)
    destination = os.path.join(BACKUP_DIR, "friday_%s.dump" % _timestamp())
    command = [
        pg_dump,
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        "--file",
        destination,
    ]
    try:
        subprocess.run(command, check=True, timeout=300, env=env, capture_output=True, text=True)
        logger.info("Backup PostgreSQL criado: %s", destination)
    except (OSError, subprocess.SubprocessError):
        if os.path.exists(destination):
            os.remove(destination)
        logger.exception("Falha ao criar backup PostgreSQL")
        return 1

    _rotate_backups("friday_", ".dump")
    return 0


def main():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url.startswith(("postgres://", "postgresql://")):
        return _backup_postgres(database_url)
    return _backup_sqlite()


if __name__ == "__main__":
    sys.exit(main())
