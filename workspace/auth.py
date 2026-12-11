"""Who is calling. The service is not an access boundary: an MCP gateway upstream decides who may reach it and which
tools each caller may use. The service only needs to know, for attribution, which person and client a call is
for, and to refuse anyone who is neither the gateway nor a known direct client.

Three ways in, any combination:
  JWT     a token the gateway signs per call (LiteLLM's mcp_jwt_signer guardrail, or any gateway with a JWKS URL).
          Verified against the gateway's keys, issuer and audience; the user and client come from its claims.
  gateway a static token held only by the gateway, which names the user in a header it sets itself.
  direct  a static token per client (home, service accounts such as the gardener). The token's name is the identity.

Only gateway and JWT callers may set the run ID (X-Agent-Run) directly: a direct client could otherwise label its
commits with another session's run.
"""
from __future__ import annotations

import hashlib, hmac, logging, re, threading, time
from dataclasses import dataclass, field
from typing import Mapping

log = logging.getLogger("workspace-mcp")

NAME_RE = re.compile(r"[\w.@+\-]{1,128}")    # also keeps names out of git trailers and author lines unchanged


@dataclass
class Caller:
    name: str
    client: str = ""          # '' : take the MCP clientInfo name
    via: str = ""             # gateway name, '' for a direct token
    trusted: bool = False     # may set the run ID by header


@dataclass
class JwtConfig:
    jwks_url: str
    issuer: str
    audience: str
    user_claim: str = "sub"
    client_claims: tuple[str, ...] = ("client_id", "azp", "appid")
    name: str = "gateway"


@dataclass
class Auth:
    tokens: dict[str, str] = field(default_factory=dict)      # direct clients: name -> token
    hashed: dict[str, str] = field(default_factory=dict)      # direct clients from caller files: name -> sha256
    gateways: dict[str, str] = field(default_factory=dict)    # gateways: name -> token
    jwt: JwtConfig | None = None
    user_header: str = "x-workspace-user"
    client_header: str = "x-workspace-client"
    callers_reloaded: bool = False                            # caller files are read on every sync

    def __post_init__(self):
        self._jwks = None
        self._cache: dict[str, tuple[Caller, float]] = {}
        self._mu = threading.Lock()
        if not (self.tokens or self.gateways or self.jwt or self.callers_reloaded):
            raise ValueError("no way in: set WS_TOKEN_*, WS_GATEWAY_TOKEN_*, WS_JWT_* or caller files")

    def describe(self) -> dict:
        return {"direct": sorted({*self.tokens, *self.hashed}), "gateways": sorted(self.gateways),
                "jwt": ({"issuer": self.jwt.issuer, "audience": self.jwt.audience} if self.jwt else None)}

    @staticmethod
    def _match(table: dict[str, str], token: str) -> str | None:
        for name, t in table.items():
            if t and hmac.compare_digest(t.encode(), token.encode()):
                return name
        return None

    def authenticate(self, headers: Mapping[str, str]) -> Caller | None:
        """None: not authenticated. Raises ValueError for a gateway call that names an unusable user."""
        auth = headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return None
        token = auth[7:].strip()
        name = self._match(self.tokens, token) or self._match(self.hashed, hashlib.sha256(token.encode()).hexdigest())
        if name:
            return Caller(name=name)
        gw = self._match(self.gateways, token)
        if gw:
            user = headers.get(self.user_header, "").strip() or gw
            client = headers.get(self.client_header, "").strip()
            if not NAME_RE.fullmatch(user) or (client and not NAME_RE.fullmatch(client)):
                raise ValueError(f"gateway {gw} sent an unusable {self.user_header} or {self.client_header}")
            return Caller(name=user, client=client, via=gw, trusted=True)
        if self.jwt and token.count(".") == 2:
            return self._verify_jwt(token)
        return None

    def _verify_jwt(self, token: str) -> Caller | None:
        import jwt                                 # PyJWT[crypto], a dependency of the MCP SDK
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.time()
        with self._mu:
            hit = self._cache.get(key)
            if hit and hit[1] > now:
                return hit[0]
        try:
            if self._jwks is None:
                self._jwks = jwt.PyJWKClient(self.jwt.jwks_url, cache_keys=True, lifespan=3600)
            signing = self._jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, signing.key, algorithms=["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"],
                                audience=self.jwt.audience, issuer=self.jwt.issuer, leeway=30,
                                options={"require": ["exp", "iss", "aud"]})
        except Exception as e:                     # any failure is a refusal; the reason goes to the log only
            log.info("jwt refused: %s", type(e).__name__ + (f": {e}" if str(e) else ""))
            return None
        user = str(claims.get(self.jwt.user_claim) or "")
        client = next((str(claims[c]) for c in self.jwt.client_claims if claims.get(c)), "")
        if not NAME_RE.fullmatch(user) or (client and not NAME_RE.fullmatch(client)):
            log.info("jwt refused: unusable %s or client claim", self.jwt.user_claim)
            return None
        caller = Caller(name=user, client=client, via=self.jwt.name, trusted=True)
        with self._mu:
            if len(self._cache) > 5000:
                self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
            self._cache[key] = (caller, min(float(claims["exp"]), now + 600))
        return caller
