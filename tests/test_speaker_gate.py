import os

import numpy as np
import pytest

from chatbot.pipeline import speaker_gate as sg


class FakeEmbedder:
    """Returns queued vectors; None once exhausted (models the broken-model path)."""

    def __init__(self, vectors: list[np.ndarray]) -> None:
        self.vectors = list(vectors)
        self.calls = 0

    @property
    def dim(self) -> int:
        return len(self.vectors[0]) if self.vectors else 2

    def embed(self, samples: np.ndarray, sample_rate: int) -> np.ndarray | None:
        self.calls += 1
        return self.vectors.pop(0) if self.vectors else None


def _profile(path, centroid: np.ndarray, threshold: float = 0.6):
    profile = sg.OwnerProfile(centroid=centroid, threshold=threshold, model="fake", created=0.0, samples=1)
    profile.save(path)
    return profile


def _audio(seconds: float, sample_rate: int = 16000, amplitude: float = 0.05) -> np.ndarray:
    # real amplitude, not zeros: the gate skips windows quieter than -45 dBFS
    # and pure silence would embed degenerately (matches every fingerprint)
    t = np.arange(int(seconds * sample_rate)) / float(sample_rate)
    return (amplitude * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)


def test_gate_is_off_unless_explicitly_enabled():
    assert sg.gate_settings({})["enabled"] is False
    assert sg.gate_settings({sg.GATE_ENV: "off"})["enabled"] is False
    settings = sg.gate_settings({sg.GATE_ENV: "on"})
    assert settings["enabled"] is True
    assert settings["mode"] == "gate"
    enroll = sg.gate_settings({sg.GATE_ENV: "enroll"})
    assert enroll["enabled"] is True and enroll["mode"] == "enroll"
    # no env override: the profile's own calibrated threshold governs
    assert settings["threshold"] is None
    assert sg.gate_settings({sg.GATE_ENV: "on", sg.THRESHOLD_ENV: "0.42"})["threshold"] == 0.42
    assert settings["profile_path"] == sg.DEFAULT_PROFILE


def test_profile_roundtrips(tmp_path):
    centroid = np.array([0.3, -0.7, 0.1], dtype=np.float32)
    path = tmp_path / "owner.npz"
    _profile(path, centroid, threshold=0.55)
    loaded = sg.OwnerProfile.load(path)
    assert loaded is not None
    assert np.allclose(loaded.centroid, centroid)
    assert loaded.threshold == 0.55
    assert loaded.samples == 1


def test_match_and_mismatch_against_threshold(tmp_path):
    path = tmp_path / "owner.npz"
    _profile(path, np.array([1.0, 0.0], dtype=np.float32))
    gate = sg.SpeakerGate(
        path,
        0.6,
        tmp_path / "model.onnx",
        embedder=FakeEmbedder([np.array([0.98, 0.02]), np.array([0.0, 1.0])]),
    )
    verdict, cosine, _reason = gate.verdict(_audio(2.0), 16000)
    assert verdict is sg.GateVerdict.MATCH
    assert cosine > 0.9
    verdict, cosine, _reason = gate.verdict(_audio(2.0), 16000)
    assert verdict is sg.GateVerdict.MISMATCH
    assert cosine < 0.1


def test_profile_threshold_governs_without_an_override(tmp_path):
    path = tmp_path / "owner.npz"
    _profile(path, np.array([1.0, 0.0], dtype=np.float32), threshold=0.55)
    awkward = np.array([0.57, 0.8217], dtype=np.float32)  # cosine 0.57: between 0.55 and 0.6
    gate = sg.SpeakerGate(path, None, tmp_path / "m.onnx", embedder=FakeEmbedder([awkward]))
    assert gate.verdict(_audio(2.0), 16000)[0] is sg.GateVerdict.MATCH
    strict = sg.SpeakerGate(path, 0.6, tmp_path / "m.onnx", embedder=FakeEmbedder([awkward]))
    assert strict.verdict(_audio(2.0), 16000)[0] is sg.GateVerdict.MISMATCH


