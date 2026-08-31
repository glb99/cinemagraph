"""Registry of SatellitePort adapters -- same shape as generation_registry.py
(sec 3.6), applied to the per-satellite lifecycle contract (docs/DESIGN.md
sec 5.11) instead of generation backends. Populated once at import time in
app.py, exactly like the generation registry.
"""

from .satellite_ports import SatellitePort

# GPU-class: mutually exclusive on this project's 8GB card
# (docs/experiments/2026-08-18-lazy-model-ttl-and-hf-cache-volumes.md).
# Admission control (server/routers/satellites.py) only evicts within this
# set. clipseg is excluded on purpose -- it runs on CPU by default and never
# contends for VRAM (see clipseg/app.py's own docstring), so initializing it
# should never evict a GPU satellite that's actually using the card.
GPU_CLASS_SATELLITES = ("stable-audio", "sdxl")

_SATELLITES: dict[str, SatellitePort] = {}


def register_satellite(name: str, adapter: SatellitePort) -> None:
    _SATELLITES[name] = adapter


def get_satellite(name: str) -> SatellitePort:
    try:
        return _SATELLITES[name]
    except KeyError:
        raise KeyError(
            f"No satellite registered as '{name}'. "
            f"Available: {', '.join(_SATELLITES) or '(none)'}"
        )


def available_satellites() -> tuple[str, ...]:
    return tuple(_SATELLITES)
