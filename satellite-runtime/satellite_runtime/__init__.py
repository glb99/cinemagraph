"""Shared, model-agnostic FastAPI lifecycle toolkit for cinemagraph's satellite
services (clipseg/stable-audio/sdxl).

Every satellite used to hand-write the same idle-TTL/busy-watchdog/health
mechanics independently -- see sdxl/app.py's own docstring for the fullest
version of that pattern, and docs/experiments/2026-08-21-model-lifecycle-prior-art.md
for why it exists at all. docs/DESIGN.md's decision log (§7) forbids the satellites sharing
code with each other, for a real reason: it stops one model's *domain*
assumptions leaking into another's. This package is a deliberate, scoped
exception to that rule, not a quiet erosion of it -- it carries zero
model-specific knowledge (no diffusers/transformers/stable-audio-tools
import, nothing that knows what SDXL or CLIPSeg *is*). The moment this
package would need to know that, it stops belonging here and the logic goes
back into the satellite's own app.py.

A satellite using this package defines a `ModelSpec` (its own `load`/`unload`/
`is_loaded` closures over its module-global pipeline object, plus a rough
VRAM/download footprint for `/diagnose`), builds a `SatelliteRuntime` from it,
mounts `runtime.router()` for the common `/health`/`/diagnose`/`/initialize`/
`/status`/`/cleanup` surface, calls `runtime.start_supervisor()` at startup,
and wraps its own `/generate`-equivalent route body in `runtime.tracked_call()`
so idle-TTL bookkeeping and the busy watchdog see that request the same way
they'd see an explicit `/initialize`.

Known scope reduction, disclosed rather than silently assumed: `/initialize`'s
progress stream reports whatever phase/step/total a `ModelSpec.load` callback
chooses to report (typically a download phase, then a fixed-step load phase --
see each satellite's own migration), not true byte-level Hugging Face Hub
download progress. Wiring into `huggingface_hub`'s own tqdm-based hooks for
real byte counts is a real follow-up, not done here.
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import shutil
import time
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import torch
from fastapi import APIRouter, HTTPException
from starlette.responses import JSONResponse, StreamingResponse

__all__ = [
    "CheckResult",
    "ModelSpec",
    "SatelliteRuntime",
]

# A step-progress callback a ModelSpec.load implementation calls as it works,
# e.g. on_step("download", 0, 1) then on_step("load", i, 7) per diffusers
# pipeline component. phase is a free-form string ("download"/"load"/whatever
# the model's own loading sequence naturally breaks into); step/total let the
# UI render "component 4/7" without the toolkit knowing what a "component" is.
StepCallback = Callable[[str, int, int], None]


@dataclass(frozen=True)
class CheckResult:
    """One line of a /diagnose report -- a name, a pass/fail, and why."""

    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class ModelSpec:
    """Everything a satellite must supply; everything else is generic.

    `load`/`unload`/`is_loaded` close over the satellite's own module-global
    pipeline object(s) -- this package never holds a reference to the model
    itself, only to the fact that one might be loaded. `load` receives a
    StepCallback so it can report its own download/load progress; it runs
    inside `asyncio.to_thread` (see SatelliteRuntime._run_initialize), so it
    may block freely (network I/O, `from_pretrained`, `.to(device)`, ...).

    `vram_mb`/`download_mb` are static, measured-not-computed estimates (the
    same numbers already documented in each satellite's own docstring/compose
    comment) used only for /diagnose's headroom checks -- never for admission
    control, which is core's job (see docs/DESIGN.md sec 3.8), not this
    in-process toolkit's.
    """

    name: str
    load: Callable[[StepCallback], None]
    unload: Callable[[], None]
    is_loaded: Callable[[], bool]
    vram_mb: int = 0
    download_mb: int = 0
    # Best-effort "are the weights already on disk" check -- e.g. a
    # huggingface_hub cache lookup. None means "unknown"; /diagnose reports
    # that rather than guessing.
    weights_cached: Callable[[], bool] | None = None
    extra_checks: Iterable[Callable[[], CheckResult]] = field(default_factory=tuple)


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


class SatelliteRuntime:
    """Owns the generic lifecycle state -- lock, timestamps, status, the
    idle-TTL/busy-watchdog supervisor -- for one ModelSpec.

    One instance per satellite process, constructed once at import time
    (mirrors each satellite's previous module-global `_pipe`/`_last_used`/
    `_generation_lock` pattern, just moved behind this class instead of
    hand-duplicated).
    """

    def __init__(
        self,
        spec: ModelSpec,
        *,
        model_ttl: int | None = None,
        busy_timeout: int | None = None,
    ) -> None:
        self._spec = spec
        # Same env vars, same defaults, same Immich-style 0-means-forever
        # semantics as every satellite already used individually.
        self._model_ttl = (
            model_ttl if model_ttl is not None else int(os.environ.get("MODEL_TTL", "900"))
        )
        self._busy_timeout = (
            busy_timeout
            if busy_timeout is not None
            else int(os.environ.get("BUSY_TIMEOUT", "1200"))
        )
        self._lock = asyncio.Lock()
        self._last_used = 0.0
        self._inflight_since: float | None = None
        # cold / initializing / ready -- "busy"/"stuck" are derived from
        # inflight_since + is_loaded() rather than stored, so there is one
        # source of truth for "is a call in flight" between /health and the
        # supervisor.
        self._status = "cold"
        self._lock_acquire_timeout = 5.0

    # -- used by the satellite's own generation route(s) --------------------

    @asynccontextmanager
    async def tracked_call(self):
        """Wrap a satellite's own /generate-equivalent body in this so idle-TTL
        and the busy watchdog see that request exactly like an /initialize
        call -- stamped on both sides so the reaper can't decide the model is
        idle mid-call, and cleared in a `finally` so a request that raises
        (e.g. a normal CUDA OOM) isn't mistaken for a wedge.
        """
        async with self._lock:
            self._last_used = self._inflight_since = time.monotonic()
            try:
                yield
            finally:
                self._inflight_since = None
                self._last_used = time.monotonic()

    def load_now(self) -> None:
        """Synchronous, blocking load -- for PRELOAD=1 at startup, before the
        event loop is serving requests, so there is nothing to keep responsive
        yet and no reason to route through the SSE machinery.
        """
        if self._spec.is_loaded():
            return
        self._spec.load(lambda phase, step, total: None)
        self._status = "ready" if self._spec.is_loaded() else "cold"

    def start_supervisor(self) -> asyncio.Task | None:
        """Call once from the satellite's FastAPI startup event. Returns None
        (schedules nothing) when both timers are disabled, matching every
        satellite's existing `if MODEL_TTL > 0 or BUSY_TIMEOUT > 0` guard.
        """
        if self._model_ttl <= 0 and self._busy_timeout <= 0:
            return None
        return asyncio.create_task(self._supervise())

    # -- the generic route surface -------------------------------------------

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.get("/health")
        async def health():
            return self._health_body()

        @router.get("/status")
        async def status():
            return {
                "status": self._status,
                "model_loaded": self._spec.is_loaded(),
                "inflight_seconds": self._inflight_seconds(),
            }

        @router.get("/diagnose")
        async def diagnose():
            return self._diagnose()

        @router.post("/initialize")
        async def initialize():
            if self._spec.is_loaded():
                return JSONResponse({"phase": "ready", "already_loaded": True})
            if self._status == "initializing":
                raise HTTPException(409, "already initializing")
            return StreamingResponse(self._run_initialize(), media_type="text/event-stream")

        @router.post("/cleanup")
        async def cleanup():
            # Checked *before* touching the lock, not just inside it: a real
            # generation holds self._lock for its whole duration (see
            # tracked_call), so acquiring the lock unconditionally here would
            # block this response for however long that generation takes
            # instead of returning 409 promptly -- exactly the "waited on the
            # lock a stuck call holds" failure the idle reaper already had to
            # be fixed for once (see docs/experiments/2026-08-21-model-lifecycle-prior-art.md).
            if self._inflight_since is not None:
                raise HTTPException(409, "a generation is in flight")
            async with self._lock:
                # Re-checked: a generation could have started between the
                # check above and acquiring the lock.
                if self._inflight_since is not None:
                    raise HTTPException(409, "a generation is in flight")
                self._unload()
            return {"status": "cold"}

        return router

    # -- internals ------------------------------------------------------------

    def _inflight_seconds(self) -> float | None:
        if self._inflight_since is None:
            return None
        return round(time.monotonic() - self._inflight_since, 1)

    def _is_wedged(self) -> bool:
        inflight = self._inflight_seconds()
        return self._busy_timeout > 0 and inflight is not None and inflight >= self._busy_timeout

    def _health_body(self) -> JSONResponse:
        wedged = self._is_wedged()
        return JSONResponse(
            {
                "status": "stuck" if wedged else "ok",
                "device": "cuda" if torch.cuda.is_available() else "cpu",
                "model_loaded": self._spec.is_loaded(),
                "inflight_seconds": self._inflight_seconds(),
            },
            status_code=503 if wedged else 200,
        )

    def _diagnose(self) -> dict[str, Any]:
        spec = self._spec
        cuda_available = torch.cuda.is_available()
        free_vram_mb = total_vram_mb = None
        checks: list[CheckResult] = [CheckResult("cuda_available", cuda_available)]

        if cuda_available:
            free_bytes, total_bytes = torch.cuda.mem_get_info()
            free_vram_mb = free_bytes // (1024 * 1024)
            total_vram_mb = total_bytes // (1024 * 1024)
            if spec.vram_mb:
                checks.append(
                    CheckResult(
                        "vram_headroom",
                        free_vram_mb >= spec.vram_mb,
                        f"{free_vram_mb} MiB free, ~{spec.vram_mb} MiB needed",
                    )
                )

        weights_cached = spec.weights_cached() if spec.weights_cached else None
        if spec.download_mb and not weights_cached:
            hf_home = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface"))
            probe_dir = hf_home if hf_home.exists() else Path(hf_home.anchor or "/")
            free_disk_mb = shutil.disk_usage(probe_dir).free // (1024 * 1024)
            checks.append(
                CheckResult(
                    "disk_space",
                    free_disk_mb >= spec.download_mb,
                    f"{free_disk_mb} MiB free, ~{spec.download_mb} MiB needed to download",
                )
            )

        for extra_check in spec.extra_checks:
            checks.append(extra_check())

        return {
            "cuda_available": cuda_available,
            "device_name": torch.cuda.get_device_name(0) if cuda_available else None,
            "free_vram_mb": free_vram_mb,
            "total_vram_mb": total_vram_mb,
            "weights_cached": weights_cached,
            "checks": [vars(c) for c in checks],
            "ok": all(c.ok for c in checks),
        }

    def _unload(self) -> None:
        """Drops the model and returns its VRAM to the driver -- gc.collect()
        before empty_cache() because empty_cache() only releases blocks the
        allocator already considers free, so the objects owning those tensors
        must actually be collected first.
        """
        self._spec.unload()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        self._status = "cold"

    async def _run_initialize(self):
        async with self._lock:
            if self._spec.is_loaded():
                yield _sse({"phase": "ready", "already_loaded": True})
                return
            self._status = "initializing"
            queue: asyncio.Queue = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def on_step(phase: str, step: int, total: int) -> None:
                loop.call_soon_threadsafe(
                    queue.put_nowait, {"phase": phase, "step": step, "total": total}
                )

            async def run_load() -> Exception | None:
                try:
                    await asyncio.to_thread(self._spec.load, on_step)
                    return None
                except Exception as exc:  # noqa: BLE001 -- reported to the SSE stream, not swallowed
                    return exc
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, None)

            task = asyncio.create_task(run_load())
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    yield _sse(item)
            finally:
                error = await task

            if error is not None:
                self._status = "cold"
                yield _sse({"phase": "error", "detail": str(error)})
            elif self._spec.is_loaded():
                self._status = "ready"
                self._last_used = time.monotonic()
                yield _sse({"phase": "ready"})
            else:
                # load() returned without raising but the model still isn't
                # reported loaded -- a spec bug, not a normal failure path,
                # but still something the stream must resolve rather than
                # leave hanging at "initializing" forever.
                self._status = "cold"
                yield _sse({"phase": "error", "detail": "load() completed but is_loaded() is False"})

    def _poll_interval(self) -> int:
        deadlines = [t for t in (self._model_ttl, self._busy_timeout) if t > 0]
        return max(1, min(30, min(deadlines))) if deadlines else 30

    def _exit_if_wedged(self) -> None:
        """Kills this process when a call has held the model past
        BUSY_TIMEOUT -- see docs/experiments/2026-08-21-model-lifecycle-prior-art.md
        for why this is the only thing that reliably works (a hung CUDA call
        doesn't raise into Python, so there's nothing to catch, and
        torch.cuda.empty_cache() can't return memory a wedged interpreter
        still owns). The container's restart policy is what turns this into
        recovery rather than an outage.
        """
        if not self._is_wedged():
            return
        print(
            f"FATAL: {self._spec.name} call in flight for "
            f"{self._inflight_seconds():.0f}s, past BUSY_TIMEOUT={self._busy_timeout}s. "
            "Assuming wedged; exiting to release the GPU.",
            flush=True,
        )
        os._exit(1)  # noqa: SLF001 -- deliberate, see docstring

    async def _supervise(self) -> None:
        interval = self._poll_interval()
        while True:
            await asyncio.sleep(interval)
            self._exit_if_wedged()
            if self._model_ttl <= 0 or not self._spec.is_loaded():
                continue
            if (
                self._inflight_since is not None
                or time.monotonic() - self._last_used < self._model_ttl
            ):
                continue
            try:
                await asyncio.wait_for(self._lock.acquire(), timeout=self._lock_acquire_timeout)
            except TimeoutError:
                continue
            try:
                if self._spec.is_loaded() and time.monotonic() - self._last_used >= self._model_ttl:
                    print(f"Unloading {self._spec.name} (idle).", flush=True)
                    self._unload()
            finally:
                self._lock.release()
