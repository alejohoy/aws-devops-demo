"""Tests for the Backend_API configuration loading and fail-fast startup.

Covers Requirements 2.2 (DB credentials obtained at runtime from the secret
injected by ECS, with no values in the code) and 8.3 (if the required secret is
not accessible at startup, the process fails logging the secret name and never
its value).
"""

from __future__ import annotations

import json
import logging

import pytest

from backend_api import database
from backend_api.config import (
    STARTUP_FAILURE_EXIT_CODE,
    SecretUnavailableError,
    load_config,
    load_config_or_exit,
)

SECRET_PASSWORD = "S3cret0-test-value"


def _deployed_environment(**extra: str) -> dict[str, str]:
    """Environment equivalent to the one ECS injects in a deployed Environment."""
    secret = {
        "username": "appuser",
        "password": SECRET_PASSWORD,
        "host": "db.internal",
        "port": 5432,
        "dbname": "appdb",
    }
    environment = {
        "DB_SECRET_NAME": "awsdemo-dev-db-credentials",
        "DB_SECRET": json.dumps(secret),
    }
    environment.update(extra)
    return environment


def test_loads_from_the_standard_rds_json_secret() -> None:
    """The JSON secret injected by ECS produces the connection parameters."""
    config = load_config(_deployed_environment())

    assert config.db_secret_name == "awsdemo-dev-db-credentials"
    assert config.requires_secret is True
    assert config.database.connection_kwargs() == {
        "host": "db.internal",
        "port": 5432,
        "user": "appuser",
        "password": SECRET_PASSWORD,
        "dbname": "appdb",
        "connect_timeout": 3,
    }


def test_loads_from_individual_secret_fields() -> None:
    """It also resolves when the IaC injects each field separately."""
    config = load_config(
        {
            "DB_SECRET_NAME": "awsdemo-prod-db-credentials",
            "DB_HOST": "prod.internal",
            "DB_PORT": "6543",
            "DB_USER": "appuser",
            "DB_PASSWORD": SECRET_PASSWORD,
            "DB_NAME": "demo",
            "DB_CONNECT_TIMEOUT": "7",
        }
    )

    assert config.database.host == "prod.internal"
    assert config.database.port == 6543
    assert config.database.dbname == "demo"
    assert config.database.connect_timeout == 7


def test_local_development_without_secret_uses_defaults() -> None:
    """Without ``DB_SECRET_NAME`` no secret is required and defaults are used."""
    config = load_config({})

    assert config.requires_secret is False
    assert config.database.host == "localhost"
    assert config.database.port == 5432
    assert config.database.user == "postgres"
    assert config.database.dbname == "appdb"


@pytest.mark.parametrize(
    ("missing_field", "expected_in_reason"),
    [
        ("password", "password"),
        ("host", "host"),
        ("username", "username"),
    ],
)
def test_incomplete_secret_is_inaccessible(
    missing_field: str, expected_in_reason: str
) -> None:
    """A missing required field makes the secret inaccessible (Req 8.3)."""
    secret = {
        "username": "appuser",
        "password": SECRET_PASSWORD,
        "host": "db.internal",
        "port": 5432,
        "dbname": "appdb",
    }
    del secret[missing_field]
    environment = {
        "DB_SECRET_NAME": "awsdemo-dev-db-credentials",
        "DB_SECRET": json.dumps(secret),
    }

    with pytest.raises(SecretUnavailableError) as excinfo:
        load_config(environment)

    assert excinfo.value.secret_name == "awsdemo-dev-db-credentials"
    assert expected_in_reason in excinfo.value.reason
    assert SECRET_PASSWORD not in str(excinfo.value)


def test_secret_with_malformed_json_is_inaccessible() -> None:
    """A secret that is not valid JSON is reported as inaccessible."""
    environment = {
        "DB_SECRET_NAME": "awsdemo-dev-db-credentials",
        "DB_SECRET": "{not-json",
    }

    with pytest.raises(SecretUnavailableError) as excinfo:
        load_config(environment)

    assert excinfo.value.secret_name == "awsdemo-dev-db-credentials"
    assert "JSON" in excinfo.value.reason


def test_non_numeric_port_is_inaccessible() -> None:
    """A non-integer port in the secret is reported without exposing its value."""
    environment = _deployed_environment(DB_SECRET=json.dumps({
        "username": "appuser",
        "password": SECRET_PASSWORD,
        "host": "db.internal",
        "port": "not-a-port",
        "dbname": "appdb",
    }))

    with pytest.raises(SecretUnavailableError) as excinfo:
        load_config(environment)

    assert "port" in excinfo.value.reason


def test_startup_exits_with_a_non_zero_code(caplog) -> None:
    """Without the required secret the startup fails and logs its name (Req 8.3)."""
    environment = {"DB_SECRET_NAME": "awsdemo-dev-db-credentials"}

    with caplog.at_level(logging.ERROR, logger="backend_api.config"):
        with pytest.raises(SystemExit) as excinfo:
            load_config_or_exit(environment)

    assert excinfo.value.code == STARTUP_FAILURE_EXIT_CODE
    assert excinfo.value.code != 0
    messages = [record.getMessage() for record in caplog.records]
    assert any("awsdemo-dev-db-credentials" in message for message in messages)
    assert all(SECRET_PASSWORD not in message for message in messages)


def test_successful_startup_returns_the_configuration() -> None:
    """With an accessible secret the startup continues normally."""
    config = load_config_or_exit(_deployed_environment())

    assert config.database.host == "db.internal"


def test_the_password_does_not_appear_in_the_representation() -> None:
    """The configuration does not leak the secret value in logs or tracebacks."""
    config = load_config(_deployed_environment())

    assert SECRET_PASSWORD not in repr(config)
    assert SECRET_PASSWORD not in repr(config.database)


def test_database_uses_the_environment_configuration(monkeypatch) -> None:
    """DB access derives its parameters from the configuration (Req 2.2)."""
    environment = _deployed_environment()
    for key, value in environment.items():
        monkeypatch.setenv(key, value)

    kwargs = database._connection_kwargs()

    assert kwargs["host"] == "db.internal"
    assert kwargs["user"] == "appuser"
    assert kwargs["password"] == SECRET_PASSWORD
