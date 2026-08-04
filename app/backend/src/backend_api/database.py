"""Database access (PostgreSQL).

A small, isolated module so that the connection logic can be mocked in the
Backend_API unit tests.
"""

from __future__ import annotations

import psycopg

from backend_api.config import load_config


def _connection_kwargs() -> dict:
    """Connection parameters derived from the Environment's configuration.

    The configuration is resolved on every query from the environment injected
    by ECS (standard RDS JSON secret), so that a secret rotation is reflected
    without rebuilding the module (Req 2.2).
    """
    return load_config().database.connection_kwargs()


def check_connection() -> None:
    """Runs ``SELECT 1`` against PostgreSQL.

    Raises an exception if the connection or the query fails; returns ``None``
    if the Database responds correctly.
    """
    with psycopg.connect(**_connection_kwargs()) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
