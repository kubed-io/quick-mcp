"""A real OIDC issuer for tests: RSA keys, published over loopback HTTP.

Real HTTP on purpose: the verifier under test fetches ``jwks_uri`` itself, and a mocked
fetch would test the mock. Lifted from selenium-flow's ``tests/jwks.py``.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from joserfc import jwt
from joserfc.jwk import RSAKey

KID = "test-key"
AUDIENCE = "https://mcp.example.com"


class Issuer:
    """One issuer: its signing key under ``KID``, and any key ``publish`` adds."""

    def __init__(self) -> None:
        self.keys = RSAKeyPair.generate()
        self._served: list[dict[str, Any]] = []
        self.publish(self.keys, KID)
        self.audience = AUDIENCE
        self.fetches = 0  # key set GETs served, a failed one included
        self.down = False  # answer 503, as an issuer mid-outage would
        self.gate = threading.Event()  # cleared, a GET waits for it: a slow issuer
        self.gate.set()
        issuer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # the stdlib's name
                issuer.fetches += 1
                issuer.gate.wait(10)
                if issuer.down:
                    self.send_response(503)
                    self.end_headers()
                    return
                body = json.dumps({"keys": issuer._served}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # A short poll, so close() doesn't wait out the stdlib's 0.5 s.
        threading.Thread(
            target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        port = self.http.server_address[1]
        self.issuer = f"http://127.0.0.1:{port}/realms/example"
        self.jwks_uri = f"{self.issuer}/protocol/openid-connect/certs"

    def publish(self, keys: RSAKeyPair, kid: str) -> None:
        """Adds ``keys``' public half to the served set, under ``kid``."""
        jwk = RSAKey.import_key(keys.public_key).as_dict(private=False)
        self._served = [*self._served, jwk | {"kid": kid, "use": "sig", "alg": "RS256"}]

    def mint(
        self,
        *,
        keys: RSAKeyPair | None = None,
        kid: str = KID,
        subject: str = "6b0f",
        claims: dict[str, Any] | None = None,
        **overrides: Any,
    ) -> str:
        """A JWT this issuer would sign; ``overrides`` go to ``RSAKeyPair.create_token``."""
        added = {"preferred_username": "alice", "roles": ["mcp"]} | (claims or {})
        return (keys or self.keys).create_token(
            subject=subject,
            issuer=overrides.pop("issuer", self.issuer),
            audience=overrides.pop("audience", self.audience),
            expires_in_seconds=overrides.pop("expires_in_seconds", 300),
            additional_claims=added,
            kid=kid,
            **overrides,
        )

    def mint_raw(self, claims: dict[str, Any], *, alg: str = "RS256") -> str:
        """Signs exactly these claims with the issuer's key: ``mint`` always sets ``exp``."""
        key = RSAKey.import_key(self.keys.private_key.get_secret_value())
        return jwt.encode({"alg": alg, "kid": KID}, claims, key, algorithms=[alg])

    def oidc(self, **items: Any) -> dict[str, Any]:
        """The ``oidc`` section's mapping for this issuer, with ``items`` over it."""
        found = {"issuer": self.issuer, "audience": self.audience}
        return found | {"jwks_uri": self.jwks_uri} | items

    def close(self) -> None:
        self.gate.set()
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture(name="issuer")
def issuer_fixture() -> Iterator[Issuer]:
    """Import it into a test module to take ``issuer``."""
    found = Issuer()
    yield found
    found.close()
