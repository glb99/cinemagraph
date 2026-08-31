"""Exercises SatelliteRuntime's generic mechanics against a fake model --
CPU-only, no GPU needed, and no real torch model is loaded anywhere here.
"""

import asyncio
import time

import httpx
import pytest
from fastapi import FastAPI

from satellite_runtime import CheckResult, ModelSpec, SatelliteRuntime


class FakeModel:
    """Stands in for a satellite's own module-global pipeline object."""

    def __init__(self):
        self.loaded = False
        self.load_calls = 0

    def load(self, on_step):
        on_step("download", 0, 1)
        on_step("download", 1, 1)
        on_step("load", 0, 2)
        on_step("load", 1, 2)
        on_step("load", 2, 2)
        self.loaded = True
        self.load_calls += 1

    def unload(self):
        self.loaded = False

    def is_loaded(self):
        return self.loaded


def _build_app(model: FakeModel, runtime: SatelliteRuntime) -> FastAPI:
    app = FastAPI()
    app.include_router(runtime.router())
    return app


def _make_runtime(model: FakeModel, **kwargs) -> SatelliteRuntime:
    spec = ModelSpec(
        name="fake",
        load=model.load,
        unload=model.unload,
        is_loaded=model.is_loaded,
        vram_mb=0,
        download_mb=0,
    )
    return SatelliteRuntime(spec, **kwargs)


@pytest.mark.anyio
async def test_health_reports_cold_state():
    model = FakeModel()
    runtime = _make_runtime(model, model_ttl=0, busy_timeout=0)
    app = _build_app(model, runtime)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t") as c:
        resp = await c.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["model_loaded"] is False
        assert body["status"] == "ok"


@pytest.mark.anyio
async def test_diagnose_runs_extra_checks():
    model = FakeModel()
    spec = ModelSpec(
        name="fake",
        load=model.load,
        unload=model.unload,
        is_loaded=model.is_loaded,
        extra_checks=(lambda: CheckResult("hf_token", False, "HF_TOKEN not set"),),
    )
    runtime = SatelliteRuntime(spec, model_ttl=0, busy_timeout=0)
    app = _build_app(model, runtime)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t") as c:
        resp = await c.get("/diagnose")
        assert resp.status_code == 200
        body = resp.json()
        names = {c["name"] for c in body["checks"]}
        assert "hf_token" in names
        assert body["ok"] is False


@pytest.mark.anyio
async def test_initialize_streams_progress_and_reaches_ready():
    model = FakeModel()
    runtime = _make_runtime(model, model_ttl=0, busy_timeout=0)
    app = _build_app(model, runtime)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t") as c:
        async with c.stream("POST", "/initialize") as resp:
            assert resp.status_code == 200
            events = []
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    events.append(line[len("data: ") :])
    assert model.loaded is True
    assert '"phase": "ready"' in events[-1]
    assert any('"phase": "download"' in e for e in events)
    assert any('"phase": "load"' in e for e in events)

    status_resp = await httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://t"
    ).get("/status")
    assert status_resp.json()["status"] == "ready"


@pytest.mark.anyio
async def test_initialize_when_already_loaded_short_circuits():
    model = FakeModel()
    model.loaded = True
    runtime = _make_runtime(model, model_ttl=0, busy_timeout=0)
    app = _build_app(model, runtime)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t") as c:
        resp = await c.post("/initialize")
        assert resp.status_code == 200
        assert resp.json()["already_loaded"] is True
        assert model.load_calls == 0


@pytest.mark.anyio
async def test_cleanup_unloads_and_refuses_during_inflight_call():
    model = FakeModel()
    model.loaded = True
    runtime = _make_runtime(model, model_ttl=0, busy_timeout=0)
    app = _build_app(model, runtime)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t") as c:
        resp = await c.post("/cleanup")
        assert resp.status_code == 200
        assert model.loaded is False

    model.loaded = True
    async with runtime.tracked_call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t") as c:
            resp = await c.post("/cleanup")
            assert resp.status_code == 409
    assert model.loaded is True


@pytest.mark.anyio
async def test_idle_ttl_unloads_after_timeout():
    model = FakeModel()
    model.loaded = True
    runtime = _make_runtime(model, model_ttl=1, busy_timeout=0)
    runtime._last_used = time.monotonic()
    task = runtime.start_supervisor()
    assert task is not None
    try:
        await asyncio.sleep(2.5)
        assert model.loaded is False
    finally:
        task.cancel()


@pytest.fixture
def anyio_backend():
    return "asyncio"
