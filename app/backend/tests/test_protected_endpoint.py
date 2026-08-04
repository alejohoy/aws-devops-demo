"""Tests for the Backend_API protected endpoint.

Covers Requirement 5.4 (an invalid or expired token is rejected with an
authentication error without running the requested operation), 5.5 (Environments
do not share tokens: a token from another Environment's User Pool is rejected)
and 2.3 (the validation configuration comes from the environment injected by the
compute stack).

The User Pool JWKS is simulated with test RSA keys generated inside the test
itself: the signature verification that is exercised is real, only the download
of the key document is replaced.
"""

from __future__ import annotations

import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from backend_api import auth, main
from backend_api.config import load_cognito_config
from backend_api.main import app

USER_POOL_ID = "us-east-1_devPool01"
CLIENT_ID = "1a2b3c4d5e6f7g8h9i0j"
REGION = "us-east-1"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}"
KID = "signing-key-1"

client = TestClient(app)


def _generate_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


POOL_KEY = _generate_key()
OTHER_SIGNER_KEY = _generate_key()


def _jwks(key: rsa.RSAPrivateKey, kid: str = KID) -> dict:
    """JWKS document equivalent to the one published by the User Pool."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": [jwk]}


def _token(
    *,
    key: rsa.RSAPrivateKey = POOL_KEY,
    kid: str = KID,
    issuer: str = ISSUER,
    audience: str | None = CLIENT_ID,
    client_id: str | None = None,
    expires_in: int = 3600,
    token_use: str = "id",
) -> str:
    now = int(time.time())
    claims: dict[str, object] = {
        "sub": str(uuid.uuid5(uuid.NAMESPACE_URL, "test-user")),
        "iss": issuer,
        "token_use": token_use,
        "iat": now,
        "exp": now + expires_in,
    }
    if audience is not None:
        claims["aud"] = audience
    if client_id is not None:
        claims["client_id"] = client_id
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


@pytest.fixture(autouse=True)
def _environment_with_cognito(monkeypatch):
    """Configures the Environment and serves the User Pool JWKS from memory."""
    monkeypatch.setenv("COGNITO_USER_POOL_ID", USER_POOL_ID)
    monkeypatch.setenv("COGNITO_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.delenv("COGNITO_JWKS_URL", raising=False)

    downloads: list[str] = []

    def _fetch(jwks_uri: str, timeout: float = 0) -> dict:
        downloads.append(jwks_uri)
        return _jwks(POOL_KEY)

    monkeypatch.setattr(auth, "fetch_jwks", _fetch)
    auth.JWKS_CACHE.clear()
    yield downloads
    auth.JWKS_CACHE.clear()


@pytest.fixture
def executed_operations(monkeypatch) -> list[dict]:
    """Records every execution of the protected operation."""
    executed: list[dict] = []
    original = main.execute_protected_operation

    def _wrapper(claims):
        executed.append(dict(claims))
        return original(claims)

    monkeypatch.setattr(main, "execute_protected_operation", _wrapper)
    return executed


def test_valid_token_runs_the_operation(executed_operations) -> None:
    """An id token signed by the Environment's User Pool is accepted (Req 5.4)."""
    response = client.get(
        "/api/protected",
        headers={"Authorization": f"Bearer {_token()}"},
    )

    assert response.status_code == 200
    assert response.json()["message"] == "access authorized"
    assert len(executed_operations) == 1


def test_access_token_with_client_id_is_accepted(executed_operations) -> None:
    """Cognito access tokens declare the audience in ``client_id``."""
    token = _token(audience=None, client_id=CLIENT_ID, token_use="access")

    response = client.get(
        "/api/protected", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200
    assert len(executed_operations) == 1


@pytest.mark.parametrize(
    ("case", "invalid_token"),
    [
        ("malformed", "not-a-jwt"),
        ("signature from another issuer", _token(key=OTHER_SIGNER_KEY)),
        ("expired", _token(expires_in=-60)),
        (
            "issuer from another Environment",
            _token(
                issuer=(
                    "https://cognito-idp.us-east-1.amazonaws.com/"
                    "us-east-1_prodPool9"
                )
            ),
        ),
        ("audience from another App Client", _token(audience="other-client-id")),
        ("without audience", _token(audience=None)),
        ("unknown kid", _token(kid="nonexistent-key")),
    ],
)
def test_invalid_token_returns_401_without_running_the_operation(
    executed_operations, case: str, invalid_token: str
) -> None:
    """Every token not valid for this Environment is rejected with 401 (Reqs 5.4, 5.5)."""
    response = client.get(
        "/api/protected",
        headers={"Authorization": f"Bearer {invalid_token}"},
    )

    assert response.status_code == 401, case
    assert response.headers["www-authenticate"] == "Bearer"
    assert executed_operations == []


def test_token_with_symmetric_algorithm_is_rejected(
    executed_operations,
) -> None:
    """Only RS256 is accepted: an HS256 token cannot replace the pool signature."""
    token = jwt.encode(
        {
            "sub": "attacker",
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "exp": int(time.time()) + 3600,
        },
        "symmetric-key",
        algorithm="HS256",
        headers={"kid": KID},
    )

    response = client.get(
        "/api/protected", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 401
    assert executed_operations == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic dXNlcjpwYXNzd29yZA=="},
        {"Authorization": _token()},
    ],
)
def test_without_bearer_credential_returns_401(
    executed_operations, headers: dict[str, str]
) -> None:
    """Without a usable Bearer credential the operation is not run (Req 5.4)."""
    response = client.get("/api/protected", headers=headers)

    assert response.status_code == 401
    assert executed_operations == []


def test_jwks_is_cached_between_requests(_environment_with_cognito) -> None:
    """The User Pool JWKS is downloaded once and reused."""
    for _ in range(3):
        assert (
            client.get(
                "/api/protected",
                headers={"Authorization": f"Bearer {_token()}"},
            ).status_code
            == 200
        )

    assert _environment_with_cognito == [
        f"{ISSUER}/.well-known/jwks.json"
    ]


def test_without_cognito_configuration_the_operation_is_not_run(
    monkeypatch, executed_operations
) -> None:
    """Without the identifiers injected by the IaC there is no authorization (Req 2.3)."""
    monkeypatch.delenv("COGNITO_USER_POOL_ID", raising=False)

    response = client.get(
        "/api/protected", headers={"Authorization": f"Bearer {_token()}"}
    )

    assert response.status_code == 503
    assert executed_operations == []


def test_cognito_configuration_from_the_environment() -> None:
    """The issuer and the JWKS derive from the Environment's User Pool and region (Req 2.3)."""
    cognito = load_cognito_config(
        {
            "COGNITO_USER_POOL_ID": USER_POOL_ID,
            "COGNITO_CLIENT_ID": CLIENT_ID,
            "AWS_REGION": REGION,
        }
    )

    assert cognito.is_configured is True
    assert cognito.issuer == ISSUER
    assert cognito.jwks_uri == f"{ISSUER}/.well-known/jwks.json"


def test_without_cognito_variables_the_configuration_is_not_ready() -> None:
    """In local development without Cognito the configuration is marked incomplete."""
    cognito = load_cognito_config({})

    assert cognito.is_configured is False
