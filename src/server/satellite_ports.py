"""Port (interface) for the per-satellite lifecycle contract.

See docs/DESIGN.md sec 5.11: every satellite built on `satellite-runtime`
(`clipseg`/`stable-audio`/`sdxl`) exposes the identical `/diagnose`/
`/initialize`/`/status`/`/cleanup` surface, so `core` talks to all three
through one interface rather than bespoke code per satellite -- the same
"genuine peers behind one shared call shape" idea `generation_ports.py`
already applies to generation backends (sec 3.6).

`acestep` (upstream's own image) still implements this port so the registry
can list it uniformly, but degrades every method to "not supported" behind
`supports_lifecycle = False` -- see `AcestepLifecycleAdapter`'s own
docstring in `satellite_adapters.py`. Callers must check that flag before
calling any of the four methods, the same pattern
`generation_registry.available_music_remix_generators()` already uses for
`MusicGenerator.remix()`.
"""

from collections.abc import AsyncIterator
from typing import Protocol


class SatellitePort(Protocol):
    supports_lifecycle: bool

    async def diagnose(self) -> dict: ...

    def initialize(self) -> AsyncIterator[bytes]:
        """An async generator of raw SSE bytes, relayed to the caller as-is
        -- core doesn't need to parse the progress events it forwards, only
        stream them through."""
        ...

    async def status(self) -> dict: ...

    async def cleanup(self) -> dict: ...
