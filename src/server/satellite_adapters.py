"""Adapters implementing satellite_ports.SatellitePort.

RuntimeSatelliteAdapter is the one concrete implementation for all three
satellite-runtime-based satellites (clipseg/stable-audio/sdxl) -- they expose
an identical route surface, so one adapter class serves all three; only
which OptionalService (config.py) it points at differs. Same shape as
generation_adapters.py's SDXLAdapter/ACEStepAdapter, applied to the
lifecycle contract instead of generation.

AcestepLifecycleAdapter exists only so the registry can list `acestep`
uniformly alongside the other three; ACE-Step is upstream's own image and
was never migrated onto satellite-runtime (see docker-compose.yml's own
comment on why it eager-loads instead), so it has no /diagnose/initialize/
status/cleanup routes to proxy to at all.
"""

from collections.abc import AsyncIterator

import httpx
from fastapi import HTTPException

from .config import OptionalService

# /initialize can legitimately run for minutes (a cold multi-GB download
# plus load) -- no fixed timeout would be honest here, unlike the plain
# request/response calls _external_service.call_optional_service makes.
_NO_TIMEOUT = httpx.Timeout(None, connect=10.0)


def _unavailable(service: OptionalService) -> HTTPException:
    """Same message shape as _external_service.call_optional_service's,
    kept as a separate small helper here rather than imported: that
    function buffers a full response, which /initialize's streaming call
    below can't use (see RuntimeSatelliteAdapter.initialize's own note)."""
    return HTTPException(
        503, f"{service.name} is unavailable: no {service.env_var} configured."
    )


def _unreachable(service: OptionalService) -> HTTPException:
    return HTTPException(
        503, f"{service.name} is unavailable: unreachable or returned an error."
    )


class RuntimeSatelliteAdapter:
    supports_lifecycle = True

    def __init__(
        self,
        service: OptionalService,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        # `transport` defaults to None (real network) and exists purely for
        # tests -- `httpx.MockTransport` plugs in here the same way
        # generation_adapters.py's adapters take an injectable `call_service`,
        # without needing a second seam just for this class.
        self._service = service
        self._transport = transport

    async def diagnose(self) -> dict:
        if not self._service.url:
            raise _unavailable(self._service)
        try:
            async with httpx.AsyncClient(
                timeout=10.0, transport=self._transport
            ) as client:
                resp = await client.get(f"{self._service.url}/diagnose")
                resp.raise_for_status()
                return resp.json()
        except httpx.HTTPError:
            raise _unreachable(self._service)

    async def initialize(self) -> AsyncIterator[bytes]:
        """Relays the satellite's own SSE stream byte-for-byte rather than
        parsing and re-emitting it -- core doesn't need to understand the
        progress payloads to forward them, and re-serializing them would be
        one more place for the two sides to drift. Not built on
        _external_service.call_optional_service: that helper awaits a full
        response before returning, which would buffer the entire multi-
        minute download/load instead of streaming it to the caller as it
        happens -- defeating the whole point of a progress stream.
        """
        if not self._service.url:
            raise _unavailable(self._service)
        try:
            async with httpx.AsyncClient(
                timeout=_NO_TIMEOUT, transport=self._transport
            ) as client:
                async with client.stream(
                    "POST", f"{self._service.url}/initialize"
                ) as resp:
                    resp.raise_for_status()
                    async for chunk in resp.aiter_bytes():
                        yield chunk
        except httpx.HTTPError:
            raise _unreachable(self._service)

    async def status(self) -> dict:
        if not self._service.url:
            raise _unavailable(self._service)
        try:
            async with httpx.AsyncClient(
                timeout=10.0, transport=self._transport
            ) as client:
                resp = await client.get(f"{self._service.url}/status")
                resp.raise_for_status()
                return resp.json()
        except httpx.HTTPError:
            raise _unreachable(self._service)

    async def cleanup(self) -> dict:
        if not self._service.url:
            raise _unavailable(self._service)
        try:
            async with httpx.AsyncClient(
                timeout=30.0, transport=self._transport
            ) as client:
                resp = await client.post(f"{self._service.url}/cleanup")
                resp.raise_for_status()
                return resp.json()
        except httpx.HTTPError:
            raise _unreachable(self._service)


class AcestepLifecycleAdapter:
    """`acestep` doesn't run satellite-runtime (see this module's own
    docstring) -- every method here exists only to satisfy SatellitePort's
    shape and must never actually be called; server/routers/satellites.py
    checks `supports_lifecycle` first and returns 501 instead, the same
    `supports_remix` gate generation_registry.py already uses for
    Lyria3Adapter.remix().
    """

    supports_lifecycle = False

    async def diagnose(self) -> dict:
        raise NotImplementedError("acestep does not support the lifecycle contract")

    async def initialize(self) -> AsyncIterator[bytes]:
        raise NotImplementedError("acestep does not support the lifecycle contract")
        yield b""  # pragma: no cover -- makes this a generator to match the port's shape

    async def status(self) -> dict:
        raise NotImplementedError("acestep does not support the lifecycle contract")

    async def cleanup(self) -> dict:
        raise NotImplementedError("acestep does not support the lifecycle contract")
