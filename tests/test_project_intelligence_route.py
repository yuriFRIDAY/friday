"""Authentication and response tests for the project intelligence endpoint."""
import asyncio

import pytest
from fastapi import HTTPException

import app as friday_app


def test_project_intelligence_endpoint_rejects_unauthenticated_request(monkeypatch):
    monkeypatch.setattr(friday_app.SESSION_STORE, "get", lambda token: None)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(friday_app.pm_project_intelligence(None))

    assert exc.value.status_code == 401


def test_project_intelligence_endpoint_rejects_guest_role(monkeypatch):
    monkeypatch.setattr(friday_app.SESSION_STORE, "get", lambda token: {"role": "guest"})

    with pytest.raises(HTTPException) as exc:
        asyncio.run(friday_app.pm_project_intelligence("guest-session"))

    assert exc.value.status_code == 403


def test_project_delete_requires_explicit_confirmation(monkeypatch):
    monkeypatch.setattr(friday_app.SESSION_STORE, "get", lambda token: {"role": "owner"})
    monkeypatch.setattr(
        friday_app.project_manager,
        "delete_project",
        lambda project_id: pytest.fail("Permanent delete must not run without confirm=true"),
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(friday_app.pm_delete_project(7, confirm=False, friday_session="owner-session"))

    assert exc.value.status_code == 409


def test_project_delete_runs_only_after_explicit_confirmation(monkeypatch):
    monkeypatch.setattr(friday_app.SESSION_STORE, "get", lambda token: {"role": "owner"})
    deleted = []
    monkeypatch.setattr(friday_app.project_manager, "delete_project", lambda project_id: deleted.append(project_id) or True)

    result = asyncio.run(friday_app.pm_delete_project(7, confirm=True, friday_session="owner-session"))

    assert result == {"ok": True}
    assert deleted == [7]


def test_project_intelligence_endpoint_returns_read_only_report(monkeypatch):
    expected = {
        "summary": {"active_projects": 1},
        "priority_recommendations": [],
        "mutations_performed": False,
    }

    class FakeIntelligence:
        def __init__(self, manager):
            self.manager = manager

        def analyze(self):
            return expected

    monkeypatch.setattr(friday_app.SESSION_STORE, "get", lambda token: {"role": "owner"})
    monkeypatch.setattr(friday_app, "ProjectIntelligence", FakeIntelligence)

    result = asyncio.run(friday_app.pm_project_intelligence("valid-session"))

    assert result == expected
    assert result["mutations_performed"] is False
