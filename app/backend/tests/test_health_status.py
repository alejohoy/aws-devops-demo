"""Tests for the Backend_API health and status endpoints.

Covers Requirements 7.4 (connectivity confirmation based on a real query
against the Database), 7.5 (distinguishable error on connection failure) and
2.6 (the target group health check does not depend on the Database).
"""

from __future__ import annotations

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend_api import database
from backend_api.main import app

client = TestClient(app)


class _FakeCursor:
    """Minimal cursor that records the executed statements."""

    def __init__(self, executed: list[str]) -> None:
        self._executed = executed

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        self._executed.append(sql)

    def fetchone(self) -> tuple[int]:
        return (1,)


class _FakeConnection:
    def __init__(self, executed: list[str]) -> None:
        self._executed = executed

    def __enter__(self) -> "_FakeConnection":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._executed)


def test_health_does_not_depend_on_the_database(monkeypatch) -> None:
    """/api/health returns 200 without opening any DB connection (Req 2.6)."""
    calls: list[str] = []

    def _forbidden_connection(**_kwargs: object) -> None:
        calls.append("connect")
        raise AssertionError("/api/health must not connect to the Database")

    monkeypatch.setattr(psycopg, "connect", _forbidden_connection)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert calls == []


def test_status_returns_200_with_a_real_query(monkeypatch) -> None:
    """/api/status runs `SELECT 1` and confirms connectivity (Req 7.4)."""
    executed: list[str] = []

    def _connect(**_kwargs: object) -> _FakeConnection:
        return _FakeConnection(executed)

    monkeypatch.setattr(psycopg, "connect", _connect)

    response = client.get("/api/status")

    assert response.status_code == 200
    assert response.json() == {"database": "connected"}
    assert executed == ["SELECT 1"]


def test_status_returns_503_when_the_connection_fails(monkeypatch) -> None:
    """/api/status returns a distinguishable error without real connectivity (Req 7.5)."""
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", "1")
    monkeypatch.setenv("DB_CONNECT_TIMEOUT", "2")

    response = client.get("/api/status")

    assert response.status_code == 503
    body = response.json()
    assert body["database"] == "error"
    assert body["detail"]


@pytest.mark.parametrize(
    ("variable", "value", "key", "expected"),
    [
        ("DB_HOST", "db.internal", "host", "db.internal"),
        ("DB_PORT", "6543", "port", 6543),
        ("DB_NAME", "demo", "dbname", "demo"),
    ],
)
def test_connection_parameters_from_the_environment(
    monkeypatch, variable: str, value: str, key: str, expected: object
) -> None:
    """The connection parameters come from the environment injected by ECS."""
    monkeypatch.setenv(variable, value)

    assert database._connection_kwargs()[key] == expected
