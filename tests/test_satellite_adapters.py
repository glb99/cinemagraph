"""Covers satellite_ports.py/satellite_adapters.py/satellite_registry.py
(docs/DESIGN.md sec 5.11) at the adapter level, same coverage shape
test_generation_ports.py already gives generation_ports.py/
generation_adapters.py/generation_registry.py.

RuntimeSatelliteAdapter takes an injectable httpx transport (like
generation_adapters.py's adapters take an injectable call_service) so these
tests never touch the network -- httpx.MockTransport stands in for a real
satellite-runtime-based satellite.
"""

import httpx
import pytest
from fastapi import HTTPException

from server.config import OptionalService
from server.satellite_adapters import AcestepLifecycleAdapter, RuntimeSatelliteAdapter
from server.satellite_registry import (
    available_satellites,
    get_satellite,
    register_satellite,
)

_SERVICE = OptionalService("http://sdxl.invalid", "Image generation", "SDXL_URL")


def _adapter(handler) -> RuntimeSatelliteAdapter:
    return RuntimeSatelliteAdapter(_SERVICE, transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_diagnose_returns_the_satellites_own_json():
    def handler(request):
        assert request.url.path == "/diagnose"
        return httpx.Response(200, json={"cuda_available": False, "ok": True})

    result = await _adapter(handler).diagnose()
    assert result == {"cuda_available": False, "ok": True}


@pytest.mark.anyio
async def test_status_returns_the_satellites_own_json():
    def handler(request):
        assert request.url.path == "/status"
        return httpx.Response(200, json={"status": "ready"})

    result = await _adapter(handler).status()
    assert result == {"status": "ready"}


@pytest.mark.anyio
async def test_cleanup_posts_and_returns_the_satellites_own_json():
    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/cleanup"
        return httpx.Response(200, json={"status": "cold"})

    result = await _adapter(handler).cleanup()
    assert result == {"status": "cold"}


@pytest.mark.anyio
async def test_initialize_relays_sse_bytes_unchanged():
    body = b'data: {"phase": "load", "step": 1, "total": 1}\n\ndata: {"phase": "ready"}\n\n'

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/initialize"
        return httpx.Response(
            200, content=body, headers={"content-type": "text/event-stream"}
        )

    chunks = [chunk async for chunk in _adapter(handler).initialize()]
    assert b"".join(chunks) == body


@pytest.mark.anyio
async def test_unconfigured_service_raises_503_without_a_network_call():
    unconfigured = OptionalService(None, "Image generation", "SDXL_URL")
    adapter = RuntimeSatelliteAdapter(unconfigured)

    with pytest.raises(HTTPException) as exc_info:
        await adapter.diagnose()
    assert exc_info.value.status_code == 503
    assert "SDXL_URL" in exc_info.value.detail


@pytest.mark.anyio
async def test_unreachable_service_raises_503():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(HTTPException) as exc_info:
        await _adapter(handler).status()
    assert exc_info.value.status_code == 503


@pytest.mark.anyio
async def test_acestep_adapter_degrades_every_method():
    adapter = AcestepLifecycleAdapter()
    assert adapter.supports_lifecycle is False
    with pytest.raises(NotImplementedError):
        await adapter.diagnose()
    with pytest.raises(NotImplementedError):
        await adapter.status()
    with pytest.raises(NotImplementedError):
        await adapter.cleanup()
    with pytest.raises(NotImplementedError):
        async for _ in adapter.initialize():
            pass


def test_registry_get_register_list_roundtrip():
    fake = AcestepLifecycleAdapter()
    register_satellite("test-satellite-registry-fake", fake)
    try:
        assert get_satellite("test-satellite-registry-fake") is fake
        assert "test-satellite-registry-fake" in available_satellites()
    finally:
        from server import satellite_registry

        del satellite_registry._SATELLITES["test-satellite-registry-fake"]


def test_registry_unknown_name_raises_key_error():
    with pytest.raises(KeyError):
        get_satellite("no-such-satellite")
