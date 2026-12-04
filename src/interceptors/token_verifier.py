"""Checks the ID card: is this a genuine, current Cognito access token for our app?

Returns the token's `sub` only when every check passes, so the guard never sees an
unverified identity. See DECISIONS.md: we verify again instead of trusting the Gateway.
"""

from typing import Any, Protocol

import jwt

# Pinned. Never read the algorithm from the token itself: that is how the `alg: none`
# and RS256->HS256 confusion attacks work.
ALGORITHMS = ["RS256"]


class InvalidTokenError(Exception):
    """The caller's token can't be trusted. The message is for our logs only."""


class SigningKeySource(Protocol):
    """Finds the public key that signed a token (PyJWKClient in production, a fake in tests)."""

    def get_signing_key_from_jwt(self, token: str) -> Any: ...


class CognitoTokenVerifier:
    def __init__(self, issuer: str, client_id: str, keys: SigningKeySource | None = None):
        self._issuer = issuer
        self._client_id = client_id
        # Cognito publishes its public keys at <issuer>/.well-known/jwks.json. PyJWKClient
        # fetches them once and caches them, so a warm Lambda verifies with no network call.
        self._keys = keys or jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", cache_keys=True)

    def verify(self, authorization_header: str | None) -> str:
        token = _bearer_token(authorization_header)
        try:
            key = self._keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                issuer=self._issuer,  # a card from our pool, not someone else's
                options={"require": ["exp", "iss", "sub", "token_use", "client_id"]},
            )
        except jwt.PyJWTError as error:  # bad signature, expired, wrong issuer, keys unreachable
            raise InvalidTokenError(f"token rejected: {type(error).__name__}") from error

        # Cognito access tokens carry client_id; ID tokens carry aud instead. Accept only an
        # access token issued to our own app client.
        if claims["token_use"] != "access":  # noqa: S105 - a token type, not a secret
            raise InvalidTokenError("not an access token")
        if claims["client_id"] != self._client_id:
            raise InvalidTokenError("token was issued to another app client")
        return claims["sub"]


def _bearer_token(header: str | None) -> str:
    scheme, _, token = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise InvalidTokenError("no bearer token")
    return token.strip()
