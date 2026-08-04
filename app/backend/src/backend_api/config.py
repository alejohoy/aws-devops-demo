"""Backend_API configuration loading with fail-fast startup.

Database credentials never live in the code nor in the service definition: the
IaC stores the standard RDS JSON secret in Secrets Manager and ECS resolves it
at runtime into container environment variables (Reqs 2.2, 8.2). This module is
the only place that reads those variables and translates them into connection
parameters.

Supported formats, in order of precedence:

1. ``DB_SECRET``: the full secret as a JSON document (standard RDS format:
   ``username``, ``password``, ``host``, ``port``, ``dbname``).
2. Individual variables ``DB_HOST``, ``DB_PORT``, ``DB_USER``, ``DB_PASSWORD``
   and ``DB_NAME``, useful when the IaC injects each secret field separately
   and for local development.

``DB_SECRET_NAME`` is non-sensitive configuration (the secret name, never its
value) injected by the IaC in deployed Environments. Its presence enables
strict mode: if the required secret is not accessible or is incomplete at
startup, an error is logged stating the secret name and the process exits with
a non-zero exit code (Req 8.3). Without that variable, local development is
assumed and default values are applied.

The compute stack also injects the non-sensitive configuration of the
Authentication_Service of the same Environment (``COGNITO_USER_POOL_ID``,
``COGNITO_CLIENT_ID`` and ``AWS_REGION``), which the Backend_API uses to
validate the tokens issued by that Environment and only by it
(Reqs 2.3, 5.4, 5.5).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

logger = logging.getLogger("backend_api.config")

#: Secret name (non-sensitive) used only for diagnostics.
ENV_DB_SECRET_NAME = "DB_SECRET_NAME"
#: Full secret as JSON, standard RDS format.
ENV_DB_SECRET_JSON = "DB_SECRET"
ENV_DB_HOST = "DB_HOST"
ENV_DB_PORT = "DB_PORT"
ENV_DB_USER = "DB_USER"
ENV_DB_PASSWORD = "DB_PASSWORD"
ENV_DB_NAME = "DB_NAME"
ENV_DB_CONNECT_TIMEOUT = "DB_CONNECT_TIMEOUT"

#: Non-sensitive configuration of the Environment's Authentication_Service.
ENV_COGNITO_USER_POOL_ID = "COGNITO_USER_POOL_ID"
ENV_COGNITO_CLIENT_ID = "COGNITO_CLIENT_ID"
ENV_AWS_REGION = "AWS_REGION"
#: Explicit JWKS override (local development and tests only).
ENV_COGNITO_JWKS_URL = "COGNITO_JWKS_URL"

#: Mapping between individual variables and RDS secret fields.
_FIELD_BY_ENV_VAR = {
    ENV_DB_HOST: "host",
    ENV_DB_PORT: "port",
    ENV_DB_USER: "username",
    ENV_DB_PASSWORD: "password",
    ENV_DB_NAME: "dbname",
}

#: Fields that must be present and non-empty in a deployed Environment.
REQUIRED_SECRET_FIELDS = ("host", "username", "password", "dbname")

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 5432
DEFAULT_USER = "postgres"
DEFAULT_PASSWORD = ""
DEFAULT_DBNAME = "appdb"
DEFAULT_CONNECT_TIMEOUT = 3
DEFAULT_REGION = "us-east-1"

#: Exit code for a failed startup (Req 8.3).
STARTUP_FAILURE_EXIT_CODE = 1


class SecretUnavailableError(RuntimeError):
    """The required secret is not accessible or is incomplete.

    The message includes the secret name and the structural reason for the
    failure, never the value of any of its fields (Req 8.3).
    """

    def __init__(self, secret_name: str, reason: str) -> None:
        self.secret_name = secret_name
        self.reason = reason
        super().__init__(
            f"Required secret inaccessible: '{secret_name}' ({reason})"
        )


@dataclass(frozen=True)
class DatabaseConfig:
    """Database connection parameters.

    ``password`` is excluded from ``repr`` so that the secret value does not
    reach the logs through a traceback or a configuration dump (Req 8.3).
    """

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    dbname: str
    connect_timeout: int

    def connection_kwargs(self) -> dict:
        """Arguments used to open the PostgreSQL connection."""
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password,
            "dbname": self.dbname,
            "connect_timeout": self.connect_timeout,
        }


@dataclass(frozen=True)
class CognitoConfig:
    """Parameters of the Environment's Authentication_Service (Req 2.3).

    These are non-sensitive values (public identifiers) injected as environment
    variables by the compute stack. The ``issuer`` and ``aud`` derived from them
    are what ties token validation to this Environment's User Pool: a token
    issued by another Environment's User Pool does not match and is rejected
    (Reqs 5.4, 5.5).
    """

    user_pool_id: str | None = None
    client_id: str | None = None
    region: str = DEFAULT_REGION
    #: JWKS endpoint override; for local development and tests only.
    jwks_url_override: str | None = None

    @property
    def is_configured(self) -> bool:
        """Indicates whether there is enough data to validate tokens."""
        return bool(self.user_pool_id and self.client_id)

    @property
    def issuer(self) -> str:
        """Expected issuer of the tokens from the Environment's User Pool."""
        if not self.user_pool_id:
            raise ValueError(
                "The Environment does not declare "
                f"{ENV_COGNITO_USER_POOL_ID}; there is no expected issuer"
            )
        return (
            f"https://cognito-idp.{self.region}.amazonaws.com/"
            f"{self.user_pool_id}"
        )

    @property
    def jwks_uri(self) -> str:
        """JWKS endpoint with the User Pool's public signing keys."""
        if self.jwks_url_override:
            return self.jwks_url_override
        return f"{self.issuer}/.well-known/jwks.json"


