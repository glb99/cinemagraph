"""Generate a long dark-ambient track (drone + rain + hum + distant accent).

Asking a music model for an hour of drone doesn't work: takes are minutes
long, and ACE-Step puts a pulse, drums or a melody in nearly all of them
whatever the prompt says (1 usable take in 20 -- see
docs/experiments/2026-12-10-long-ambient-script.md). So this doesn't look for
clean takes; it dissolves the rhythm out of ordinary ones:

    slices of each take, stretched 4x with their phases scrambled, so hits
    smear into texture, then retuned to one shared root and crossfaded
    + a synthesised sub on that root      -- stretching leaves real bass shaky
    + two alternating rain takes, a hum   -- seamless beds
    + an occasional accent (a radar ping)

Everything generated lands in --work-dir and is reused on the next run, so an
interrupted hour-long job resumes, and a rerun with different levels only
remixes. Delete a file there to have it generated again; a changed prompt
does not invalidate files that already exist.

Containers: starts `core`, `stable-audio` and `acestep` as needed, one GPU
model at a time, and stops only the ones it started itself. The exception is
`stable-audio`, which is restarted if a generation fails (see
`restart_effects_service`).

Usage:
    uv run python scripts/long_ambient.py out.mp3 --minutes 60
    uv run python scripts/long_ambient.py out.mp3 --minutes 5 --rain-db -14
    uv run python scripts/long_ambient.py out.mp3 --mix-only     # no GPU, existing files
"""

import argparse
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np

from assembly.ffmpeg_runner import probe_duration, run_ffmpeg

ROOT = Path(__file__).resolve().parent.parent

MUSIC_PROMPT = (
    "dark ambient, deep evolving sub drone, slow analog synth pads, vast reverb, "
    "desolate abandoned radar station, post-apocalyptic, cinematic, sparse, minimal, "
    "beatless, instrumental"
)
RAIN_PROMPT = (
    "steady gentle rain on a metal roof, constant, field recording, high quality stereo"
)
HUM_PROMPT = (
    "low electrical hum and distant wind inside an abandoned bunker, "
    "constant drone, room tone, dark ambience"
)
ACCENT_PROMPT = (
    "single soft sonar ping with very long reverb tail in a huge empty hall, "
    "distant, dark, sparse"
)

TAKE_SECONDS = 220
EFFECT_SECONDS = 47  # Stable Audio Open's fixed window
BLOCK_CROSSFADE = 15.0
BED_CROSSFADE = 8.0
FADE_IN, FADE_OUT = 6.0, 12.0

SLICE_SECONDS = 48.0
TAKE_INTRO, TAKE_OUTRO = 5.0, 20.0  # skipped: takes fade in, and end early
STRETCH = 4.0
STRETCH_WINDOW = 4.0  # seconds; shorter leaves more flutter
SUB_CROSSOVER_HZ = 110

ANALYSIS_RATE = 16000
HOP_SECONDS = 0.5
MAX_HOLE_DB = 20.0  # a slice quieter than this, below its median, has a gap
MAX_ATTACK_DB = 6.0  # see attack_levels; the mix a listener liked measures 3-5

READY_TIMEOUT_SECONDS = 1800  # a first-ever start downloads ~11GB of weights
JOB_TIMEOUT_SECONDS = 1800
MAX_CONSECUTIVE_FAILURES = 3

PCM = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"


def log(message: str) -> None:
    # flush: stdout is block-buffered when redirected, and this runs for an hour.
    print(message, flush=True)


# ---- turning takes into drone ----


def read_audio(
    path: Path, tmp: Path, *, rate: int, channels: int, start=0.0, seconds=None
) -> np.ndarray:
    """Decoded float32 samples, shape (channels, n)."""
    decoded = tmp / "decoded.wav"
    span = ["-ss", str(start)] + (["-t", str(seconds)] if seconds else [])
    run_ffmpeg(
        ["-y", *span, "-i", str(path), "-ac", str(channels), "-ar", str(rate)]
        + ["-c:a", "pcm_s16le", str(decoded)]
    )
    with wave.open(str(decoded)) as wav:
        data = wav.readframes(wav.getnframes())
    samples = np.frombuffer(data, np.int16).astype(np.float32) / 32768
    return samples.reshape(-1, channels).T


