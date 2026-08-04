"""Validation of JWT tokens issued by the Authentication_Service.

The Backend_API does not trust any data in the token until it has verified its
cryptographic signature against the JWKS (public keys) of its own Environment's
User Pool, and has checked the issuer (``iss``), the audience (``aud`` in id
tokens, ``client_id`` in access tokens) and the expiration (``exp``). A token
that is malformed, has an invalid signature, is expired, or was issued by
another Environment's User Pool fails this verification and the request is
rejected without running the operation (Reqs 5.4, 5.5).

The JWKS is downloaded from the User Pool's public endpoint and cached with a
short TTL: this avoids one network call per request while still allowing a key
rotation to be picked up without restarting the service.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import jwt
from jwt import PyJWK

from backend_api.config import CognitoConfig

logger = logging.getLogger("backend_api.auth")

#: The only accepted signing algorithm (the one Cognito issues). Pinning it
#: avoids accepting tokens signed with symmetric algorithms or with ``alg: none``.
ALLOWED_ALGORITHMS = ("RS256",)
#: Claims required in every accepted token.
REQUIRED_CLAIMS = ("exp", "iss")

JWKS_CACHE_TTL_SECONDS = 300
JWKS_FETCH_TIMEOUT_SECONDS = 3


class TokenValidationError(Exception):
    """The presented token is not valid for this Environment.

    ``reason`` describes the structural reason for the rejection (never the
    token content) so that it can be logged and returned without leaking
    credentials.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class SigningKeysUnavailableError(RuntimeError):
    """The User Pool's JWKS could not be retrieved (network failure or invalid response)."""

    def __init__(self, jwks_uri: str, reason: str) -> None:
        self.jwks_uri = jwks_uri
        self.reason = reason
        super().__init__(f"JWKS inaccessible at '{jwks_uri}' ({reason})")


def fetch_jwks(jwks_uri: str, timeout: float = JWKS_FETCH_TIMEOUT_SECONDS) -> dict:
    """Downloads the JWKS document of the Environment's User Pool."""
    try:
        with urllib.request.urlopen(jwks_uri, timeout=timeout) as response:
            document = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise SigningKeysUnavailableError(jwks_uri, str(exc)) from None
    except json.JSONDecodeError:
        raise SigningKeysUnavailableError(
            jwks_uri, "the response is not a JSON document"
        ) from None
    if not isinstance(document, dict) or not isinstance(
        document.get("keys"), list
    ):
        raise SigningKeysUnavailableError(
            jwks_uri, "the document does not contain a 'keys' list"
        )
    return document


class JwksCache:
    """Thread-safe temporary cache of the JWKS per endpoint."""

    def __init__(self, ttl_seconds: int = JWKS_CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def get(self, jwks_uri: str, *, refresh: bool = False) -> dict:
        """Returns the JWKS, downloading it if the cached copy is not current."""
        now = time.monotonic()
        if not refresh:
            with self._lock:
                entry = self._entries.get(jwks_uri)
            if entry is not None and entry[0] > now:
                return entry[1]

        document = fetch_jwks(jwks_uri)
        with self._lock:
            self._entries[jwks_uri] = (now + self._ttl, document)
        return document

    def clear(self) -> None:
        """Discards all cached content."""
        with self._lock:
            self._entries.clear()


#: Cache shared by the Backend_API process.
JWKS_CACHE = JwksCache()


def _unverified_header(token: str) -> dict[str, Any]:
    """Reads the token header without trusting its content yet."""
    try:
        return jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise TokenValidationError("malformed token") from None


def _select_signing_key(jwks: dict, kid: str, algorithm: str) -> PyJWK:
    """Locates in the JWKS the public key matching the ``kid``."""
    for jwk_data in jwks.get("keys", []):
        if isinstance(jwk_data, dict) and jwk_data.get("kid") == kid:
            try:
                return PyJWK.from_dict(jwk_data, algorithm=algorithm)
            except jwt.PyJWTError:
                raise TokenValidationError(
                    "the JWKS public key is not usable"
                ) from None
    raise TokenValidationError("kid not present in the User Pool JWKS")


def _verify_audience(claims: dict[str, Any], client_id: str) -> None:
    """Checks that the token was issued for the Environment's App Client."""
    audience = claims.get("aud")
    if audience is not None:
        accepted = audience if isinstance(audience, list) else [audience]
        if client_id not in accepted:
            raise TokenValidationError(
                "audience does not correspond to the Environment"
            )
        return

    # Cognito access tokens do not carry 'aud': they declare 'client_id'.
    client_id_claim = claims.get("client_id")
    if client_id_claim is None:
        raise TokenValidationError("the token does not declare an audience")
    if client_id_claim != client_id:
        raise TokenValidationError(
            "audience does not correspond to the Environment"
        )


def verify_token(
    token: str,
    cognito: CognitoConfig,
    jwks_cache: JwksCache | None = None,
) -> dict[str, Any]:
    """Verifies a token against the Environment's User Pool and returns its claims.

    Raises :class:`TokenValidationError` if the token is malformed, its
    signature does not match any key in the JWKS, it is expired, or its issuer
    or audience are not those of the Environment (Req 5.4).
    """
    if not cognito.is_configured:
        raise TokenValidationError(
            "the Environment has no Authentication_Service configured"
        )
    if not isinstance(token, str) or not token.strip():
        raise TokenValidationError("missing token")

    cache = JWKS_CACHE if jwks_cache is None else jwks_cache
    header = _unverified_header(token)

    algorithm = header.get("alg")
    if algorithm not in ALLOWED_ALGORITHMS:
        raise TokenValidationError("signing algorithm not accepted")

    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise TokenValidationError("the token header does not declare a kid")

    jwks_uri = cognito.jwks_uri
    try:
        key = _select_signing_key(cache.get(jwks_uri), kid, algorithm)
    except TokenValidationError:
        # A User Pool key rotation can leave the cache stale: retry once with
        # the freshly downloaded JWKS.
        key = _select_signing_key(
            cache.get(jwks_uri, refresh=True), kid, algorithm
        )

    try:
        claims = jwt.decode(
            token,
            key=key.key,
            algorithms=list(ALLOWED_ALGORITHMS),
            issuer=cognito.issuer,
            options={
                "require": list(REQUIRED_CLAIMS),
                # The audience is checked separately because Cognito access
                # tokens declare it in 'client_id' and not in 'aud'.
                "verify_aud": False,
            },
        )
    except jwt.ExpiredSignatureError:
        raise TokenValidationError("expired token") from None
    except jwt.InvalidIssuerError:
        raise TokenValidationError(
            "issuer does not correspond to the Environment"
        ) from None
    except jwt.MissingRequiredClaimError as exc:
        raise TokenValidationError(
            f"required claim missing: {exc.claim}"
        ) from None
    except jwt.InvalidSignatureError:
        raise TokenValidationError("invalid token signature") from None
    except jwt.PyJWTError:
        raise TokenValidationError("invalid token") from None

    _verify_audience(claims, str(cognito.client_id))
    return claims
