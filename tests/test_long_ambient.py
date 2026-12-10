"""Unit tests for scripts/long_ambient.py's pure logic: that stretching removes
percussion, that blocks share a root, and that it stops generating once it has enough. The sound
itself is checked by ear, not here.
"""

import importlib.util
from pathlib import Path

import numpy as np
import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "long_ambient.py"
_spec = importlib.util.spec_from_file_location("long_ambient", _PATH)
assert _spec and _spec.loader
long_ambient = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(long_ambient)

RATE = long_ambient.ANALYSIS_RATE


def _tone(freq: float, seconds: float, level: float) -> np.ndarray:
    t = np.arange(int(seconds * RATE)) / RATE
    return (level * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _clicks(seconds: float) -> np.ndarray:
    """A drone with a hit every half second."""
    rng = np.random.default_rng(0)
    out = _tone(60, seconds, 0.3) + _tone(600, seconds, 0.02)
    for start in range(0, len(out) - 800, RATE // 2):
        out[start : start + 800] += (0.3 * rng.standard_normal(800)).astype(np.float32)
    return out


def test_stretching_dissolves_percussion_and_keeps_the_pitch():
    hits = _clicks(30)
    assert np.median(long_ambient.attack_levels(hits, RATE)) > 10

    [out] = long_ambient.stretch(hits[None], RATE, 4.0, seed=1)
    assert len(out) / RATE == pytest.approx(4 * (30 - 4) - 2, abs=2.5)
    assert np.median(long_ambient.attack_levels(out, RATE)) < long_ambient.MAX_ATTACK_DB
    before = long_ambient.find_root(hits, RATE)
    assert long_ambient.find_root(out, RATE) == pytest.approx(before, abs=0.2)


def test_slices_with_a_silent_gap_are_skipped():
    # 5s intro, three 48s slices, 20s outro; the gap is in the second slice.
    samples = _tone(60, 5 + 3 * 48 + 20, 0.5)
    samples[70 * RATE : 73 * RATE] = 0
    assert long_ambient.usable_slices(samples, RATE) == [5.0, 101.0]
    assert long_ambient.usable_slices(np.zeros(200 * RATE), RATE) == []


class _FakeStack:
    def __init__(self, fail_first=0):
        self.fail, self.made, self.required = fail_first, 0, []
        self.releases = self.restarts = 0

    def restart_effects_service(self):
        self.restarts += 1

    def release_effects_model(self):
        self.releases += 1

    def require(self, service, env_var):
        self.required.append(service)

    def generate(self, path, form, output):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("boom")
        self.made += 1
        output.write_bytes(b"x")


@pytest.fixture
def every_take_yields_two_slices(monkeypatch):
    def fake(take, tmp):
        return [
            long_ambient.Segment(take, f"{take.stem}/{i}", 100.0, 0.0) for i in (1, 2)
        ]

    monkeypatch.setattr(long_ambient, "stretch_take", fake)


def _args(*extra):
    return long_ambient.parse_args(["out.mp3", "--minutes", "8", *extra])


def test_generates_only_what_is_missing(tmp_path, every_take_yields_two_slices):
    # Four 100s slices crossfade to 355s, six to 525s; 8 min is 480.
    (tmp_path / "take_004.mp3").write_bytes(b"x")
    stack = _FakeStack(fail_first=2)
    segments = long_ambient.collect_segments(stack, tmp_path, tmp_path, _args())
    assert [s.label for s in segments] == [
        "take_004/1",
        "take_005/1",
        "take_006/1",
        "take_004/2",
        "take_005/2",
        "take_006/2",
    ]
    assert stack.required == ["acestep"]


def test_gives_up_after_repeated_failures(tmp_path, every_take_yields_two_slices):
    with pytest.raises(RuntimeError, match="boom"):
        long_ambient.collect_segments(
            _FakeStack(fail_first=9), tmp_path, tmp_path, _args()
        )


def test_max_takes_and_mix_only_stop_with_a_clear_error(
    tmp_path, every_take_yields_two_slices
):
    with pytest.raises(RuntimeError, match="Not enough material"):
        long_ambient.collect_segments(
            _FakeStack(), tmp_path, tmp_path, _args("--max-takes", "1")
        )
    with pytest.raises(RuntimeError, match="without --mix-only"):
        long_ambient.collect_segments(None, tmp_path, tmp_path, _args("--mix-only"))


def test_failed_effect_restarts_the_service_and_retries(tmp_path):
    (tmp_path / "hum.wav").write_bytes(b"x")
    stack = _FakeStack(fail_first=1)
    long_ambient.generate_effects(stack, tmp_path, _args())
    assert stack.made == 3  # the existing hum is not regenerated
    assert stack.restarts == 1
    assert stack.releases == 1  # afterwards, to make room for music


def test_mix_only_names_the_missing_effects(tmp_path):
    with pytest.raises(RuntimeError, match="accent.wav missing"):
        long_ambient.generate_effects(None, tmp_path, _args("--mix-only"))


def test_hosted_music_does_not_pass_for_a_running_acestep(monkeypatch):
    stack = long_ambient.Stack("http://test")
    capabilities = {
        "music_generation": True,  # Lyria 3 alone makes this true
        "services": [{"env_var": "ACESTEP_URL", "reachable": False}],
    }
    monkeypatch.setattr(stack, "_get", lambda path: capabilities)
    ready = stack._reachable("ACESTEP_URL")
    assert not ready()
    capabilities["services"][0]["reachable"] = True
    assert ready()


def _segment(root):
    return long_ambient.Segment(Path("x.wav"), "x", 100.0, root)


@pytest.mark.parametrize(
    ("freq", "root"), [(65.406, 0.0), (103.826, 8.0), (110.0, 9.0), (56.6, 9.5)]
)
def test_root_is_found_to_a_fraction_of_a_semitone(freq, root):
    samples = _tone(freq, 20, 0.5) + _tone(freq * 3, 20, 0.1)
    found = long_ambient.find_root(samples, RATE)
    assert 0 <= found < 12
    assert (found - root + 6) % 12 - 6 == pytest.approx(0, abs=0.1)


def test_shifts_bring_every_segment_to_one_root_the_short_way_round():
    roots = [0.0, 0.1, 8.0, 9.0, 11.5]
    shifts = long_ambient.plan_shifts([_segment(r) for r in roots])
    landed = [(r + s) % 12 for r, s in zip(roots, shifts, strict=True)]
    assert landed == pytest.approx([landed[0]] * len(roots))
    assert max(abs(s) for s in shifts) <= 3


def test_music_length_accounts_for_the_retuning():
    # A tritone apart: one moves down six semitones or both meet in between.
    segments = [_segment(0.0), _segment(6.0)]
    lengths = [100 / 2 ** (n / 12) for n in long_ambient.plan_shifts(segments)]
    assert long_ambient.music_seconds(segments) == pytest.approx(sum(lengths) - 15)
    assert long_ambient.music_seconds([]) == 0


@pytest.mark.parametrize("root", [0.0, 5.0, 6.0, 11.9])
def test_sub_lands_in_its_octave(root):
    frequency = long_ambient.sub_frequency(root)
    assert 45 <= frequency < 90
    note = (12 * np.log2(frequency / 440) + 69 - root) % 12
    assert min(note, 12 - note) == pytest.approx(0, abs=1e-6)
