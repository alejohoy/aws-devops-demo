# Feature: aws-devops-infrastructure, Property 6: Rejection of invalid or
# expired tokens — for every invalid token generated (malformed, with an
# incorrect signature, expired, or with an issuer/audience that do not
# correspond to the Environment), a request to the Backend_API protected
# endpoint is rejected with an authentication error code (401) and the requested
# operation is not executed.
"""Property 6: every invalid token is rejected with 401 without running the operation.

**Validates: Requirements 5.4**

Tokens are generated invalid *by construction*: each example is labelled with
its invalidity category (malformed, signature from another issuer, altered
signature, expired, without ``exp``, issuer from another Environment, audience
from another App Client, without audience, unknown ``kid``, symmetric
algorithm), so that the expectation does not depend on the implementation under
test.

The User Pool JWKS is simulated with test RSA keys generated once at module
level (no AWS calls): the signature verification that is exercised is real, only
the download of the key document is replaced.
"""

from __future__ import annotations

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from backend_api import auth, main
from backend_api.main import app

USER_POOL_ID = "us-east-1_devPool01"
CLIENT_ID = "1a2b3c4d5e6f7g8h9i0j"
REGION = "us-east-1"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}"
KID = "signing-key-1"

client = TestClient(app)

# Keys generated only once per module: generating RSA per example would make the
# test unfeasible (the per-example signing and verification are still real).
POOL_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_SIGNER_KEY = rsa.generate_private_key(
    public_exponent=65537, key_size=2048
)

#: Record of protected operation executions (must remain empty).
EXECUTED_OPERATIONS: list[dict] = []


def _jwks() -> dict:
    """JWKS document equivalent to the one published by the Environment's User Pool."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(
        POOL_KEY.public_key(), as_dict=True
    )
    jwk.update({"kid": KID, "alg": "RS256", "use": "sig"})
    return {"keys": [jwk]}


@pytest.fixture(scope="module", autouse=True)
def _environment_with_cognito():
    """Environment with Cognito configured and JWKS served from memory."""
    patch = pytest.MonkeyPatch()
    patch.setenv("COGNITO_USER_POOL_ID", USER_POOL_ID)
    patch.setenv("COGNITO_CLIENT_ID", CLIENT_ID)
    patch.setenv("AWS_REGION", REGION)
    patch.delenv("COGNITO_JWKS_URL", raising=False)
    patch.setattr(auth, "fetch_jwks", lambda uri, timeout=0: _jwks())

    original = main.execute_protected_operation

    def _wrapper(claims):
        EXECUTED_OPERATIONS.append(dict(claims))
        return original(claims)

    patch.setattr(main, "execute_protected_operation", _wrapper)
    auth.JWKS_CACHE.clear()
    yield
    patch.undo()
    auth.JWKS_CACHE.clear()


def _claims(
    *,
    issuer: str = ISSUER,
    audience: str | None = CLIENT_ID,
    expires_in: int = 3600,
    include_exp: bool = True,
) -> dict[str, object]:
    now = int(time.time())
    claims: dict[str, object] = {
        "sub": "test-user",
        "iss": issuer,
        "token_use": "id",
        "iat": now,
    }
    if include_exp:
        claims["exp"] = now + expires_in
    if audience is not None:
        claims["aud"] = audience
    return claims


def _sign(
    claims: dict[str, object],
    *,
    key: rsa.RSAPrivateKey = POOL_KEY,
    kid: str = KID,
) -> str:
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


#: Arbitrary identifiers (User Pool, App Client, kid) used to build tokens that
#: do not correspond to this Environment.
_identifiers = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    min_size=1,
    max_size=24,
)


@st.composite
def invalid_tokens(draw) -> tuple[str, str]:
    """Generates ``(category, token)`` pairs invalid for this Environment."""
    category = draw(
        st.sampled_from(
            [
                "malformed",
                "signature from another issuer",
                "altered signature",
                "expired",
                "without exp claim",
                "issuer from another Environment",
                "audience from another App Client",
                "without audience",
                "unknown kid",
                "symmetric algorithm",
            ]
        )
    )

    if category == "malformed":
        token = draw(
            st.one_of(
                # Strings without the three-segment structure of a JWT
                # (printable ASCII: what fits in an HTTP header).
                st.text(
                    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
                    min_size=1,
                    max_size=40,
                ).filter(lambda s: s.count(".") != 2),
                # Real token truncated: loses one or more segments.
                st.integers(min_value=1, max_value=2).map(
                    lambda cuts: ".".join(
                        _sign(_claims()).split(".")[:-cuts]
                    )
                ),
                # Three segments that are not the base64url of a JWT.
                st.tuples(*(_identifiers,) * 3).map(".".join),
            )
        )
    elif category == "signature from another issuer":
        token = _sign(_claims(), key=OTHER_SIGNER_KEY)
    elif category == "altered signature":
        header, body, signature = _sign(_claims()).split(".")
        position = draw(st.integers(min_value=0, max_value=len(signature) - 1))
        replacement = draw(st.sampled_from("ABCXYZ0189-_"))
        altered_signature = (
            signature[:position] + replacement + signature[position + 1 :]
        )
        # The alteration must actually change the signature.
        if altered_signature == signature:
            altered_signature = (
                signature[:position] + "~" + signature[position + 1 :]
            )
        token = f"{header}.{body}.{altered_signature}"
    elif category == "expired":
        seconds_expired = draw(st.integers(min_value=2, max_value=86_400))
        token = _sign(_claims(expires_in=-seconds_expired))
    elif category == "without exp claim":
        token = _sign(_claims(include_exp=False))
    elif category == "issuer from another Environment":
        other_pool = draw(_identifiers.filter(lambda v: v != USER_POOL_ID))
        other_region = draw(st.sampled_from(["us-east-1", "eu-west-1", "sa-east-1"]))
        token = _sign(
            _claims(
                issuer=f"https://cognito-idp.{other_region}.amazonaws.com/{other_pool}"
            )
        )
    elif category == "audience from another App Client":
        other_client = draw(_identifiers.filter(lambda v: v != CLIENT_ID))
        token = _sign(_claims(audience=other_client))
    elif category == "without audience":
        token = _sign(_claims(audience=None))
    elif category == "unknown kid":
        other_kid = draw(_identifiers.filter(lambda v: v != KID))
        token = _sign(_claims(), kid=other_kid)
    else:  # "symmetric algorithm"
        secret = draw(_identifiers)
        token = jwt.encode(
            _claims(), secret, algorithm="HS256", headers={"kid": KID}
        )

    return category, token


@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(case=invalid_tokens())
def test_property_6_invalid_token_rejected_without_running_the_operation(
    case: tuple[str, str],
) -> None:
    """Every invalid token produces a 401 and the operation is not run (Req 5.4)."""
    category, token = case
    event(f"invalid token category: {category}")
    EXECUTED_OPERATIONS.clear()

    response = client.get(
        "/api/protected", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 401, (category, response.json())
    assert response.headers["www-authenticate"] == "Bearer"
    assert EXECUTED_OPERATIONS == [], category
