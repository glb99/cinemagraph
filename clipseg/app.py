"""FastAPI wrapper around CLIPSeg (via transformers) for text-prompted
semantic masking.

Same reason this exists as a service rather than a call-per-shell-out: the
model stays resident *between* requests instead of paying the
checkpoint-load / device-init cost on every one. See
clipseg/README.md for the /segment contract this implements and
why CLIPSeg is loaded through transformers rather than the timojl/clipseg
repo directly (the latter isn't a real PyPI package).

Lifecycle (idle-TTL unload, busy watchdog, /health, /diagnose, /initialize,
/status, /cleanup) is `satellite_runtime`'s job now, not this file's -- see
that package's own docstring for why sharing it is a deliberate, scoped
exception to docs/DESIGN.md's decision log (§7) "isolated services never share code
with each other" rule (it carries no CLIPSeg-specific knowledge at all).
This file only supplies the three things that *are* CLIPSeg-specific: how to
load the model, how to unload it, and the actual /segment inference.
"""
import asyncio
import io
import os

import numpy as np
import torch
from fastapi import FastAPI, File, Form, UploadFile
from PIL import Image
from satellite_runtime import ModelSpec, SatelliteRuntime
from starlette.responses import Response
from transformers import CLIPSegForImageSegmentation, CLIPSegProcessor

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
MODEL_NAME = "CIDAS/clipseg-rd64-refined"
# Load at startup instead of on first /segment call. Off by default for the
# same reason as the other satellites: eager loading is what made a service
# hold its memory while idle.
PRELOAD = os.environ.get("PRELOAD", "").lower() in ("1", "true", "yes")

_model = None
_processor = None


def _load(on_step) -> None:
    global _model, _processor
    on_step("load", 0, 1)
    print(f"Loading {MODEL_NAME} on {DEVICE} ...")
    _processor = CLIPSegProcessor.from_pretrained(MODEL_NAME)
    _model = CLIPSegForImageSegmentation.from_pretrained(MODEL_NAME).to(DEVICE)
    _model.eval()
    print("Model loaded.")
    on_step("load", 1, 1)


def _unload() -> None:
    global _model, _processor
    _model = None
    _processor = None


def _is_loaded() -> bool:
    return _model is not None


# CLIPSeg is by far the smallest of the three owned satellites -- a few
# hundred MB, and it currently runs on CPU here since this service's
# Dockerfile installs the CPU torch wheel. vram_mb is left at 0 (the
# toolkit's /diagnose then skips the VRAM-headroom check) since that number
# would be misleading for a service that doesn't use the GPU by default.
spec = ModelSpec(
    name="clipseg",
    load=_load,
    unload=_unload,
    is_loaded=_is_loaded,
    download_mb=600,
)
runtime = SatelliteRuntime(spec)

app = FastAPI(title="clipseg service")
app.include_router(runtime.router())


@app.on_event("startup")
async def on_startup():
    if PRELOAD:
        runtime.load_now()
    runtime.start_supervisor()


def _run_segment(image_bytes: bytes, prompt: str) -> bytes:
    # Loading on demand happens here, inside the to_thread worker below --
    # never on the event loop, same reason /segment itself uses to_thread.
    if not _is_loaded():
        _load(lambda phase, step, total: None)

    pil_image = Image.open(io.BytesIO(image_bytes)).convert("RGB")

    inputs = _processor(text=[prompt], images=[pil_image], return_tensors="pt").to(DEVICE)
    with torch.no_grad():
        logits = _model(**inputs).logits

    # CLIPSeg's raw logits are a similarity heatmap, not yet a 0..1 mask --
    # sigmoid turns them into one, matching cinemagraph.mask.load_mask()'s
    # white=match/black=no-match convention.
    probs = torch.sigmoid(logits).cpu().numpy()
    if probs.ndim == 3:
        probs = probs[0]

    mask_image = Image.fromarray((probs * 255).astype(np.uint8), mode="L")
    mask_image = mask_image.resize(pil_image.size, resample=Image.BILINEAR)

    buf = io.BytesIO()
    mask_image.save(buf, format="PNG")
    return buf.getvalue()


@app.post("/segment")
async def segment(image: UploadFile = File(...), prompt: str = Form(...)):
    """Inference is pushed off the event loop with asyncio.to_thread -- same
    reasoning as sdxl/app.py's /generate (docs/DESIGN.md sec 3.7): a
    synchronous torch call inside an async def blocks this whole process,
    including /health, for its full duration."""
    image_bytes = await image.read()
    async with runtime.tracked_call():
        png_bytes = await asyncio.to_thread(_run_segment, image_bytes, prompt)
    return Response(content=png_bytes, media_type="image/png")