def read_mono(path: Path, tmp: Path) -> np.ndarray:
    return read_audio(path, tmp, rate=ANALYSIS_RATE, channels=1)[0]


def write_audio(path: Path, samples: np.ndarray, rate: int) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(samples.shape[0])
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes((samples.T * 32767).astype("<i2").tobytes())


def stretch(samples: np.ndarray, rate: int, factor: float, seed: int) -> np.ndarray:
    """Paulstretch: overlapping windows laid out `factor` times further apart,
    each keeping its spectrum but with random phases. A drum hit is a moment
    when phases line up, so randomising them spreads it over the whole window.
    """
    rng = np.random.default_rng(seed)
    size = int(rate * STRETCH_WINDOW) // 2 * 2
    hop = size // 2
    # Applied on the way in and out; squared, it overlap-adds to exactly 1.
    window = np.sin(np.pi * (np.arange(size) + 0.5) / size).astype(np.float32)
    count = int((samples.shape[1] - size) / (hop / factor))
    if count < 1:
        raise ValueError("Audio is shorter than one stretch window.")
    out = np.zeros((samples.shape[0], hop * (count + 1)), np.float32)
    for i in range(count):
        start = int(i * hop / factor)
        magnitude = np.abs(np.fft.rfft(samples[:, start : start + size] * window))
        phase = np.exp(2j * np.pi * rng.random(magnitude.shape))
        out[:, i * hop : i * hop + size] += (
            np.fft.irfft(magnitude * phase, size) * window
        )
    peak = float(np.abs(out).max())
    # The first and last half-window have no neighbour to overlap with.
    return (out * (0.7 / peak) if peak else out)[:, hop:-hop]


def attack_levels(samples: np.ndarray, rate: int) -> np.ndarray:
    """How percussive 500-4000 Hz is: the dB gained within 100ms, near the
    worst moment of the 10s around each half second. A drone swells slowly;
    drums, pulses and electronic stutters jump (8-21 dB in the takes that
    were rejected by ear).
    """
    hop, size = rate // 50, rate // 10
    frames = np.lib.stride_tricks.sliding_window_view(samples, size)[::hop]
    freqs = np.fft.rfftfreq(size, 1 / rate)
    band = (freqs >= 500) & (freqs < 4000)
    window = np.hanning(size).astype(np.float32)
    energy = np.concatenate(
        [
            (np.abs(np.fft.rfft(frames[i : i + 2000] * window)) ** 2)[:, band].sum(1)
            for i in range(0, len(frames), 2000)
        ]
    )
    level = 10 * np.log10(energy + 1e-7)
    rise = level[5:] - level[:-5]
    # 98th percentile, not the maximum: one isolated tick in ten seconds is
    # texture, anything recurring is rhythm.
    return np.array(
        [
            np.percentile(rise[max(center - 250, 0) : center + 250], 98)
            for center in range(0, len(rise), int(50 * HOP_SECONDS))
        ]
    )