def test_live_gate_reloads_calibrated_cutoff_on_next_phrase(tmp_path):
    path = tmp_path / "owner.npz"
    profile = _profile(path, np.array([1.0, 0.0], dtype=np.float32))
    os.utime(path, (1, 1))  # Distinct timestamps even on coarse filesystems.
    voice = np.array([0.5, np.sqrt(0.75)])
    gate = sg.SpeakerGate(path, None, tmp_path / "m.onnx", embedder=FakeEmbedder([voice, voice]))
    phrase = _audio(1.12)
    assert gate.verdict(phrase, 16000)[0] is sg.GateVerdict.MISMATCH
    profile.threshold = 0.44
    profile.save(path)
    assert gate.verdict(phrase, 16000)[0] is sg.GateVerdict.MATCH


@pytest.mark.parametrize(
    ("profile", "seconds", "vectors"),
    [
        (None, 2.0, [np.array([1.0, 0.0])]),  # no profile: fail open
        ("owner", 0.2, [np.array([1.0, 0.0])]),  # too short to judge: fail open
        ("owner", 2.0, []),  # embedder exhausted: fail open
    ],
)
def test_gate_fails_open(tmp_path, profile, seconds, vectors):
    path = tmp_path / "owner.npz"
    if profile is not None:
        _profile(path, np.array([1.0, 0.0], dtype=np.float32))
    gate = sg.SpeakerGate(path, 0.6, tmp_path / "model.onnx", embedder=FakeEmbedder(vectors))
    verdict, cosine, reason = gate.verdict(_audio(seconds), 16000)
    assert verdict is sg.GateVerdict.SKIP
    assert cosine is None
    assert reason


OWNER = np.array([1.0, 0.0], dtype=np.float32)
OTHER = np.array([0.0, 1.0], dtype=np.float32)


def _live(tmp_path, vectors, mode="gate"):
    path = tmp_path / "owner.npz"
    if mode == "gate":
        _profile(path, OWNER)
    return sg.LiveSpeakerGate(16000, path, None, tmp_path / "model.onnx", mode, FakeEmbedder(vectors), tmp_path / "env")


def test_live_onset_waits_for_identity_and_rechecks_a_miss(tmp_path):
    live = _live(tmp_path, [OTHER, OTHER, OWNER])
    live.add_frame(_audio(0.5))
    assert not live.allows_onset()
    live.add_frame(_audio(1.0))
    assert not live.allows_onset()
    assert not live.allows_onset()
    assert not live.finish()
    live.add_frame(_audio(1.5))
    assert live.allows_onset()
    assert live.finish()
    assert live.gate._embedder.calls == 3


def test_only_a_clear_miss_shortens_the_gap_and_only_for_this_segment(tmp_path):
    near = np.array([0.58, np.sqrt(1 - 0.58**2)], dtype=np.float32)
    live = _live(tmp_path, [OTHER, OTHER, near, OWNER])
    live.add_frame(_audio(1.3))
    assert not live.allows_onset() and live.early_split
    assert not live.finish() and not live.early_split
    live.add_frame(_audio(1.3))
    assert not live.allows_onset() and not live.early_split
    live.add_frame(_audio(1.0))
    assert live.finish() and live.owner_verified


def test_inconclusive_onset_can_recover_with_more_speech(tmp_path):
    live = _live(tmp_path, [OTHER, OWNER])
    live.add_frame(_audio(1.3))
    assert not live.allows_onset()
    live.add_frame(_audio(1.0))
    assert live.finish()


def test_short_stranger_command_does_not_bypass_verification(tmp_path):
    live = _live(tmp_path, [OTHER])
    live.add_frame(_audio(0.45))
    assert not live.finish()


@pytest.mark.parametrize("matches", range(5))
def test_long_speech_needs_a_strict_owner_majority(tmp_path, matches):
    live = _live(tmp_path, [OWNER] * matches + [OTHER] * (4 - matches))
    live.add_frame(_audio(9))
    assert live.finish() is (matches > 2)


@pytest.mark.parametrize("vector", [np.zeros(2), np.array([np.nan, 1.0]), np.ones((2, 1))])
def test_bad_profile_fails_open(tmp_path, vector):
    live = _live(tmp_path, [OTHER])
    _profile(live.gate.profile_path, vector)
    live.add_frame(_audio(1.0))
    assert live.finish()


