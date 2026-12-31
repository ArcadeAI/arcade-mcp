"""
JWKS-based token validator for MCP Resource Servers.

Implements OAuth 2.1 Resource Server token validation using JWT with JWKS.
"""

import binascii
import math
import time
from typing import Any, cast

import httpx
from joserfc import jws, jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet, KeySetSerialization
from joserfc.jws import JWSRegistry
from joserfc.registry import HeaderParameter

from arcade_mcp_server.resource_server.base import (
    AccessTokenValidationOptions,
    AuthenticationError,
    InvalidTokenError,
    ResourceOwner,
    ResourceServerValidator,
    TokenExpiredError,
    _validate_scope_token,
)

SUPPORTED_ALGORITHMS = {
    # RSA
    "RS256",
    "RS384",
    "RS512",
    # ECDSA
    "ES256",
    "ES384",
    "ES512",
    # RSA-PSS
    "PS256",
    "PS384",
    "PS512",
    # EdDSA
    "Ed25519",
    "EdDSA",
}

# EdDSA algorithm aliases
EDDSA_ALGORITHMS = {"Ed25519", "EdDSA"}

# Custom JWS registry that allows additional header params beyond joserfc's default
_ACCESS_TOKEN_REGISTRY = JWSRegistry(
    header_registry={
        "iss": HeaderParameter("Issuer", "str"),
        "aud": HeaderParameter("Audience", "str"),
    },
    algorithms=list(SUPPORTED_ALGORITHMS),
)


