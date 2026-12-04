import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from interceptors.token_verifier import CognitoTokenVerifier, InvalidTokenError

ISSUER = "https://cognito-idp.eu-central-1.amazonaws.com/eu-central-1_TEST"
CLIENT = "our-app-client"

COGNITO_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ATTACKER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeKeys:
    """Plays Cognito's JWKS endpoint: always answers with Cognito's public key."""

    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key=COGNITO_KEY.public_key())


def make_token(key=COGNITO_KEY, algorithm="RS256", **overrides):
    claims = {
        "sub": "abc-111",
        "iss": ISSUER,
        "client_id": CLIENT,
        "token_use": "access",
        "exp": int(time.time()) + 600,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=algorithm)


@pytest.fixture
def verifier():
    return CognitoTokenVerifier(ISSUER, CLIENT, keys=FakeKeys())


def test_a_genuine_access_token_gives_its_sub(verifier):
    assert verifier.verify(f"Bearer {make_token()}") == "abc-111"


@pytest.mark.parametrize(
    "header",
    [None, "", "Bearer", "Bearer   ", "Basic abc", make_token()],
    ids=["none", "empty", "no-token", "blank-token", "other-scheme", "no-scheme"],
)
def test_no_bearer_token_is_rejected(verifier, header):
    with pytest.raises(InvalidTokenError):
        verifier.verify(header)


@pytest.mark.parametrize(
    ("name", "token"),
    [
        ("forged: signed by someone else's key", lambda: make_token(key=ATTACKER_KEY)),
        ("expired", lambda: make_token(exp=int(time.time()) - 60)),
        (
            "another pool",
            lambda: make_token(iss="https://cognito-idp.eu-central-1.amazonaws.com/other"),
        ),
        ("an ID token, not an access token", lambda: make_token(token_use="id")),  # noqa: S106 - a token type
        ("issued to another app", lambda: make_token(client_id="someone-elses-app")),
        ("no expiry at all", lambda: make_token(exp=None)),
        ("no sub", lambda: make_token(sub=None)),
        ("alg none (unsigned)", lambda: make_token(key=None, algorithm="none")),
        (
            "HS256 instead of RS256",
            lambda: make_token(key="a-shared-secret-of-32-bytes-long!", algorithm="HS256"),
        ),
    ],
)
def test_untrustworthy_tokens_are_rejected(verifier, name, token):
    with pytest.raises(InvalidTokenError):
        verifier.verify(f"Bearer {token()}")


def test_unreachable_keys_fail_closed():
    class BrokenKeys:
        def get_signing_key_from_jwt(self, token):
            raise jwt.PyJWKClientConnectionError("cognito unreachable")

    verifier = CognitoTokenVerifier(ISSUER, CLIENT, keys=BrokenKeys())

    with pytest.raises(InvalidTokenError):
        verifier.verify(f"Bearer {make_token()}")


def test_production_default_fetches_keys_from_the_pool():
    verifier = CognitoTokenVerifier(ISSUER, CLIENT)

    assert verifier._keys.uri == f"{ISSUER}/.well-known/jwks.json"