def test_bad_threshold_does_not_break_startup():
    for value in ("nan", "2.2", "oops"):
        assert sg.gate_settings({sg.GATE_ENV: "on", sg.THRESHOLD_ENV: value})["threshold"] is None


def test_silence_windows_are_skipped_not_embedded(tmp_path):
    """CAM++ embeds pure silence as a vector that matches every fingerprint."""
    path = tmp_path / "owner.npz"
    _profile(path, np.array([1.0, 0.0], dtype=np.float32))
    embedder = FakeEmbedder([np.array([1.0, 0.0])])
    gate = sg.SpeakerGate(path, 0.6, tmp_path / "m.onnx", embedder=embedder)
    verdict, _cos, reason = gate.verdict(_audio(9.0, amplitude=0.0), 16000)
    assert verdict is sg.GateVerdict.SKIP
    assert "loud enough" in reason
    assert embedder.calls == 0, "silence must never reach the embedder"


def test_enroll_mode_collects_live_speech_then_gates(tmp_path):
    path = tmp_path / "owner.npz"
    env = tmp_path / "env"
    env.write_text("export OTHER=1\nexport SPEAKER_GATE=enroll\n")
    live = _live(tmp_path, [OWNER] * 9 + [OTHER, OWNER, OTHER], mode="enroll")
    for seconds in (3, 6, 5, 6):
        live.add_frame(_audio(seconds))
        assert live.finish()
    # An outlier is excluded, and the gate waits for actual replacement speech.
    assert not path.exists()
    live.add_frame(_audio(2))
    assert live.finish()
    assert live.mode == "gate"
    profile = sg.OwnerProfile.load(path)
    assert profile is not None and profile.samples == 10
    np.testing.assert_allclose(profile.centroid, OWNER)
    assert path.stat().st_mode & 0o777 == 0o600
    assert env.read_text() == "export OTHER=1\nexport SPEAKER_GATE=on\n"
    live.add_frame(_audio(2))
    assert not live.finish()


def test_incomplete_enrollment_does_not_span_sessions(tmp_path):
    live = _live(tmp_path, [OWNER] * 12, mode="enroll")
    live.add_frame(_audio(18))
    assert live.finish()
    live.reset()
    live.add_frame(_audio(4))
    assert live.finish()
    assert not live.gate.profile_path.exists()


def test_real_model_smoke(tmp_path):
    """Only runs where sherpa-onnx and the downloaded model exist (never in CI)."""
    pytest.importorskip("sherpa_onnx")
    if not sg.DEFAULT_MODEL.is_file():
        pytest.skip("embedding model not downloaded")
    embedder = sg.SpeakerEmbedder(sg.DEFAULT_MODEL)
    noise = np.random.default_rng(0).standard_normal(16000 * 2).astype(np.float32) * 0.01
    embedding = embedder.embed(noise, 16000)
    assert embedding is not None
    assert len(embedding) == embedder.dim  # 512 for the en-voxceleb CAM++ model


def test_quoted_enrollment_switch_preserves_other_settings(tmp_path):
    env = tmp_path / "env"
    env.write_text('export SPEAKER_GATE="enroll" # once\nexport SPEAKER_GATE_PROFILE=/tmp/fixture\n')
    sg.persist_gate_on(env)
    assert env.read_text() == "export SPEAKER_GATE=on # once\nexport SPEAKER_GATE_PROFILE=/tmp/fixture\n"


def test_held_speech_is_included_in_stitched_verdict(tmp_path):
    live = _live(tmp_path, [OTHER])
    live.add_frame(_audio(0.25))
    held = live.take_audio()
    live.add_frame(_audio(0.25))
    live.prepend(held)
    assert not live.finish()


def test_equal_mix_of_speakers_cannot_enroll_their_midpoint(tmp_path):
    live = _live(tmp_path, [OWNER, OTHER] * 5, mode="enroll")
    live.add_frame(_audio(20))
    assert live.finish()
    assert live.mode == "enroll"
    assert not live.gate.profile_path.exists()
