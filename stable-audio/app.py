"""FastAPI wrapper around Stability AI's Stable Audio Open model.

This service exists as a wrapper rather than cinemagraph shelling out
to a script per call so the model stays resident *between* requests instead
of paying the multi-second checkpoint-load / GPU-init cost on every one.
The actual generation logic is copied verbatim from the proven-working
experiment at audio-effect-generation/generate_rain_stableaudio.py (see
that project's RESEARCH.md for why a serving layer wasn't worth it there,
as a standalone script -- it is here, since this service has a real caller
now: cinemagraph's own server/app.py POST /generate/sound-effect).

Lifecycle (idle-TTL unload, busy watchdog, /health, /diagnose, /initialize,
/status, /cleanup) is `satellite_runtime`'s job now, not this file's -- see
that package's own docstring for why sharing it is a deliberate, scoped
exception to docs/DESIGN.md's decision log (§7) "isolated services never share code
with each other" rule. This file only supplies what's Stable-Audio-specific:
how to load/unload the model, the HF_TOKEN preflight check (this repo is
gated), and the actual /generate inference.
"""
import asyncio
import io
import os
import random
import wave

import numpy as np
import torch
from einops import rearrange
from fastapi import FastAPI
from pydantic import BaseModel
from satellite_runtime import CheckResult, ModelSpec, SatelliteRuntime
from stable_audio_tools import get_pretrained_model
from stable_audio_tools.inference.generation import generate_diffusion_cond
from starlette.responses import Response

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
PRELOAD = os.environ.get("PRELOAD", "").lower() in ("1", "true", "yes")

_model = None
_model_config = None


def _load(on_step) -> None:
    global _model, _model_config
    on_step("load", 0, 1)
    print(f"Loading stabilityai/stable-audio-open-1.0 on {DEVICE} ...")
    model, model_config = get_pretrained_model("stabilityai/stable-audio-open-1.0")
    _model = model.to(DEVICE)
    _model_config = model_config
    print("Model loaded.")
    on_step("load", 1, 1)


def _unload() -> None:
    global _model, _model_config
    _model = None
    _model_config = None


def _is_loaded() -> bool:
    return _model is not None


def _check_hf_token() -> CheckResult:
    # stabilityai/stable-audio-open-1.0 is a gated repo -- a missing token
    # fails the download with a 401 that's easy to mistake for a network
    # problem. Surfaced here so the UI's diagnosis panel catches it before
    # a multi-minute download attempt, not after.
    return CheckResult(
        "hf_token",
        bool(os.environ.get("HF_TOKEN")),
        "HF_TOKEN not set -- required, this model's HF repo is gated",
    )


spec = ModelSpec(
    name="stable-audio",
    load=_load,
    unload=_unload,
    is_loaded=_is_loaded,
    vram_mb=int(os.environ.get("STABLE_AUDIO_VRAM_MB", "5000")),
    download_mb=5400,
    extra_checks=(_check_hf_token,),
)
runtime = SatelliteRuntime(spec)

app = FastAPI(title="stable-audio service")
app.include_router(runtime.router())


@app.on_event("startup")
async def on_startup():
    if PRELOAD:
        runtime.load_now()
    runtime.start_supervisor()


class GenerateRequest(BaseModel):
    prompt: str
    duration: float = 10.0  # seconds, max ~47s (the model's fixed latent window)
    steps: int = 100
    cfg_scale: float = 7.0
    seed: int = -1  # -1 = random


def _run_generate(req: "GenerateRequest") -> bytes:
    # Loading on demand happens here, inside the to_thread worker below --
    # never on the event loop, same reason /generate itself uses to_thread.
    if not _is_loaded():
        _load(lambda phase, step, total: None)

    sample_rate = _model_config["sample_rate"]
    sample_size = _model_config["sample_size"]

    conditioning = [{
        "prompt": req.prompt,
        "seconds_start": 0,
        "seconds_total": req.duration,
    }]
    seed = req.seed if req.seed != -1 else random.randint(0, 2**32 - 2)

    output = generate_diffusion_cond(
        _model,
        steps=req.steps,
        cfg_scale=req.cfg_scale,
        conditioning=conditioning,
        sample_size=sample_size,
        sample_rate=sample_rate,
        seed=seed,
        device=DEVICE,
    )

    output = rearrange(output, "b d n -> d (b n)")
    output = output.to(torch.float32).div(torch.max(torch.abs(output))).clamp(-1, 1).cpu()

    # generate_diffusion_cond always fills the model's full fixed-size latent
    # window (~47.6s) regardless of the requested duration, so trim the tail.
    num_samples = int(req.duration * sample_rate)
    output = output[:, :num_samples]

    # Written directly via the stdlib `wave` module rather than
    # torchaudio.save: recent torchaudio releases delegate WAV encoding to
    # an optional `torchcodec` backend, which itself needs real system-level
    # FFmpeg shared libraries this image doesn't have -- found via a real
    # request against a real GPU, not from reading changelogs. WAV is a
    # simple enough format not to need a library for it at all.
    pcm = (output.numpy() * 32767.0).astype(np.int16)  # (channels, samples)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(pcm.shape[0])
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.T.tobytes())  # interleave channels for multi-channel output
    return buf.getvalue()


@app.post("/generate")
async def generate(req: GenerateRequest):
    """The generation itself is pushed off the event loop with
    asyncio.to_thread. It used to run synchronously inside this async def --
    the same event-loop-blocking bug already found and fixed in
    sdxl/app.py and documented in docs/DESIGN.md sec 3.7, which
    made /health unanswerable for the whole duration of a generation and so
    made core's /capabilities intermittently report this service as down.
    """
    async with runtime.tracked_call():
        wav_bytes = await asyncio.to_thread(_run_generate, req)
        if DEVICE == "cuda":
            # Mirrors sdxl's own post-request cache clear: this GPU is tight
            # enough that the caching allocator's freed-but-held blocks
            # fragment across calls.
            torch.cuda.empty_cache()
    return Response(content=wav_bytes, media_type="audio/wav")
