"""FastAPI wrapper around Stable Diffusion XL for text-to-image generation.

This service exists as a wrapper rather than cinemagraph shelling out
to a script per call so that the model stays resident *between* requests
instead of paying the multi-second checkpoint-load / GPU-init cost on every
one.

Lifecycle (idle-TTL unload, busy watchdog, /health, /diagnose, /initialize,
/status, /cleanup) is `satellite_runtime`'s job now, not this file's -- see
that package's own docstring for why sharing it is a deliberate, scoped
exception to docs/DESIGN.md's decision log (§7) "isolated services never share code
with each other" rule. This file only supplies what's SDXL-specific: how to
load/unload the pipeline (including the lazy img2img sub-pipe), the actual
/generate inference, and the measured VRAM/download footprint numbers
/diagnose checks against.

Residency is bounded by an idle TTL rather than lasting forever. Measured
on this project's actual hardware: SDXL alone sits at ~7.1GB of an 8.19GB
card, so while this service holds its model *nothing else can load* --
stable-audio (Stable Audio Open) and ACE-Step each need several GB of
their own, and the host's Docker VM has only ~10GB of RAM for all of them
put together. Holding weights forever therefore didn't just waste memory,
it made the satellites mutually exclusive: starting a second one
OOM-killed something (a real, repeated `Exited (137)`, not a hypothetical).
So the model now loads on the first request that needs it and unloads
after MODEL_TTL idle seconds, freeing the GPU for whichever service is
asked for next. This is the pattern Immich uses for its own ML service
(MACHINE_LEARNING_MODEL_TTL, default 300s, 0 = never unload) and Ollama
for model residency (OLLAMA_KEEP_ALIVE) -- the env var's semantics here
follow Immich's, matching the convention this project already borrows from
them elsewhere (see clipseg/'s and server/'s own naming).

The tradeoff is real, and on this deployment it is much larger than it
looks -- measured, not estimated: a cold load here takes **~6 minutes**
(`Loading pipeline components...: 7/7 [06:08, 52.64s/it]`), against ~30s
for the generation itself. That is not SDXL being slow; it is this
service's Hugging Face cache being a *bind mount*
(./data/sdxl-cache) read through Docker Desktop's WSL2
cross-OS file-sharing layer -- the identical `p9_client_rpc` pathology
already diagnosed for ACE-Step and documented in docker-compose.yml, where
it was fixed by switching that service to **named volumes**. The same fix
has never been applied here or to stable-audio/, which is why the reload
cost is what it is. Until it is, keep MODEL_TTL generous (see compose):
unloading a model that takes 6 minutes to get back is worse than holding
it, unless another service genuinely needs the card.

MODEL_TTL=0 opts back into the old always-resident behaviour when this
service is the only GPU tenant; PRELOAD=1 loads at startup rather than on
first use (paying that 6 minutes once, up front, as this service did
unconditionally before).

Supports an optional reference image (img2img) alongside plain
text-to-image: `StableDiffusionXLImg2ImgPipeline.from_pipe(pipe)` wraps the
*same already-loaded* UNet/VAE/text-encoders in a different pipeline class
with different __call__ semantics (image=, strength= instead of width=/
height=) -- confirmed directly against the installed diffusers==0.39.0
(`from_pipe` exists, `__call__` accepts `image`/`strength`), not assumed.
`/generate` therefore switched from a JSON body to multipart/form-data -- a
request can now carry an optional uploaded image file, which JSON can't
represent cleanly.

The img2img wrapper is built *lazily*, on the first actual img2img request,
not eagerly at startup alongside the txt2img pipe -- found via a real CUDA
OOM, not assumed safe from "shares the same weights" alone: eager-loading
both at once left this GPU sitting at ~7.9/8.19GB *at rest*, before a single
request came in, which was enough to OOM even a plain text-to-image
request's own activation memory during the UNet's attention forward pass
(not the VAE decode step this file's other OOM note is about -- a different
failure point). `from_pipe()` does share the big weight tensors, but
apparently not for free on a card this tight -- something about holding two
distinct pipeline objects costs real, measurable VRAM here. Building it
lazily keeps the common txt2img path exactly as it always was; only an
actual img2img request pays that cost, whenever it first happens.

SDXL, not a hosted API: a hosted option (Gemini's native image models) was
tried first and reverted -- new Google AI Studio accounts require a
non-refundable minimum prepay to use it at all, found only by actually
trying to generate an image. SDXL runs natively on an 8GB GPU (confirmed:
~7GB used, no quantization needed) at the cost of a real quality gap
against frontier hosted models -- an accepted tradeoff given the billing
friction. See docs/experiments/ for the full account of both attempts.

The VAE is swapped for madebyollin/sdxl-vae-fp16-fix rather than using
SDXL's own bundled VAE: found via a real OOM crash -- the diffusion loop
itself completed fine (30/30 steps), but decoding the final latents into
pixels failed with CUDA out of memory. Root cause: SDXL's own VAE is
NaN-unstable in fp16, so diffusers silently upcasts it to float32 to
compensate (visible in this exact deployment's own logs as an
`upcast_vae`/AutoencoderKL warning) -- doubling the VAE's memory footprint
at exactly the moment it's decoding a full 1024x1024 image, on top of
whatever the UNet+text encoders already used. The fp16-fix VAE is a
precision-corrected checkpoint that's numerically stable in fp16, so it
never needs that upcast at all. `enable_vae_slicing()` is kept on top as a
second, independent safety margin (decodes one image at a time from the
batch rather than all at once -- a no-op for this service's batch size of
1, but free and correct to leave on in case that ever changes).
"""
import asyncio
import io
import os

