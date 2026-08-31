"""Covers server/routers/satellites.py (docs/DESIGN.md sec 5.11) at the
route level -- unknown/unsupported-satellite error shapes and the admission-
control eviction sequence in POST /satellites/{name}/initialize. Adapter-
level behavior (the actual HTTP calls to a satellite) is covered by
test_satellite_adapters.py; this file only exercises the router's own
lookup/gating/eviction logic, via fakes registered the same way
test_api_smoke.py registers fake generation adapters.
"""

import pytest
from fastapi.testclient import TestClient

from server import satellite_registry
from server.app import app
from server.config import Settings, get_settings


@pytest.fixture
def api_client(tmp_path):
    app.dependency_overrides[get_settings] = lambda: Settings(
        data_dir=tmp_path / "data", frontend_dist_dir=tmp_path / "frontend-dist"
    )
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


class _FakeSatellite:
    supports_lifecycle = True

    def __init__(self, status="cold"):
        self.status_value = status
        self.cleanup_calls = 0

    async def diagnose(self):
        return {"ok": True}

    async def status(self):
        return {"status": self.status_value}

    async def cleanup(self):
        self.cleanup_calls += 1
        self.status_value = "cold"
        return {"status": "cold"}

    async def initialize(self):
        yield b'data: {"phase": "ready"}\n\n'


def test_list_satellites_includes_every_registered_one(api_client):
    body = api_client.get("/satellites").json()
    names = {s["name"] for s in body["satellites"]}
    # Registered unconditionally at app import time (server/app.py).
    assert {"clipseg", "stable-audio", "sdxl", "acestep"} <= names
    acestep = next(s for s in body["satellites"] if s["name"] == "acestep")
    assert acestep["supports_lifecycle"] is False


def test_unknown_satellite_is_404(api_client):
    resp = api_client.get("/satellites/no-such-satellite/diagnose")
    assert resp.status_code == 404


def test_acestep_lifecycle_routes_are_501(api_client):
    # acestep doesn't run satellite-runtime -- see AcestepLifecycleAdapter's
    # own docstring. Every lifecycle route must degrade cleanly rather than
    # 500 when someone (or the UI) calls it anyway.
    assert api_client.get("/satellites/acestep/diagnose").status_code == 501
    assert api_client.get("/satellites/acestep/status").status_code == 501
    assert api_client.post("/satellites/acestep/cleanup").status_code == 501
    assert api_client.post("/satellites/acestep/initialize").status_code == 501


def test_diagnose_and_cleanup_proxy_to_the_registered_adapter(api_client):
    fake = _FakeSatellite()
    satellite_registry.register_satellite("test-router-fake", fake)
    try:
        assert api_client.get("/satellites/test-router-fake/diagnose").json() == {
            "ok": True
        }
        assert api_client.post("/satellites/test-router-fake/cleanup").json() == {
            "status": "cold"
        }
        assert fake.cleanup_calls == 1
    finally:
        del satellite_registry._SATELLITES["test-router-fake"]


def test_initialize_evicts_the_other_gpu_class_satellite_first(api_client):
    """sdxl and stable-audio are this project's two GPU-class satellites
    (satellite_registry.GPU_CLASS_SATELLITES) -- they can't both hold this
    project's one card at once. Initializing one while the other reports
    'ready' must evict the other first, visibly, as an 'evicting' SSE event
    ahead of the target's own stream -- this is what replaces
    `just gpu-image`/`gpu-audio`'s manual container-stop dance with a live,
    user-triggered swap (docs/DESIGN.md sec 5.11).
    """
    target = _FakeSatellite(status="cold")
    other = _FakeSatellite(status="ready")
    original_target = satellite_registry.get_satellite("sdxl")
    original_other = satellite_registry.get_satellite("stable-audio")
    satellite_registry.register_satellite("sdxl", target)
    satellite_registry.register_satellite("stable-audio", other)
    try:
        with api_client.stream("POST", "/satellites/sdxl/initialize") as resp:
            body = b"".join(resp.iter_bytes()).decode()
        assert other.cleanup_calls == 1
        assert '"phase": "evicting"' in body
        assert '"satellite": "stable-audio"' in body
        assert '"phase": "ready"' in body
    finally:
        satellite_registry.register_satellite("sdxl", original_target)
        satellite_registry.register_satellite("stable-audio", original_other)


def test_initialize_does_not_evict_when_the_other_satellite_is_already_cold(api_client):
    target = _FakeSatellite(status="cold")
    other = _FakeSatellite(status="cold")
    original_target = satellite_registry.get_satellite("sdxl")
    original_other = satellite_registry.get_satellite("stable-audio")
    satellite_registry.register_satellite("sdxl", target)
    satellite_registry.register_satellite("stable-audio", other)
    try:
        with api_client.stream("POST", "/satellites/sdxl/initialize") as resp:
            body = b"".join(resp.iter_bytes()).decode()
        assert other.cleanup_calls == 0
        assert "evicting" not in body
    finally:
        satellite_registry.register_satellite("sdxl", original_target)
        satellite_registry.register_satellite("stable-audio", original_other)


def test_initialize_never_evicts_clipseg(api_client):
    """clipseg runs on CPU by default and never contends for VRAM (see
    clipseg/app.py's own docstring) -- it must be excluded from admission
    control even though it's a satellite-runtime-based satellite too."""
    clipseg_fake = _FakeSatellite(status="ready")
    target = _FakeSatellite(status="cold")
    original_clipseg = satellite_registry.get_satellite("clipseg")
    original_target = satellite_registry.get_satellite("sdxl")
    satellite_registry.register_satellite("clipseg", clipseg_fake)
    satellite_registry.register_satellite("sdxl", target)
    try:
        with api_client.stream("POST", "/satellites/sdxl/initialize") as resp:
            resp.read()
        assert clipseg_fake.cleanup_calls == 0
    finally:
        satellite_registry.register_satellite("clipseg", original_clipseg)
        satellite_registry.register_satellite("sdxl", original_target)