def usable_slices(samples: np.ndarray, rate: int) -> list[float]:
    """Start times of the SLICE_SECONDS slices without a silent gap, which
    stretching would turn into a hole four times as long."""
    starts = np.arange(
        TAKE_INTRO,
        len(samples) / rate - TAKE_OUTRO - SLICE_SECONDS + 1e-6,
        SLICE_SECONDS,
    )
    usable = []
    for start in starts:
        piece = samples[int(start * rate) : int((start + SLICE_SECONDS) * rate)]
        seconds = piece[: len(piece) // rate * rate].reshape(-1, rate)
        level = 10 * np.log10((seconds**2).mean(axis=1) + 1e-9)
        if level.min() > max(np.median(level) - MAX_HOLE_DB, -50):
            usable.append(float(start))
    return usable


NOTES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


@dataclass(frozen=True)
class Segment:
    path: Path  # already stretched
    label: str
    seconds: float
    root: float  # pitch class in semitones above C, fractional, 0 <= root < 12


def find_root(samples: np.ndarray, rate: int) -> float:
    """The drone's root: its strongest bass pitch class, refined to a fraction
    of a semitone. If a fifth happens to be stronger than the root this picks
    the fifth, which still ends up consonant with the other segments.
    """
    size = rate * 4
    window = np.hanning(size)
    power = np.mean(
        [
            np.abs(np.fft.rfft(samples[i : i + size] * window)) ** 2
            for i in range(0, len(samples) - size + 1, size // 2)
        ],
        axis=0,
    )
    freqs = np.fft.rfftfreq(size, 1 / rate)
    bins = np.flatnonzero((freqs >= 30) & (freqs < 130))
    pitch = 12 * np.log2(freqs[bins] / 440) + 69
    classes = np.round(pitch).astype(int) % 12
    winner = np.argmax(np.bincount(classes, weights=power[bins], minlength=12))
    peak = max(bins[classes == winner], key=lambda b: power[b])
    # Parabolic interpolation: bins are 0.25Hz apart, ~0.1 semitone down here.
    left, mid, right = np.log(power[peak - 1 : peak + 2] + 1e-20)
    curve = left - 2 * mid + right
    offset = 0.5 * (left - right) / curve if curve else 0.0
    frequency = (peak + offset) * rate / size
    return float((12 * np.log2(frequency / 440) + 69) % 12)


def plan_shifts(segments: list[Segment]) -> list[float]:
    """Semitones to move each segment so that all share one root, choosing the
    root that moves the material least.
    """

    def shifts(target: float) -> list[float]:
        return [(target - s.root + 6) % 12 - 6 for s in segments]

    return shifts(min(range(12), key=lambda t: sum(n**2 for n in shifts(t))))


def music_seconds(segments: list[Segment]) -> float:
    """Length once retuned (resampling makes a segment shorter when it goes
    up, longer when it goes down) and crossfaded."""
    if not segments:
        return 0.0
    shifts = plan_shifts(segments)
    lengths = [s.seconds / 2 ** (n / 12) for s, n in zip(segments, shifts, strict=True)]
    return joined_seconds(lengths, BLOCK_CROSSFADE)


def sub_frequency(root: float) -> float:
    """The root's octave between 45 and 90 Hz: felt, but not lost on speakers."""
    frequency = 440 * 2 ** ((root - 69) / 12)
    while frequency < 45:
        frequency *= 2
    return frequency


def joined_seconds(lengths: list[float], crossfade: float) -> float:
    return sum(lengths) - crossfade * max(len(lengths) - 1, 0)


# ---- mixing ----


def crossfade(paths: list[Path], output: Path, seconds: float) -> None:
    if len(paths) == 1:
        run_ffmpeg(["-y", "-i", str(paths[0]), "-c", "copy", str(output)])
        return
    inputs = [arg for path in paths for arg in ("-i", str(path))]
    stages, previous = [], "0:a"
    for i in range(1, len(paths)):
        stages.append(
            f"[{previous}][{i}:a]acrossfade=d={seconds}:c1=qsin:c2=qsin[x{i}]"
        )
        previous = f"x{i}"
    run_ffmpeg(
        ["-y", *inputs, "-filter_complex", ";".join(stages)]
        + ["-map", f"[{previous}]", str(output)]
    )
    # Not paranoia: feeding acrossfade two `asplit` branches of one file made
    # ffmpeg drop half the result and still exit 0. Hence separate file inputs
    # everywhere here, and this check.
    expected = joined_seconds([probe_duration(str(p)) for p in paths], seconds)
    actual = probe_duration(str(output))
    if abs(actual - expected) > 1:
        raise RuntimeError(
            f"Crossfade came out {actual:.1f}s long, expected {expected:.1f}s."
        )


def build_block(segment: Segment, shift: float, output: Path) -> None:
    # Retuned like tape, by playing faster or slower, rather than with a
    # pitch-shifter: a drone has no tempo to protect, and this adds no artifacts.
    varispeed = f"asetrate={round(48000 * 2 ** (shift / 12))},aresample=48000"
    crossover = f"highpass=f={SUB_CROSSOVER_HZ},highpass=f={SUB_CROSSOVER_HZ}"
    run_ffmpeg(
        ["-y", "-i", str(segment.path), "-af"]
        + [
            f"{PCM},{varispeed},{crossover},lowpass=f=3000,"
            "loudnorm=I=-21:TP=-3,aresample=48000"
        ]
        + [str(output)]
    )


def add_sub(music: Path, root: float, output: Path) -> None:
    """A sine and its octave on the root, swelling at two unrelated slow rates
    so the pattern doesn't audibly repeat."""
    f = sub_frequency(root)
    expression = (
        f"0.16*(0.75+0.25*sin(2*PI*t/37))*(sin(2*PI*{f:.4f}*t)"
        f"+0.25*(0.5+0.5*sin(2*PI*t/23))*sin(4*PI*{f:.4f}*t+1))"
    )
    run_ffmpeg(
        ["-y", "-i", str(music), "-f", "lavfi", "-i"]
        + [
            f"aevalsrc='{expression}|{expression}':s=48000:d={probe_duration(str(music))}"
        ]
        + ["-filter_complex"]
        + [
            "amix=inputs=2:duration=first:normalize=0,"
            "loudnorm=I=-21:TP=-3,aresample=48000"
        ]
        + [str(output)]
    )


def build_bed(clips: list[Path], output: Path, tmp: Path) -> None:
    """One seamlessly loopable bed: level-match, join, fold the tail into the head."""
    levelled = []
    for i, clip in enumerate(clips):
        path = tmp / f"level_{i}.wav"
        # Stable Audio normalises to peak, so one stray click leaves the rest of
        # the clip nearly inaudible (seen: mean -35.7 dB, peak 0). Limit to just
        # above the level the clip actually lives at before matching loudness.
        typical = float(np.percentile(np.abs(read_mono(clip, tmp)), 99.5))
        limit = min(max(typical * 1.5, 0.0625), 1.0)
        run_ffmpeg(
            ["-y", "-i", str(clip), "-af"]
            + [
                f"{PCM},alimiter=limit={limit:.4f}:level=false,"
                "loudnorm=I=-26:TP=-3,aresample=48000"
            ]
            + [str(path)]
        )
        levelled.append(path)
    joined, head, tail = tmp / "joined.wav", tmp / "head.wav", tmp / "tail.wav"
    crossfade(levelled, joined, BED_CROSSFADE)
    run_ffmpeg(["-y", "-i", str(joined), "-t", str(BED_CROSSFADE), str(head)])
    run_ffmpeg(["-y", "-ss", str(BED_CROSSFADE), "-i", str(joined), str(tail)])
    crossfade([tail, head], output, BED_CROSSFADE)


def final_mix(
    music: Path, rain: Path, hum: Path, accent: Path, output: Path, args
) -> None:
    seconds = args.minutes * 60
    graph = (
        f"[1]volume={args.rain_db}dB,lowpass=f=7000[rain];"
        f"[2]volume={args.hum_db}dB[hum];"
        f"[3]volume={args.accent_db}dB,lowpass=f=3500,adelay=20000:all=1,"
        "aecho=0.8:0.6:700|1300:0.35|0.2[accent];"
        "[0][rain][hum][accent]amix=inputs=4:duration=first:normalize=0,"
        f"atrim=0:{seconds},afade=t=in:d={FADE_IN},"
        f"afade=t=out:st={seconds - FADE_OUT}:d={FADE_OUT},"
        "loudnorm=I=-20:TP=-2,aresample=48000[out]"
    )
    loops = [
        arg for bed in (rain, hum, accent) for arg in ("-stream_loop", "-1", "-i", bed)
    ]
    bitrate = ["-b:a", "320k"] if output.suffix.lower() in (".mp3", ".m4a") else []
    run_ffmpeg(
        ["-y", "-i", str(music), *map(str, loops), "-filter_complex", graph]
        + ["-map", "[out]", *bitrate, str(output)]
    )


def mix(segments: list[Segment], work: Path, tmp: Path, args) -> None:
    args.output.parent.mkdir(parents=True, exist_ok=True)
    shifts = plan_shifts(segments)
    root = (segments[0].root + shifts[0]) % 12
    blocks = []
    for i, (segment, shift) in enumerate(zip(segments, shifts, strict=True)):
        note = NOTES[round(segment.root) % 12]
        log(
            f"  block {i + 1}/{len(segments)} from {segment.label} "
            f"({note}, {shift:+.1f} semitones)"
        )
        blocks.append(tmp / f"block_{i}.wav")
        build_block(segment, shift, blocks[-1])
    joined, music = tmp / "blocks.wav", tmp / "music.wav"
    crossfade(blocks, joined, BLOCK_CROSSFADE)
    add_sub(joined, root, music)

    rain, hum, accent = tmp / "rain.wav", tmp / "hum.wav", tmp / "accent.wav"
    build_bed([work / "rain_1.wav", work / "rain_2.wav"], rain, tmp)
    build_bed([work / "hum.wav"], hum, tmp)
    every = args.accent_every
    tail = min(EFFECT_SECONDS, every)
    run_ffmpeg(
        ["-y", "-i", str(work / "accent.wav"), "-af"]
        + [f"{PCM},atrim=0:{tail},afade=t=out:st={tail - 1}:d=1,apad=whole_dur={every}"]
        + [str(accent)]
    )
    log("  final mix")
    final_mix(music, rain, hum, accent, args.output, args)

    actual = probe_duration(str(args.output))
    if abs(actual - args.minutes * 60) > 1:
        raise RuntimeError(
            f"Output is {actual:.1f}s, expected {args.minutes * 60:.1f}s."
        )


# ---- generating, through the API ----


class Stack:
    """The API plus whichever containers had to be started for it."""

    def __init__(self, api: str):
        self.api = api
        self.client = httpx.Client(base_url=api, timeout=30)
        self.started: list[str] = []

    def _get(self, path: str) -> dict | None:
        try:
            resp = self.client.get(path)
            return resp.json() if resp.status_code == 200 else None
        except httpx.TransportError:
            return None

    def _start(self, service: str, ready) -> None:
        if ready():
            return
        log(f"starting {service}...")
        command = ["docker", "compose"]
        if service != "core":
            command += ["--profile", service]
        subprocess.run(
            [*command, "up", "-d", "--no-deps", service], cwd=ROOT, check=True
        )
        self.started.append(service)
        self._wait(service, ready)

    def _reachable(self, env_var: str):
        # The per-service entry, not the `music_generation` bool next to it:
        # that one is also true when only the hosted Lyria 3 is configured.
        def ready() -> bool:
            services = (self._get("/capabilities") or {}).get("services", [])
            return any(s["env_var"] == env_var and s["reachable"] for s in services)

        return ready

    def _wait(self, service: str, ready) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while not ready():
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"{service} never became ready at {self.api}. If the API is "
                    "running outside Docker, check its ACESTEP_URL/STABLE_AUDIO_URL."
                )
            time.sleep(5)

    def require(self, service: str, env_var: str) -> None:
        self._start("core", lambda: self._get("/health") is not None)
        self._start(service, self._reachable(env_var))

    def generate(self, path: str, form: dict, output: Path) -> None:
        resp = self.client.post(path, data=form)
        resp.raise_for_status()
        job_id = resp.json()["job_id"]
        deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
        while True:
            job = self._get(f"/jobs/{job_id}") or {}
            if job.get("status") == "done":
                break
            if job.get("status") == "error":
                raise RuntimeError(job.get("error") or "generation failed")
            if time.monotonic() > deadline:
                raise RuntimeError("generation timed out")
            time.sleep(3)
        resp = self.client.get(f"/jobs/{job_id}/file")
        resp.raise_for_status()
        # Renamed into place so an interrupted download is never mistaken for a
        # finished file on the next run.
        partial = output.with_suffix(".part")
        partial.write_bytes(resp.content)
        partial.replace(output)

    def release_effects_model(self) -> None:
        """ACE-Step and Stable Audio don't fit on one 8GB card together."""
        try:
            self.client.post("/satellites/stable-audio/cleanup").raise_for_status()
        except httpx.HTTPError as e:
            log(f"warning: couldn't unload stable-audio ({e}); VRAM may be tight")

    def restart_effects_service(self) -> None:
        """Stable Audio peaks right at an 8GB card's limit, and a CUDA
        out-of-memory error is sticky: the process keeps holding the VRAM and
        every later CUDA call fails, /cleanup included (seen: a 500 from
        empty_cache itself). Only a new process recovers.
        """
        log("restarting stable-audio...")
        subprocess.run(
            ["docker", "compose", "restart", "stable-audio"], cwd=ROOT, check=True
        )
        self._wait("stable-audio", self._reachable("STABLE_AUDIO_URL"))

    def close(self) -> None:
        self.client.close()
        for service in reversed(self.started):
            log(f"stopping {service}")
            subprocess.run(["docker", "compose", "stop", service], cwd=ROOT)


def generate_effects(stack: Stack | None, work: Path, args) -> None:
    wanted = {
        "rain_1.wav": args.rain_prompt,
        "rain_2.wav": args.rain_prompt,
        "hum.wav": args.hum_prompt,
        "accent.wav": args.accent_prompt,
    }
    missing = {n: p for n, p in wanted.items() if not (work / n).exists()}
    if not missing:
        return
    if stack is None:
        raise RuntimeError(f"--mix-only, but {', '.join(missing)} missing in {work}")
    stack.require("stable-audio", "STABLE_AUDIO_URL")
    for name, prompt in missing.items():
        form = {"prompt": prompt, "duration": EFFECT_SECONDS}
        for attempt in range(1, MAX_CONSECUTIVE_FAILURES + 1):
            log(f"generating {name}...")
            try:
                stack.generate("/generate/sound-effect", form, work / name)
                break
            except (RuntimeError, httpx.HTTPError) as e:
                log(f"  failed: {e}")
                if attempt == MAX_CONSECUTIVE_FAILURES:
                    raise
                stack.restart_effects_service()
    stack.release_effects_model()


def stretch_take(take: Path, tmp: Path) -> list[Segment]:
    segments = []
    for start in usable_slices(read_mono(take, tmp), ANALYSIS_RATE):
        source = read_audio(
            take, tmp, rate=48000, channels=2, start=start, seconds=SLICE_SECONDS
        )
        path = tmp / f"{take.stem}_{start:.0f}.wav"
        # Seeded by position, so a --mix-only rerun gives the same audio.
        write_audio(path, stretch(source, 48000, STRETCH, seed=int(start)), 48000)
        mono = read_mono(path, tmp)
        if np.median(attack_levels(mono, ANALYSIS_RATE)) < MAX_ATTACK_DB:
            label = f"{take.name} {start:.0f}-{start + SLICE_SECONDS:.0f}s"
            root = find_root(mono, ANALYSIS_RATE)
            segments.append(Segment(path, label, probe_duration(str(path)), root))
    return segments


def arrange(per_take: list[list[Segment]], needed: float) -> list[Segment]:
    """Alternates between takes, so neighbouring blocks differ, and stops as
    soon as there's enough. Returns everything if there isn't."""
    ordered = [
        take[i]
        for i in range(max(map(len, per_take), default=0))
        for take in per_take
        if i < len(take)
    ]
    for count in range(1, len(ordered) + 1):
        if music_seconds(ordered[:count]) >= needed:
            return ordered[:count]
    return ordered


def collect_segments(stack: Stack | None, work: Path, tmp: Path, args) -> list[Segment]:
    """Every existing take first, then new ones until there's enough."""
    needed = args.minutes * 60
    per_take: list[list[Segment]] = []

    def enough() -> bool:
        return music_seconds(arrange(per_take, needed)) >= needed

    def add(take: Path) -> None:
        per_take.append(stretch_take(take, tmp))
        total = music_seconds([s for found in per_take for s in found]) / 60
        log(
            f"  {take.name}: {len(per_take[-1])} slices "
            f"({total:.1f} of {args.minutes:g} min)"
        )

    takes = sorted(work.glob("take_*.mp3"))
    for take in takes:
        add(take)

    number = max((int(t.stem.split("_")[1]) for t in takes), default=0)
    made = failures = 0
    while not enough():
        if stack is None or made >= args.max_takes:
            raise RuntimeError(
                f"Not enough material for {args.minutes:g} min after "
                f"{len(takes) + made} takes (all kept in {work}). "
                + (
                    "Run again without --mix-only to generate more."
                    if stack is None
                    else "Run again to keep going."
                )
            )
        if made == 0 and failures == 0:
            stack.require("acestep", "ACESTEP_URL")
        take = work / f"take_{number + 1:03d}.mp3"
        log(f"generating {take.name}...")
        form = {
            "prompt": args.prompt,
            "duration": TAKE_SECONDS,
            "thinking": "true",
            "instrumental": "true",
            "model": "acestep",  # local; never the paid hosted backend
        }
        try:
            stack.generate("/generate/music", form, take)
        except (RuntimeError, httpx.HTTPError) as e:
            failures += 1
            log(f"  failed: {e}")
            if failures >= MAX_CONSECUTIVE_FAILURES:
                raise
            continue
        failures = 0
        number += 1
        made += 1
        add(take)
    return arrange(per_take, needed)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a long dark-ambient track.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("output", type=Path, help=".mp3, .wav or .flac")
    parser.add_argument("--minutes", type=float, default=5.0)
    parser.add_argument(
        "--work-dir",
        type=Path,
        help="generated files, reused across runs (default: data/ambient/<output name>)",
    )
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument(
        "--mix-only", action="store_true", help="only use files already in --work-dir"
    )
    parser.add_argument(
        "--max-takes", type=int, default=20, help="new music takes per run, at most"
    )
    parser.add_argument("--prompt", default=MUSIC_PROMPT, help="music prompt")
    parser.add_argument("--rain-prompt", default=RAIN_PROMPT)
    parser.add_argument("--hum-prompt", default=HUM_PROMPT)
    parser.add_argument("--accent-prompt", default=ACCENT_PROMPT)
    parser.add_argument("--rain-db", type=float, default=-9.0)
    parser.add_argument("--hum-db", type=float, default=-9.0)
    parser.add_argument("--accent-db", type=float, default=-16.0)
    parser.add_argument(
        "--accent-every", type=float, default=47.0, help="seconds between accents"
    )
    args = parser.parse_args(argv)
    if args.minutes * 60 < 60:
        parser.error("--minutes must be at least 1")
    if args.accent_every < 5:
        parser.error("--accent-every must be at least 5")
    if args.work_dir is None:
        args.work_dir = ROOT / "data" / "ambient" / args.output.stem
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    stack = None if args.mix_only else Stack(args.api)
    # Beside the takes, not in the system temp dir: an hour of PCM is ~700MB,
    # several times over.
    with tempfile.TemporaryDirectory(dir=work) as tmp_name:
        tmp = Path(tmp_name)
        try:
            try:
                generate_effects(stack, work, args)
                log("stretching takes:")
                segments = collect_segments(stack, work, tmp, args)
            finally:
                if stack is not None:
                    stack.close()
            log("mixing:")
            mix(segments, work, tmp, args)
        except (RuntimeError, httpx.HTTPError, subprocess.CalledProcessError) as e:
            log(f"error: {e}")
            return 1
    log(f"done: {args.output} ({args.minutes:g} min)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