import torch
from diffusers import (
    AutoencoderKL,
    StableDiffusionXLImg2ImgPipeline,
    StableDiffusionXLPipeline,
)
from fastapi import FastAPI, File, Form, UploadFile
from PIL import Image
from satellite_runtime import ModelSpec, SatelliteRuntime
from starlette.responses import Response

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
MODEL_ID = "stabilityai/stable-diffusion-xl-base-1.0"
VAE_ID = "madebyollin/sdxl-vae-fp16-fix"

PRELOAD = os.environ.get("PRELOAD", "").lower() in ("1", "true", "yes")
# See this module's own docstring for the measured VRAM/RAM numbers behind
# this default.
CPU_OFFLOAD = os.environ.get("CPU_OFFLOAD", "1").lower() in ("1", "true", "yes")

_pipe = None
_img2img_pipe = None


def _load(on_step) -> None:
    global _pipe
    on_step("load", 0, 1)
    dtype = torch.float16 if DEVICE == "cuda" else torch.float32
    print(f"Loading {MODEL_ID} on {DEVICE} ...")
    vae = AutoencoderKL.from_pretrained(VAE_ID, torch_dtype=dtype)
    _pipe = StableDiffusionXLPipeline.from_pretrained(
        MODEL_ID,
        vae=vae,
        torch_dtype=dtype,
        use_safetensors=True,
    )
    if DEVICE == "cuda" and CPU_OFFLOAD:
        # Not .to("cuda") -- enable_model_cpu_offload() installs accelerate
        # hooks that own device placement from here on, and moving the
        # pipeline to the GPU first defeats it entirely (the weights would
        # already be resident, which is the thing being avoided). diffusers
        # warns about exactly this combination.
        _pipe.enable_model_cpu_offload()
    else:
        _pipe = _pipe.to(DEVICE)
    _pipe.enable_vae_slicing()
    # Added alongside the img2img feature: found via a real OOM inside the
    # UNet's own cross-attention forward pass (not the VAE) once img2img was
    # in the mix -- this GPU has only ~1GB of headroom above the shared
    # pipeline's own baseline, and img2img's extra work (VAE *encoding* the
    # reference image, something txt2img never does) ate into it. Attention
    # slicing computes cross-attention in chunks instead of all at once --
    # lower peak memory, some speed cost -- and, like VAE slicing above, the
    # flag lives on the shared UNet module itself, so it applies to the
    # img2img pipe automatically too once from_pipe() wraps the same
    # components.
    _pipe.enable_attention_slicing()
    print("Model loaded.")
    on_step("load", 1, 1)


def _get_img2img_pipe():
    # from_pipe() wraps the *same* already-loaded UNet/VAE/text-encoders in a
    # different pipeline class -- no second copy of the model in VRAM, just a
    # different __call__ contract (image=/strength= instead of width=/height=).
    global _img2img_pipe
    if _img2img_pipe is None:
        _img2img_pipe = StableDiffusionXLImg2ImgPipeline.from_pipe(_pipe)
    return _img2img_pipe


