"""Who is calling: an Amazon Cognito access token goes in, a tenant id comes out (crawler_architecture.md 11.75, 11.110).

The service never asks Cognito about a token. Cognito signs each access token with its private key; this module fetches the pool's public
keys once (a JWKS file at a fixed address, cached, fetched again when a token names a key it has not seen) and checks:
  - the signature (RS256 only, so a token cannot choose a weaker algorithm),
  - the issuer is this user pool, the token has not expired,
  - `token_use` is "access" (an ID token is refused) and `client_id` is this app client.
The tenant id is derived from the token's `sub` (one user is one tenant): "t_" plus the first 16 hex characters of the SHA-256 of the `sub`,
so it has the same shape as every tenant id before it and the same user always gets the same id.

A token that does not pass is None (the server answers 401, saying nothing about why). Not being able to fetch the keys is `AuthUnavailable`
(503): that is not the caller's fault.

`delete_login(token)` (11.176) deletes the token's user from the pool (`AdminDeleteUser`, by the access token's `username` claim); only the ingestion API
uses it, and its role needs `cognito-idp:AdminDeleteUser` on the pool. A user that is already gone counts as deleted.

Settings (indexer.config, from the environment): INDEXER_COGNITO_POOL_ID (like "us-east-1_AbCdEfGhI"; the region is its first part) and
INDEXER_COGNITO_CLIENT_ID. Without them `make_authenticator` returns None and the servers fall back to the local tenants file.
"""

import hashlib

import jwt

from indexer.config import COGNITO_CLIENT_ID, COGNITO_POOL_ID


class AuthUnavailable(RuntimeError):
    """The pool's public keys could not be fetched, so no token can be checked right now."""


def tenant_id_of(sub: str) -> str:
    return "t_" + hashlib.sha256(sub.encode()).hexdigest()[:16]


class CognitoVerifier:
    def __init__(self, pool_id: str, client_id: str, keys=None, cognito=None) -> None:
        region, separator, _ = pool_id.partition("_")
        if not region or not separator or not client_id:
            raise ValueError("the pool id looks like us-east-1_AbCdEfGhI, and the app client id is needed")
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
        self.client_id, self.pool_id, self._cognito = client_id, pool_id, cognito  # `cognito` is for tests; made on first use otherwise
        self._keys = keys or jwt.PyJWKClient(self.issuer + "/.well-known/jwks.json", timeout=5)  # `keys` is for tests

    def claims_of(self, token: str) -> dict | None:
        """The token's claims when it passes every check above, else None."""
        try:
            key = self._keys.get_signing_key_from_jwt(token).key
        except jwt.PyJWKClientConnectionError:
            raise AuthUnavailable("the user pool's public keys could not be fetched") from None
        except jwt.PyJWTError:
            return None  # not a token, or signed with a key the pool does not have
        try:
            claims = jwt.decode(token, key, algorithms=["RS256"], issuer=self.issuer,
                                options={"require": ["exp", "iss", "sub"], "verify_aud": False})  # an access token has no `aud`
        except jwt.PyJWTError:
            return None
        sub = claims.get("sub")
        if claims.get("token_use") != "access" or claims.get("client_id") != self.client_id or not isinstance(sub, str) or not sub:
            return None
        return claims

    def tenant_of(self, token: str) -> str | None:
        claims = self.claims_of(token)
        return tenant_id_of(claims["sub"]) if claims else None

    def delete_login(self, token: str) -> str:
        """Delete the token's user from the pool: "deleted", or "gone" when there was no such user any more. Raises on any other failure (no rights, no network)."""
        claims = self.claims_of(token)
        if claims is None:
            raise PermissionError("the token is not valid")
        username = claims.get("username") or claims["sub"]
        if self._cognito is None:
            import boto3

            self._cognito = boto3.client("cognito-idp", region_name=self.pool_id.partition("_")[0])
        try:
            self._cognito.admin_delete_user(UserPoolId=self.pool_id, Username=username)
        except self._cognito.exceptions.UserNotFoundException:
            return "gone"
        return "deleted"


def make_verifier() -> CognitoVerifier | None:
    """The verifier for the configured pool, or None when no pool is configured (local use: the tenants file)."""
    if not COGNITO_POOL_ID and not COGNITO_CLIENT_ID:
        return None
    return CognitoVerifier(COGNITO_POOL_ID, COGNITO_CLIENT_ID)


def make_authenticator():
    """`tenant_of(token)` for the configured pool, or None when no pool is configured (local use: the tenants file)."""
    verifier = make_verifier()
    return verifier.tenant_of if verifier else None
