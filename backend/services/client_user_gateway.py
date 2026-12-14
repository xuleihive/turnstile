from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol, cast
from uuid import UUID, uuid4

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, generate_private_key
from pydantic import AwareDatetime, SecretStr

from turnstile_core.domain.client_gateway import GatewayUserIdentity, gateway_token_audience
from turnstile_core.domain.models import StrictModel
from turnstile_core.security import CredentialCipher

GATEWAY_TOKEN_LIFETIME = timedelta(hours=1)
JWT_ONLY_TOKEN_LIFETIME = timedelta(minutes=15)


class GatewaySigningStore(Protocol):
    def active_gateway_signing_key(self) -> dict[str, Any] | None: ...

    def gateway_signing_key(
        self, key_id: UUID, private_key_cipher: bytes, public_key: dict[str, Any],
    ) -> dict[str, Any]: ...


class IssuedGatewayToken(StrictModel):
    access_token: SecretStr
    token_type: Literal["Bearer"] = "Bearer"
    expires_at: AwareDatetime


def gateway_verification_key(private_key: RSAPrivateKey, key_id: str) -> dict[str, Any]:
    public = cast(dict[str, Any], json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(
        private_key.public_key(),
    )))
    return {
        "kty": public["kty"], "n": public["n"], "e": public["e"],
        "kid": key_id, "use": "sig", "alg": "RS256",
    }


def load_gateway_signer(
    store: GatewaySigningStore, cipher: CredentialCipher,
) -> tuple[RSAPrivateKey, str, dict[str, Any]]:
    current = store.active_gateway_signing_key()
    if current is None:
        candidate = generate_private_key(public_exponent=65537, key_size=3072)
        candidate_key_id = uuid4()
        public = gateway_verification_key(candidate, str(candidate_key_id))
        encoded = candidate.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        current = store.gateway_signing_key(candidate_key_id, cipher.encrypt(encoded), public)
    decoded = cipher.decrypt(current["private_key_cipher"])
    if decoded is None:
        raise ValueError("Gateway signing key ciphertext is missing")
    private = serialization.load_pem_private_key(decoded.encode("ascii"), password=None)
    if not isinstance(private, RSAPrivateKey) or private.key_size < 2048:
        raise ValueError("Gateway signing key must be an RSA private key")
    key_id = str(current["id"])
    public = gateway_verification_key(private, key_id)
    if public != current["public_key"]:
        raise ValueError("Gateway signing key does not match its public verification key")
    return private, key_id, public


def issue_gateway_user_token(
    private_key: RSAPrivateKey,
    key_id: str,
    issuer: str,
    identity: GatewayUserIdentity,
    *,
    now: datetime,
    session_expires_at: datetime,
    scope: Literal["Model.Invoke", "Model.Invoke.Images"] = "Model.Invoke",
    image_revision: int | None = None,
    jwt_only: bool = False,
    gateway_url: str | None = None,
) -> IssuedGatewayToken:
    if now.utcoffset() is None or session_expires_at.utcoffset() is None:
        raise ValueError("Gateway token timestamps must include a timezone")
    expiry = min(
        now + (JWT_ONLY_TOKEN_LIFETIME if jwt_only else GATEWAY_TOKEN_LIFETIME),
        session_expires_at,
    )
    if int(expiry.timestamp()) <= int(now.timestamp()):
        raise ValueError("An expired session cannot issue a gateway token")
    claims = identity.model_dump(mode="json")
    claims.update({
        "iss": issuer,
        "aud": gateway_token_audience(
            identity.gateway_profile_id, jwt_only=jwt_only, gateway_url=gateway_url,
        ),
        "sub": str(identity.user_id),
        "sid": str(identity.grant_id),
        "tid": str(identity.gateway_profile_id),
        "oid": str(identity.user_id),
        "jti": str(uuid4()),
        "iat": int(now.timestamp()),
        "exp": int(expiry.timestamp()),
        "scp": scope,
    })
    if jwt_only:
        claims["credential_version"] = "2"
    if scope == "Model.Invoke.Images":
        if image_revision is None or image_revision < 1:
            raise ValueError("An image capability requires its current authorization revision")
        claims["image_revision"] = image_revision
    encoded = jwt.encode(
        claims, private_key, algorithm="RS256", headers={"kid": key_id, "typ": "at+jwt"},
    )
    return IssuedGatewayToken(access_token=SecretStr(encoded), expires_at=expiry)