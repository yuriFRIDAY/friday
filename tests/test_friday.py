"""Testes mínimos para proteger os fixes recentes."""
import os

# Env mínimo ANTES de importar o app
os.environ.setdefault("GROQ_API_KEY", "test-key-for-ci")
os.environ.setdefault("DATA_DIR", "/tmp/friday_test")
os.environ.setdefault("ENV", "test")

import pytest
from fastapi.testclient import TestClient

# Importa o execute_tool e a função de segurança do lugar correto
from core.friday_tools import execute_tool
from core.friday_tools.utils import _is_safe_url
import app as friday_main

client = TestClient(friday_main.app)


# ---------- SSRF ----------
def test_ssrf_localhost_blocked():
    assert not _is_safe_url("http://localhost:6379")
    assert not _is_safe_url("http://127.0.0.1/")
    assert not _is_safe_url("http://[::1]/")

def test_ssrf_metadata_blocked():
    assert not _is_safe_url("http://169.254.169.254/latest/meta-data")
    assert not _is_safe_url("http://10.0.0.1/")
    assert not _is_safe_url("http://192.168.0.1/")

def test_ssrf_public_allowed():
    assert _is_safe_url("https://google.com")
    assert _is_safe_url("https://api.github.com")

def test_ssrf_blocks_non_http():
    assert not _is_safe_url("ftp://example.com")
    assert not _is_safe_url("file:///etc/passwd")
    assert not _is_safe_url("javascript:alert(1)")


# ---------- execute_tool ----------
def test_execute_tool_unknown():
    r = execute_tool("nonexistent_tool", {}, confirmed=True)
    assert r["ok"] is False
    assert "não encontrada" in r["error"].lower() or "encontrada" in r["error"].lower()

def test_execute_tool_requires_confirmation():
    r = execute_tool(
        "send_email",
        {"to_email": "x@y.com", "subject": "s", "body": "b"},
        user_role="owner",
        confirmed=False,
    )
    assert r["ok"] is False
    assert "onfirma" in r["error"]

def test_execute_tool_propagates_handler_error():
    # URL interna → handler retorna {"error": ...} → execute_tool deve propagar
    r = execute_tool("read_webpage", {"url": "http://localhost/"}, user_role="owner", confirmed=True)
    assert r["ok"] is False
    assert r["error"]


# ---------- health ----------
def test_execute_tool_defaults_to_guest():
    result = execute_tool("list_tasks", {}, confirmed=True)
    assert result["ok"] is False
    assert "permissão" in result["error"].lower()


def test_audit_tool_redacts_arguments_and_error_text(tmp_path, monkeypatch):
    import sqlite3

    db_path = tmp_path / "audit.sqlite3"
    def connect():
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS tool_audit (id INTEGER PRIMARY KEY, ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP, tool TEXT, args_summary TEXT, ok BOOLEAN, error TEXT)")
        conn.commit()
        return conn

    monkeypatch.setattr(friday_main, "DATABASE_URL", "")
    monkeypatch.setattr(friday_main, "get_db", connect)
    friday_main._audit_tool(
        "send_email",
        {"to_email": "private@example.com", "body": "conteúdo confidencial"},
        False,
        "erro com dado privado",
    )

    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT args_summary, error FROM tool_audit").fetchone()
    conn.close()
    assert "private@example.com" not in row[0]
    assert "conteúdo confidencial" not in row[0]
    assert row[1] == "tool_failed"


def test_health_endpoint_structure():
    r = client.get("/health")
    assert r.status_code in (200, 503)
    data = r.json()
    assert "status" in data
    assert "checks" in data
    assert "db" in data["checks"]
    assert "groq" in data["checks"]


# ---------- auth ----------
def test_session_requires_auth():
    client.cookies.clear() # Garante que não há sessão ativa
    r = client.get("/session")
    assert r.status_code == 200
    assert r.json()["authenticated"] is False

import pytest
from fastapi import HTTPException
from app import chat_endpoint, ChatData
import asyncio