class JWKSTokenValidator(ResourceServerValidator):
    """JWKS-based JWT token validator for simple, explicit token validation.

    This validator fetches public keys from a JWKS endpoint and validates
    JWT access tokens against them. Use this when you need direct control
    over token validation without OAuth discovery support.
    """

    def __init__(
        self,
        jwks_uri: str,
        issuer: str | list[str],
        audience: str | list[str],
        algorithm: str = "RS256",
        cache_ttl: int = 3600,
        validation_options: AccessTokenValidationOptions | None = None,
    ):
        """Initialize JWKS token validator.

        Args:
            jwks_uri: URL to fetch JWKS
            issuer: Token issuer or list of allowed issuers
            audience: Token audience or list of allowed audiences (typically your MCP server's canonical URL)
            algorithm: Signature algorithm. Default RS256.
            cache_ttl: JWKS cache TTL in seconds
            validation_options: Access token validation options

        Raises:
            ValueError: If required fields not provided or algorithm unsupported

        Example:
            ```python
            validator = JWKSTokenValidator(
                jwks_uri="https://auth.example.com/jwks",
                issuer="https://auth.example.com",
                audience="https://mcp.example.com/mcp",
            )

            # Multiple issuers
            validator = JWKSTokenValidator(
                jwks_uri="https://auth.example.com/jwks",
                issuer=["https://auth1.example.com", "https://auth2.example.com"],
                audience="https://mcp.example.com/mcp",
            )

            # Multiple audiences (e.g., URL migration)
            validator = JWKSTokenValidator(
                jwks_uri="https://auth.example.com/jwks",
                issuer="https://auth.example.com",
                audience=["https://old-mcp.example.com/mcp", "https://new-mcp.example.com/mcp"],
            )

            # Different algorithm
            validator = JWKSTokenValidator(
                jwks_uri="https://auth.example.com/jwks",
                issuer="https://auth.example.com",
                audience="https://mcp.example.com/mcp",
                algorithm="ES256",
            )
            ```
        """
        if algorithm not in SUPPORTED_ALGORITHMS:
            raise ValueError(
                f"Unsupported algorithm '{algorithm}'. "
                f"Supported asymmetric algorithms: {', '.join(sorted(SUPPORTED_ALGORITHMS))}"
            )

        if validation_options is None:
            validation_options = AccessTokenValidationOptions()

        self.jwks_uri = jwks_uri
        self.issuer = issuer
        self.audience = audience
        self.algorithm = algorithm
        self.validation_options = validation_options

        self._cache_ttl = cache_ttl
        self._http_client = httpx.AsyncClient(timeout=10.0)
        self._jwks_cache: dict[str, Any] | None = None
        self._cache_timestamp: float = 0

    def _normalize_algorithm(self, alg: str) -> str:
        """Normalize algorithm name for comparison.

        EdDSA has multiple names (EdDSA, Ed25519) that should be treated as equivalent.

        Args:
            alg: Algorithm name

        Returns:
            Normalized algorithm name
        """
        return "Ed25519" if alg in EDDSA_ALGORITHMS else alg

    def _algorithms_match(self, alg1: str, alg2: str) -> bool:
        """Check if two algorithm names match (considering EdDSA aliases).

        Args:
            alg1: First algorithm name
            alg2: Second algorithm name

        Returns:
            True if algorithms match
        """
        return self._normalize_algorithm(alg1) == self._normalize_algorithm(alg2)

    async def _fetch_jwks(self) -> dict[str, Any]:
        """Fetch JWKS with caching.

        Returns:
            JWKS dictionary containing public keys

        Raises:
            AuthenticationError: If JWKS cannot be fetched
        """
        current_time = time.time()

        # Use cached JWKS if it's still valid
        if self._jwks_cache and (current_time - self._cache_timestamp) < self._cache_ttl:
            return self._jwks_cache

        try:
            response = await self._http_client.get(self.jwks_uri)
            response.raise_for_status()
            jwks: dict[str, Any] = response.json()
            self._jwks_cache = jwks
            self._cache_timestamp = current_time
        except httpx.HTTPError as e:
            raise AuthenticationError(f"Failed to fetch JWKS: {e}") from e
        else:
            return jwks

    def _get_headers_without_verification(self, token: str) -> dict[str, Any]:
        """Extract header from JWT without verification.

        Args:
            token: JWT token string

        Returns:
            Header dictionary containing 'alg', 'kid', etc.

        Raises:
            InvalidTokenError: If token format is invalid
        """
        try:
            # Use joserfc's extract_compact to parse JWT without verification
            obj = jws.extract_compact(token.encode())
            return obj.headers()
        except (JoseError, ValueError, binascii.Error) as e:
            raise InvalidTokenError(f"Invalid JWT format: {e}") from e

    def _find_signing_key(self, jwks: dict[str, Any], token: str) -> Any:
        """Find the signing key from JWKS that matches the token's kid.

        Args:
            jwks: JSON Web Key Set
            token: JWT token

        Returns:
            Key object from joserfc KeySet

        Raises:
            InvalidTokenError: If no matching key found or algorithm mismatch
        """
        header = self._get_headers_without_verification(token)
        kid = header.get("kid")
        token_alg = header.get("alg")

        # Validate token algorithm matches configuration (prevent algorithm confusion)
        if token_alg and not self._algorithms_match(token_alg, self.algorithm):
            raise InvalidTokenError(
                f"Token algorithm '{token_alg}' doesn't match "
                f"configured algorithm '{self.algorithm}'"
            )

        try:
            key_set = KeySet.import_key_set(cast(KeySetSerialization, jwks))
        except Exception as e:
            raise InvalidTokenError(f"Failed to import JWKS: {e}") from e

        # Find key by kid
        for key in key_set.keys:
            if key.kid == kid:
                key_alg = key.alg
                if key_alg and not self._algorithms_match(key_alg, self.algorithm):
                    raise InvalidTokenError(
                        f"Key algorithm '{key_alg}' doesn't match "
                        f"configured algorithm '{self.algorithm}'"
                    )
                return key

        raise InvalidTokenError("No matching key found in JWKS")

    @staticmethod
    def _validate_numeric_date(value: Any, claim_name: str) -> int | float:
        """Validate that a JWT NumericDate claim is a finite int or float (not bool)."""
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise InvalidTokenError(f"Token '{claim_name}' claim must be a finite number")
        return value

    def _decode_token(self, token: str, signing_key: Any) -> dict[str, Any]:
        """Decode and verify the provided JWT token.

        Uses jwt.decode for signature verification and payload parsing, then
        performs time-based claims validation manually for leeway handling

        Args:
            token: JWT token
            signing_key: Key object from joserfc

        Returns:
            Decoded token claims

        Raises:
            TokenExpiredError: Token has expired
            InvalidTokenError: Token validation failed
        """
        if self.algorithm in EDDSA_ALGORITHMS:
            algorithms = list(EDDSA_ALGORITHMS)
        else:
            algorithms = [self.algorithm]

        # First, verify signature & decode payload
        try:
            result = jwt.decode(
                token, signing_key, algorithms=algorithms, registry=_ACCESS_TOKEN_REGISTRY
            )
        except JoseError as e:
            raise InvalidTokenError(f"Token signature verification failed: {e}") from e

        decoded = result.claims

        # Validate time based claims with leeway support
        current_time = int(time.time())
        leeway = self.validation_options.leeway

        if self.validation_options.verify_exp:
            exp_raw = decoded.get("exp")
            if exp_raw is None:
                raise InvalidTokenError("Token missing 'exp' claim")
            exp = self._validate_numeric_date(exp_raw, "exp")
            if exp + leeway < current_time:
                raise TokenExpiredError("Token has expired")

        if self.validation_options.verify_iat:
            iat_raw = decoded.get("iat")
            if iat_raw is not None:
                iat = self._validate_numeric_date(iat_raw, "iat")
                if iat - leeway > current_time:
                    raise InvalidTokenError("Token issued in the future")

        if self.validation_options.verify_nbf:
            nbf_raw = decoded.get("nbf")
            if nbf_raw is not None:
                nbf = self._validate_numeric_date(nbf_raw, "nbf")
                if nbf - leeway > current_time:
                    raise InvalidTokenError("Token not yet valid")

        # Manually validate issuer (if enabled)
        if self.validation_options.verify_iss:
            token_iss = decoded.get("iss")
            if isinstance(self.issuer, list):
                if token_iss not in self.issuer:
                    raise InvalidTokenError(
                        f"Token issuer '{token_iss}' not in allowed issuers: {self.issuer}"
                    )
            else:
                if token_iss != self.issuer:
                    raise InvalidTokenError(
                        f"Token issuer '{token_iss}' doesn't match expected '{self.issuer}'"
                    )

        # Always validate audience
        token_aud = decoded.get("aud")
        if token_aud is None:
            token_audiences: list[str] = []
        elif isinstance(token_aud, str):
            token_audiences = [token_aud]
        elif isinstance(token_aud, list) and all(isinstance(aud, str) for aud in token_aud):
            token_audiences = token_aud
        else:
            raise InvalidTokenError("Token 'aud' claim must be a string or list of strings")

        expected_audiences = [self.audience] if isinstance(self.audience, str) else self.audience

        # Token is valid if any of its aud values match any of our expected values
        if not (set(token_audiences) & set(expected_audiences)):
            raise InvalidTokenError(
                f"Token audience {token_aud} doesn't match expected {self.audience}"
            )

        return decoded

    def _extract_user_id(self, decoded: dict[str, Any]) -> str:
        """Extract and validate user_id from decoded token.

        Args:
            decoded: Decoded token claims

        Returns:
            User ID from 'sub' claim

        Raises:
            InvalidTokenError: If 'sub' claim is missing or not a non-empty string
        """
        user_id = decoded.get("sub")
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidTokenError("Token missing or invalid 'sub' claim")
        return user_id

    def _extract_client_id(self, decoded: dict[str, Any]) -> str | None:
        """Extract client ID from decoded token.

        Args:
            decoded: Decoded token claims

        Returns:
            Client identifier, or None if the token names no client. Task
            isolation is keyed on this value, so it must never fall back to a
            placeholder that unrelated clients would share.
        """
        for claim in ("client_id", "azp"):
            value = decoded.get(claim)
            if isinstance(value, str) and value.strip():
                return value
        return None

    def _extract_granted_scopes(self, decoded: dict[str, Any]) -> frozenset[str]:
        """Parse granted scopes from JWT claims.

        Order of precedence: ``scope`` (OAuth-canonical, string) >
        ``scp`` (vendor convention, list). Tolerant: never raises.
        Tokens that violate the RFC 6749 ``scope-token`` grammar are
        silently filtered. A single quirky IdP-issued token MUST NOT
        401 the request, but it MUST NOT survive into ``granted_scopes``
        either: downstream paths (logs, diagnostic strings, future
        header integration) may surface these tokens, and ``base.py``
        explicitly warns malformed tokens corrupt ``WWW-Authenticate``
        headers.

        Operators with non-conformant IdPs subclass and override this
        method to relax the filter.

        Args:
            decoded: Decoded token claims

        Returns:
            Frozenset of OAuth scope tokens (validated against the
            RFC 6749 ``scope-token`` grammar)
        """
        raw = decoded.get("scope")
        if isinstance(raw, str):
            candidates = raw.split()
        else:
            scp = decoded.get("scp")
            if isinstance(scp, list):
                candidates = [t for t in scp if isinstance(t, str)]
            elif isinstance(scp, str):
                candidates = scp.split()
            else:
                return frozenset()
        valid: list[str] = []
        for token in candidates:
            if not token:
                continue
            try:
                _validate_scope_token(token)
            except ValueError:
                continue
            valid.append(token)
        return frozenset(valid)

    async def validate_token(self, token: str) -> ResourceOwner:
        """Validate JWT and return authenticated resource owner.

        Always validates (cannot be disabled):
        - Token signature using JWKS public key
        - Subject (sub claim) exists
        - Audience (aud claim) matches configured audience(s)

        Optionally validates (controlled by validation_options, all default to True):
        - Expiration (exp claim) - verify_exp
        - Issued-at time (iat claim) - verify_iat
        - Not-before time (nbf claim) - verify_nbf
        - Issuer (iss claim) matches configured issuer(s) - verify_iss

        Clock skew tolerance can be configured via validation_options.leeway (in seconds).

        Args:
            token: JWT Bearer token

        Returns:
            ResourceOwner with user_id, client_id, and claims

        Raises:
            TokenExpiredError: Token has expired
            InvalidTokenError: Token signature, algorithm, audience, or issuer is invalid
            AuthenticationError: Other validation errors
        """
        try:
            jwks = await self._fetch_jwks()
            signing_key = self._find_signing_key(jwks, token)
            decoded = self._decode_token(token, signing_key)
            user_id = self._extract_user_id(decoded)
            client_id = self._extract_client_id(decoded)
            raw_email = decoded.get("email")
            email = raw_email if isinstance(raw_email, str) else None
            granted_scopes = self._extract_granted_scopes(decoded)

            return ResourceOwner(
                user_id=user_id,
                client_id=client_id,
                email=email,
                granted_scopes=granted_scopes,
                claims=decoded,
            )

        except (InvalidTokenError, TokenExpiredError):
            raise
        except Exception as e:
            raise AuthenticationError(f"Token validation failed: {e}") from e

    async def close(self) -> None:
        """Close the HTTP client."""
        await self._http_client.aclose()
