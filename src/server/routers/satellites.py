"""GET /satellites, GET /satellites/{name}/diagnose,
POST /satellites/{name}/initialize (SSE), POST /satellites/{name}/cleanup --
the per-satellite lifecycle contract described in docs/DESIGN.md sec 5.11.
See server/app.py's module docstring for the general routing conventions
this follows.

Admission control (evicting whichever other GPU-class satellite currently
holds this project's one card before initializing a new one) lives in
initialize() below rather than in satellite_registry.py itself -- the
registry is just a lookup table, and "who gets evicted" is request-handling
policy, the same split server/service.py already draws between
generation_registry.py (lookup) and the job functions (policy).
"""

import json

from fastapi import APIRouter, HTTPException
from starlette.responses import StreamingResponse

from ..satellite_registry import (
    GPU_CLASS_SATELLITES,
    available_satellites,
    get_satellite,
)

router = APIRouter(prefix="/satellites", tags=["satellites"])


def _get_or_404(name: str):
    try:
        return get_satellite(name)
    except KeyError:
        raise HTTPException(404, f"No such satellite: '{name}'")


def _require_lifecycle(name: str, adapter) -> None:
    if not adapter.supports_lifecycle:
        raise HTTPException(
            501,
            f"'{name}' does not support the lifecycle contract (diagnose/initialize/cleanup).",
        )


@router.get("")
async def list_satellites() -> dict:
    return {
        "satellites": [
            {"name": name, "supports_lifecycle": get_satellite(name).supports_lifecycle}
            for name in available_satellites()
        ]
    }


@router.get("/{name}/diagnose")
async def diagnose(name: str) -> dict:
    adapter = _get_or_404(name)
    _require_lifecycle(name, adapter)
    return await adapter.diagnose()


@router.get("/{name}/status")
async def status(name: str) -> dict:
    adapter = _get_or_404(name)
    _require_lifecycle(name, adapter)
    return await adapter.status()


@router.post("/{name}/cleanup")
async def cleanup(name: str) -> dict:
    adapter = _get_or_404(name)
    _require_lifecycle(name, adapter)
    return await adapter.cleanup()


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


async def _initialize_stream(name: str, adapter):
    # Admission control: this project's one GPU can hold at most one of the
    # GPU-class satellites at a time (docs/experiments/2026-08-18-lazy-model-
    # ttl-and-hf-cache-volumes.md). Evicting the other one here, as a visible
    # step in the same stream the caller is already watching, is what lets
    # this replace `just gpu-image`/`gpu-audio`'s manual container-stop dance
    # with a live, user-triggered swap -- see docs/DESIGN.md sec 5.11.
    if name in GPU_CLASS_SATELLITES:
        for other_name in GPU_CLASS_SATELLITES:
            if other_name == name:
                continue
            other = get_satellite(other_name)
            if not other.supports_lifecycle:
                continue
            try:
                other_status = await other.status()
            except HTTPException:
                continue  # not configured/reachable -- nothing to evict
            if other_status.get("status") in ("ready", "initializing"):
                yield _sse({"phase": "evicting", "satellite": other_name})
                try:
                    await other.cleanup()
                except HTTPException:
                    pass  # best-effort -- the target satellite still gets to try loading
    async for chunk in adapter.initialize():
        yield chunk


@router.post("/{name}/initialize")
async def initialize(name: str) -> StreamingResponse:
    adapter = _get_or_404(name)
    _require_lifecycle(name, adapter)
    return StreamingResponse(
        _initialize_stream(name, adapter), media_type="text/event-stream"
    )
