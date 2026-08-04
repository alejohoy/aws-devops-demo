"""Backend_API entry point (FastAPI).

Endpoints:
- ``GET /api/health``: target group health check, with no dependency on the
  Database (avoids cascading restarts).
- ``GET /api/status``: runs a real query (``SELECT 1``) against PostgreSQL and
  reports the connectivity state.
- ``GET /api/protected``: requires a valid JWT from the Authentication_Service
  of the same Environment; rejects with 401, without running the operation, any
  token that is invalid, expired, or issued by another Environment (Req 5.4).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend_api import database
from backend_api.auth import (
    SigningKeysUnavailableError,
    TokenValidationError,
    verify_token,
)
from backend_api.config import load_cognito_config, load_config_or_exit

logger = logging.getLogger("backend_api")

# Fail-fast startup: if the Environment's DB secret is not accessible, the
# secret name (never its value) is logged and the process exits with a non-zero
# code before accepting traffic (Reqs 2.2, 8.3).
CONFIG = load_config_or_exit()
logger.info(
    "Configuration loaded; DB secret: %s",
    CONFIG.db_secret_name or "(local development, no managed secret)",
)

app = FastAPI(title="Backend_API", docs_url=None, redoc_url=None)

#: ``auto_error=False`` so that we can answer the 401 with our own body and
#: ``WWW-Authenticate`` header, including when the credential is missing.
bearer_scheme = HTTPBearer(auto_error=False)

UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "Bearer"}


@app.get("/api/health")
def health() -> dict:
    """Health check with no dependency on the Database."""
    return {"status": "ok"}


@app.get("/api/status")
def status() -> JSONResponse:
    """Confirms connectivity with the Database using a real query."""
    try:
        database.check_connection()
    except Exception as exc:  # noqa: BLE001 - any connection failure is a 503
        logger.error("Database connection failure: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"database": "error", "detail": str(exc)},
        )
    return JSONResponse(status_code=200, content={"database": "connected"})


def execute_protected_operation(claims: Mapping[str, Any]) -> dict:
    """Protected operation; only runs with a verified token (Req 5.4)."""
    return {
        "message": "access authorized",
        "subject": str(claims.get("sub", "")),
        "token_use": str(claims.get("token_use", "")),
    }


def _unauthorized(reason: str) -> JSONResponse:
    """401 response that neither runs the operation nor reveals the token."""
    return JSONResponse(
        status_code=401,
        content={"detail": "invalid authentication token", "reason": reason},
        headers=UNAUTHORIZED_HEADERS,
    )


@app.get("/api/protected")
def protected(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> JSONResponse:
    """Endpoint protected by the Environment's Authentication_Service.

    Validates the JWT signature against the JWKS of the Environment's User Pool
    along with its issuer, audience and expiration claims. Any validation
    failure returns 401 without running the requested operation (Req 5.4); the
    User Pool configuration comes from the environment injected by the compute
    stack (Req 2.3).
    """
    cognito = load_cognito_config()
    if not cognito.is_configured:
        logger.error(
            "Protected request without Cognito configuration in the "
            "Environment: COGNITO_USER_POOL_ID or COGNITO_CLIENT_ID missing"
        )
        return JSONResponse(
            status_code=503,
            content={
                "detail": (
                    "the Authentication_Service is not configured in this "
                    "Environment"
                )
            },
        )

    if credentials is None or not credentials.credentials.strip():
        return _unauthorized("missing Bearer credential")

    try:
        claims = verify_token(credentials.credentials, cognito)
    except TokenValidationError as exc:
        logger.warning("Token rejected: %s", exc.reason)
        return _unauthorized(exc.reason)
    except SigningKeysUnavailableError as exc:
        logger.error("Could not validate the token: %s", exc)
        return JSONResponse(
            status_code=503,
            content={
                "detail": "could not retrieve the signing keys of the "
                "Authentication_Service"
            },
        )

    return JSONResponse(
        status_code=200, content=execute_protected_operation(claims)
    )
