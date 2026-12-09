"""Testes mínimos para proteger os fixes recentes."""
import os
import json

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


def test_chat_stores_critical_tool_as_pending_confirmation(monkeypatch):
    from types import SimpleNamespace
    import core.ai_provider as ai_provider

    session = SimpleNamespace(role="owner", pending_action=None)
    class FakeProvider:
        def available(self):
            return True
        def chat_with_full_history_stream(self, *args, **kwargs):
            yield {"tool_call_chunk": {
                "index": 0, "id": "tool-call-1",
                "function": {
                    "name": "create_calendar_event",
                    "arguments": json.dumps({"summary": "Dia do Kauai", "start_natural": "06/12/2026 às 09:00"}),
                },
            }}

    monkeypatch.setattr(ai_provider, "FridayAIProvider", lambda: FakeProvider())
    monkeypatch.setattr(friday_main.SESSION_STORE, "get", lambda token: session)
    monkeypatch.setattr(friday_main, "_check_chat_rate", lambda token: True)
    monkeypatch.setattr(friday_main, "_db_get_history", lambda token: [])
    monkeypatch.setattr(friday_main, "_db_get_recent_memories", lambda: [])
    monkeypatch.setattr(friday_main, "_db_save_message", lambda *args: None)
    monkeypatch.setattr(friday_main, "_audit_tool", lambda *args: None)

    client.cookies.clear()
    response = client.post(
        "/chat", json={"command": "Crie um evento Dia do Kauai"},
        cookies={"friday_session": "valid-session"},
    )

    assert response.status_code == 200
    assert "Confirmação necessária" in response.text
    assert session.pending_action["tool_name"] == "create_calendar_event"
    assert session.pending_action["arguments"]["summary"] == "Dia do Kauai"


def test_chat_confirmation_executes_only_after_explicit_confirmation(monkeypatch):
    from types import SimpleNamespace
    import time

    session = SimpleNamespace(
        role="owner",
        pending_action={
            "tool_name": "send_email",
            "arguments": {"to_email": "destino@example.com", "subject": "Teste", "body": "Mensagem"},
            "created_at": time.time(),
            "description": "Enviar e-mail para destino@example.com",
        },
    )
    calls = []
    def fake_execute(tool_name, args, **kwargs):
        calls.append((tool_name, args, kwargs))
        return {"ok": True, "result": "E-mail enviado."}

    monkeypatch.setattr(friday_main.SESSION_STORE, "get", lambda token: session)
    monkeypatch.setattr(friday_main, "_check_chat_rate", lambda token: True)
    monkeypatch.setattr(friday_main, "_db_get_history", lambda token: [])
    monkeypatch.setattr(friday_main, "execute_tool", fake_execute)
    monkeypatch.setattr(friday_main, "_db_save_message", lambda *args: None)
    monkeypatch.setattr(friday_main, "_audit_tool", lambda *args: None)
    monkeypatch.setattr(friday_main, "_notify_tool", lambda *args: None)

    client.cookies.clear()
    response = client.post("/chat", json={"command": "confirmar"}, cookies={"friday_session": "valid-session"})

    assert response.status_code == 200
    assert "executado com sucesso" in response.text
    assert len(calls) == 1
    assert calls[0][2]["confirmed"] is True
    assert calls[0][2]["user_role"] == "owner"
    assert session.pending_action is None


def test_chat_cancels_pending_tool_without_executing(monkeypatch):
    from types import SimpleNamespace
    import time

    session = SimpleNamespace(role="owner", pending_action={
        "tool_name": "delete_calendar_event", "arguments": {"event_id": "event-1"},
        "created_at": time.time(), "description": "Excluir evento event-1 da agenda",
    })
    monkeypatch.setattr(friday_main.SESSION_STORE, "get", lambda token: session)
    monkeypatch.setattr(friday_main, "_check_chat_rate", lambda token: True)
    monkeypatch.setattr(friday_main, "_db_get_history", lambda token: [])
    monkeypatch.setattr(friday_main, "execute_tool", lambda *args, **kwargs: pytest.fail("Ação cancelada não deve executar"))
    monkeypatch.setattr(friday_main, "_db_save_message", lambda *args: None)

    client.cookies.clear()
    response = client.post("/chat", json={"command": "cancelar"}, cookies={"friday_session": "valid-session"})

    assert response.status_code == 200
    assert "Ação cancelada" in response.text
    assert session.pending_action is None


def test_project_manager_asset_is_served():
    response = client.get("/project-manager.js")
    assert response.status_code == 200
    assert "openProjectManagerBtn" in response.text
    assert "pmArchiveProjectBtn" in response.text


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
