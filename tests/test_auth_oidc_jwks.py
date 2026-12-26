"""The issuer's key set: fetched once, shared, and refetched at most once a floor (AUTH-9)."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from jwks import Issuer, issuer_fixture  # noqa: F401

from kubed.mcp import _oidc
from kubed.mcp._oidc import OidcVerifier
from kubed.mcp.auth import OidcSettings


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    """The floor's clock, moved by hand; the event loop keeps the real one."""
    now = [1000.0]
    monkeypatch.setattr(_oidc, "monotonic", lambda: now[0])
    return now


def _verifier(issuer: Issuer) -> OidcVerifier:
    return OidcVerifier(OidcSettings(**issuer.oidc()))


async def test_a_burst_of_unknown_keys_fetches_once(issuer: Issuer, clock) -> None:
    verifier = _verifier(issuer)
    burst = [issuer.mint(kid=f"k{n}") for n in range(20)]
    for _ in range(2):  # at once, then again inside the floor
        assert await asyncio.gather(*map(verifier.verify_token, burst)) == [None] * 20
    assert await verifier.verify_token(issuer.mint()) is not None
    assert issuer.fetches == 1


async def test_concurrent_misses_share_a_cancelled_fetch(issuer: Issuer) -> None:
    verifier = _verifier(issuer)
    issuer.gate.clear()
    first = asyncio.create_task(verifier.verify_token(issuer.mint()))
    while issuer.fetches == 0:
        await asyncio.sleep(0.01)
    second = asyncio.create_task(verifier.verify_token(issuer.mint()))
    await asyncio.sleep(0.01)  # the second waits behind the first
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    issuer.gate.set()
    assert await second is not None
    assert issuer.fetches == 1


@pytest.mark.parametrize("how", ["down", "closed"])
async def test_an_unreachable_issuer_refuses(issuer: Issuer, how: str) -> None:
    if how == "down":
        issuer.down = True
    else:
        issuer.close()
    assert await _verifier(issuer).verify_token(issuer.mint()) is None


async def test_the_last_good_set_answers_inside_the_floor(
    issuer: Issuer, clock
) -> None:
    verifier = _verifier(issuer)
    assert await verifier.verify_token(issuer.mint()) is not None
    issuer.down = True
    assert await verifier.verify_token(issuer.mint(kid="new")) is None
    assert issuer.fetches == 1
    clock[0] += 61
    assert await verifier.verify_token(issuer.mint(kid="new")) is None
    assert issuer.fetches == 2
    assert await verifier.verify_token(issuer.mint()) is not None


async def test_a_rotated_key_gets_in_after_the_floor(issuer: Issuer, clock) -> None:
    verifier = _verifier(issuer)
    assert await verifier.verify_token(issuer.mint()) is not None
    rotated = RSAKeyPair.generate()
    issuer.publish(rotated, "rotated")
    jwt = issuer.mint(keys=rotated, kid="rotated")
    assert await verifier.verify_token(jwt) is None
    clock[0] += 59
    assert await verifier.verify_token(jwt) is None
    clock[0] += 2
    assert await verifier.verify_token(jwt) is not None
    assert issuer.fetches == 2
