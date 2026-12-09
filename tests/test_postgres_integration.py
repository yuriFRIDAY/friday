"""Integration checks executed only against the dedicated PostgreSQL CI service."""
import pytest

from core import database
from core.project_manager import ProjectManager, ProjectManagerError


pytestmark = pytest.mark.skipif(
    not database.DATABASE_URL,
    reason="DATABASE_URL não configurada; teste executado no job PostgreSQL dedicado.",
)


def test_postgres_project_task_dependency_and_archive_round_trip():
    manager = ProjectManager()
    project = manager.create_project("FRIDAY PostgreSQL CI")
    first = manager.create_task(project["id"], "Primeira tarefa")
    second = manager.create_task(project["id"], "Segunda tarefa")

    manager.add_dependency(second["id"], first["id"])
    with pytest.raises(ProjectManagerError):
        manager.update_task(second["id"], status="done")

    manager.update_task(first["id"], status="done")
    assert manager.update_task(second["id"], status="done")["status"] == "done"

    archived = manager.update_project(project["id"], status="archived")
    assert archived["status"] == "archived"
    assert manager.list_projects(include_archived=True)[0]["id"] == project["id"]
    assert manager.get_task(first["id"])["status"] == "done"