@dataclass(frozen=True)
class AppConfig:
    """Effective Backend_API configuration."""

    database: DatabaseConfig
    #: Environment's DB secret name; ``None`` in local development.
    db_secret_name: str | None = None
    #: Identifiers of the Environment's Authentication_Service (Req 2.3).
    cognito: CognitoConfig = field(default_factory=CognitoConfig)

    @property
    def requires_secret(self) -> bool:
        """Indicates whether the Environment requires a managed secret."""
        return self.db_secret_name is not None


def _read_secret_values(
    env: Mapping[str, str], secret_reference: str
) -> dict[str, str]:
    """Extracts the secret fields from the environment injected by ECS."""
    raw_secret = (env.get(ENV_DB_SECRET_JSON) or "").strip()
    if raw_secret:
        try:
            document = json.loads(raw_secret)
        except json.JSONDecodeError:
            raise SecretUnavailableError(
                secret_reference, "the secret content is not valid JSON"
            ) from None
        if not isinstance(document, dict):
            raise SecretUnavailableError(
                secret_reference, "the secret is not a JSON object"
            )
        return {
            field_name: (
                "" if document.get(field_name) is None else str(document[field_name])
            )
            for field_name in ("host", "port", "username", "password", "dbname")
        }

    return {
        field_name: env.get(variable, "")
        for variable, field_name in _FIELD_BY_ENV_VAR.items()
    }


def _parse_port(value: str, secret_reference: str) -> int:
    """Converts the secret's port to an integer, or fails without exposing values."""
    if not value.strip():
        return DEFAULT_PORT
    try:
        return int(value)
    except ValueError:
        raise SecretUnavailableError(
            secret_reference, "the 'port' field is not an integer"
        ) from None


def _parse_connect_timeout(env: Mapping[str, str]) -> int:
    """Reads the connection timeout, tolerating invalid values."""
    value = (env.get(ENV_DB_CONNECT_TIMEOUT) or "").strip()
    if not value:
        return DEFAULT_CONNECT_TIMEOUT
    try:
        return int(value)
    except ValueError:
        logger.warning(
            "Non-numeric value in %s; falling back to the default of %s s",
            ENV_DB_CONNECT_TIMEOUT,
            DEFAULT_CONNECT_TIMEOUT,
        )
        return DEFAULT_CONNECT_TIMEOUT


def load_cognito_config(env: Mapping[str, str] | None = None) -> CognitoConfig:
    """Reads the configuration of the Environment's Authentication_Service.

    It does not validate the Database: it is resolved on every protected
    request so that a change in the configuration injected by the IaC is
    reflected without rebuilding the module.
    """
    env = os.environ if env is None else env
    return CognitoConfig(
        user_pool_id=(env.get(ENV_COGNITO_USER_POOL_ID) or "").strip() or None,
        client_id=(env.get(ENV_COGNITO_CLIENT_ID) or "").strip() or None,
        region=(env.get(ENV_AWS_REGION) or "").strip() or DEFAULT_REGION,
        jwks_url_override=(env.get(ENV_COGNITO_JWKS_URL) or "").strip() or None,
    )


def load_config(env: Mapping[str, str] | None = None) -> AppConfig:
    """Builds the configuration from the container environment.

    Raises :class:`SecretUnavailableError` if the Environment declares a secret
    (``DB_SECRET_NAME``) and it is not accessible or has missing fields, or if
    the secret's JSON document is malformed (Reqs 2.2, 8.3).
    """
    env = os.environ if env is None else env
    secret_name = (env.get(ENV_DB_SECRET_NAME) or "").strip() or None
    secret_reference = secret_name or ENV_DB_SECRET_JSON

    values = _read_secret_values(env, secret_reference)

    if secret_name is not None:
        missing = [
            field_name
            for field_name in REQUIRED_SECRET_FIELDS
            if not values.get(field_name, "").strip()
        ]
        if missing:
            raise SecretUnavailableError(
                secret_name,
                f"missing or empty fields: {', '.join(missing)}",
            )

    database = DatabaseConfig(
        host=values.get("host") or DEFAULT_HOST,
        port=_parse_port(values.get("port", ""), secret_reference),
        user=values.get("username") or DEFAULT_USER,
        password=values.get("password") or DEFAULT_PASSWORD,
        dbname=values.get("dbname") or DEFAULT_DBNAME,
        connect_timeout=_parse_connect_timeout(env),
    )
    return AppConfig(
        database=database,
        db_secret_name=secret_name,
        cognito=load_cognito_config(env),
    )


def load_config_or_exit(env: Mapping[str, str] | None = None) -> AppConfig:
    """Loads the configuration at startup or terminates the process (Req 8.3).

    When a secret is inaccessible it logs an error with the secret name -- never
    its value -- and raises ``SystemExit`` with a non-zero code, so that ECS
    marks the task as failed instead of serving traffic with an incomplete
    configuration.
    """
    try:
        return load_config(env)
    except SecretUnavailableError as exc:
        logger.error(
            "Startup aborted: could not retrieve the required secret "
            "'%s' (%s)",
            exc.secret_name,
            exc.reason,
        )
        raise SystemExit(STARTUP_FAILURE_EXIT_CODE) from None
