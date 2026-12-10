# Long dark-ambient tracks from short takes

**Date:** 2026-12-10
**Question:** can ACE-Step + Stable Audio produce a long, steady dark-ambient piece, without
someone picking the good parts by hand?

## What was tried

One layered mix by hand first (ffmpeg, spectrograms to choose material), then
`scripts/long_ambient.py` to automate it. Two 220s ACE-Step takes of the same "no melody, no drums"
prompt were used to calibrate the selection:

| | mid band minus bass | bass holes |
|---|---|---|
| take B, 0-112s (steady drone) | about -20 to -28 dB | none |
| take B, after 117s (melody entered) | about -6 to -12 dB | one, at the transition |
| take A (rejected whole) | about -1 to -15 dB | many, 20-30 dB deep |

## Result

A -14 dB threshold on a 10s median, plus a 12 dB bass-drop rule, reproduces the hand selection
(3-113s of take B, nothing from take A). A 60-minute mix (19 blocks, copies of one take) renders in
about 4 minutes at the right length and -20 LUFS.

An 8-minute track was then generated from nothing through the API (in two runs: effects, then music
after the fix below). Six takes gave four usable stretches; three takes were rejected whole. That is
roughly 1.4 finished minutes per take at ~80s each, so an hour needs about 45 takes.

**Takes don't share a key.** Tonal centres of the four blocks, in order: C, C, G#, A.
The 15s crossfade from G# to A overlaps two drones a semitone apart.
Fixed by detecting each stretch's root and resampling it to the shared root that needs the least
shifting (here A#: -2, -2, +2, +1 semitones). Measured every 30s on the finished track, the root is
A# throughout, within 0.02 semitones. Resampling rather than pitch-shifting: a drone has no tempo
to protect. Only the root is matched, not major/minor or the hum bed's own pitch.

**Listening: the 8-minute track had drums and electronic rhythms.** The selection only looked for
melody and bass holes. Measuring how much level rises within 100ms (500-4000 Hz) separates them:
about 3-5 dB in the drone that was liked, 8-21 dB in every stretch used for that track. With that
rule added, 1 of 8 takes survives.

Dropping "no drums, no melody" from the prompt does not help: 12 more takes (three prompts without
negations, `thinking` on and off) gave 0 usable stretches. ACE-Step puts a pulse in nearly everything.

Extreme time-stretching with randomised phases (paulstretch, 4x, 4s window) does: the worst take goes
from about 17 dB to 3 dB. It leaves the bass fluctuating; replacing everything under 110 Hz with a
sine at the detected root brings that back to the level of the liked mix. Compared
by ear, demos with and without the sine sounded nearly the same; the sine version went into the script
because it measures closest to the liked mix.

## Verdict

- [x] Adopted -- `scripts/long_ambient.py`, with stretching and the synthesised sub. The selection of
  clean stretches described under "What was tried" was removed: nothing depends on it any more.

## Notes

- `/capabilities`' `music_generation` is true with ACE-Step stopped if a Gemini key is set (Lyria 3
  counts). To know whether one satellite is up, read its entry in `services`.
- The restart-on-failure path is unit-tested with a fake only; no real run has needed it since.

- Each take now yields about 10 finished minutes instead of 1.4, so an hour needs 6-7 takes.
- Feeding ffmpeg's `acrossfade` two `asplit` branches of one file silently dropped half the output
  (exit 0). The script uses separate file inputs and checks the resulting length.
- Stable Audio hit a CUDA out-of-memory error at the very end of a generation (7.9 of 8.2 GB held).
  That error is sticky: `/cleanup` then also returns 500, so only a container restart recovers.
- `/status` on that service said `cold` while `model_loaded` was true: a model loaded lazily by
  `/generate` doesn't update the status that `/satellites/{name}/initialize` uses to pick what to evict.