def _unload() -> None:
    """Drops the pipelines. Both globals have to go: _img2img_pipe holds
    references to the very same UNet/VAE/text-encoder modules _pipe does
    (that's the whole point of from_pipe()), so clearing only _pipe would
    free nothing at all whenever an img2img request had ever been served.
    """
    global _pipe, _img2img_pipe
    _pipe = None
    _img2img_pipe = None


def _is_loaded() -> bool:
    return _pipe is not None


spec = ModelSpec(
    name="sdxl",
    load=_load,
    unload=_unload,
    is_loaded=_is_loaded,
    vram_mb=147 if CPU_OFFLOAD else 7147,
    download_mb=14000,
)
runtime = SatelliteRuntime(spec)

app = FastAPI(title="sdxl service")
app.include_router(runtime.router())


@app.on_event("startup")
async def on_startup():
    if PRELOAD:
        # The img2img wrapper deliberately is NOT built here too -- see this
        # module's own docstring for the real OOM that caused this.
        runtime.load_now()
    runtime.start_supervisor()


def _run_txt2img(prompt, negative_prompt, steps, guidance_scale, width, height, generator):
    if not _is_loaded():
        _load(lambda phase, step, total: None)
    return _pipe(
        prompt=prompt,
        negative_prompt=negative_prompt or None,
        num_inference_steps=steps,
        guidance_scale=guidance_scale,
        width=width,
        height=height,
        generator=generator,
    ).images[0]


def _run_img2img(prompt, negative_prompt, image, strength, steps, guidance_scale, generator):
    if not _is_loaded():
        _load(lambda phase, step, total: None)
    return _get_img2img_pipe()(
        prompt=prompt,
        negative_prompt=negative_prompt or None,
        image=image,
        strength=strength,
        num_inference_steps=steps,
        guidance_scale=guidance_scale,
        generator=generator,
    ).images[0]


@app.post("/generate")
async def generate(
    prompt: str = Form(...),
    negative_prompt: str = Form(""),
    steps: int = Form(30),
    guidance_scale: float = Form(7.5),
    width: int = Form(1024),
    height: int = Form(1024),
    seed: int = Form(-1),  # -1 = random
    image: UploadFile | None = File(None),
    strength: float = Form(0.6),  # img2img only: 0=stay close to reference, 1=ignore it
):
    """Found via a real bug, not assumed correct: this used to call the SDXL
    pipeline directly, synchronously, inside this async def -- a purely
    CPU/GPU-bound call with no await, blocking this entire process's event
    loop for the whole duration of a generation (seconds to tens of seconds).
    asyncio.to_thread offloads the actual pipeline call to a worker thread,
    freeing this process's event loop to keep answering /health (and any
    other request) while generation runs. runtime.tracked_call() still
    serializes the *actual* GPU work -- to_thread alone would let concurrent
    requests launch truly parallel threads both hitting this GPU's already
    tight VRAM budget at once, which is strictly worse than one at a time.
    """
    generator = torch.Generator(device=DEVICE).manual_seed(seed) if seed != -1 else None

    async with runtime.tracked_call():
        if image is not None:
            # img2img: output dimensions follow the reference image, not
            # width/height (which don't apply to this pipeline -- the
            # diffusion process starts from a noised version of the
            # reference instead of pure noise).
            reference = Image.open(io.BytesIO(await image.read())).convert("RGB")
            result = await asyncio.to_thread(
                _run_img2img, prompt, negative_prompt, reference, strength,
                steps, guidance_scale, generator,
            )
        else:
            result = await asyncio.to_thread(
                _run_txt2img, prompt, negative_prompt, steps, guidance_scale,
                width, height, generator,
            )

        if DEVICE == "cuda":
            # Found necessary via a real OOM: a second img2img call failed
            # even though the first one succeeded, on a GPU this tight --
            # PyTorch's CUDA caching allocator holds freed-but-not-released
            # memory between calls, and can fragment enough after a
            # shape/pipeline switch (first txt2img, then a differently-shaped
            # img2img call) that a later allocation fails even with "enough"
            # total free memory reported. Emptying the cache after every
            # request keeps that from compounding across calls -- a small,
            # fixed cost every time, not a proportional one to the problem it
            # prevents. Kept inside tracked_call()'s lock: releasing it
            # before this runs would let the next request's own generation
            # start allocating while this cache-clear is still in flight.
            torch.cuda.empty_cache()

    buf = io.BytesIO()
    result.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png")
