"""Pi setup keeps voice samples local and requires an explicit save."""

import importlib.util
import io
import json
import os
from pathlib import Path

import numpy as np
import pytest

from chatbot.pipeline.speaker_gate import LiveSpeakerGate, OwnerProfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("setup_worker", ROOT / "scripts/enroll-voice-gui.py")
assert spec and spec.loader
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


CONTRACT = json.loads((ROOT / "contracts/pi-voice.json").read_text())["enrollment"]


def test_capture_contract():
    assert worker.CAPTURE_FLAG == CONTRACT["captureFlag"]
    assert worker.WORKER_FLAG == CONTRACT["workerFlag"]
    assert worker.RATE == CONTRACT["sampleRate"]
    assert worker.ENROLL_MIN_SECONDS == CONTRACT["updates"][0]["target"]
    assert worker.CAPTURE_FLAG in (ROOT / "macos/Voice/Sources/App/VoiceApp.swift").read_text()


def profile():
    return OwnerProfile(centroid=np.array([1.0, 0.0]), threshold=0.6, model="test", created=1, samples=10)


@pytest.mark.parametrize("command", [b"", b"cancel\n", b"stop\n"])
def test_discard_or_window_close_preserves_existing_profile(tmp_path, command):
    destination, env = tmp_path / "profile.npz", tmp_path / "env"
    destination.write_bytes(b"previous")
    worker.confirm(profile(), io.BytesIO(command), destination, env)
    assert destination.read_bytes() == b"previous"
    assert not env.exists()


def test_explicit_save_and_enable(tmp_path, capsys):
    destination, env = tmp_path / "profile.npz", tmp_path / "env"
    env.write_text('export MODEL=fixture\nexport SPEAKER_GATE="off" # my setting\n')
    worker.confirm(profile(), io.BytesIO(CONTRACT["saveLine"].encode()), destination, env)
    events = [json.loads(line)["state"] for line in capsys.readouterr().out.splitlines()]
    assert events == ["ready", "saved"]
    assert OwnerProfile.load(destination).samples == 10
    assert env.read_text() == "export MODEL=fixture\nexport SPEAKER_GATE=on # my setting\n"
    assert env.stat().st_mode & 0o777 == destination.stat().st_mode & 0o777 == 0o600
    worker.enable_gate(env)
    assert env.read_text().count("SPEAKER_GATE=") == 1


def test_cancel_during_capture_stops_immediately(tmp_path):
    r, w = os.pipe()
    cr, cw = os.pipe()
    with os.fdopen(r, "rb") as pcm, os.fdopen(w, "wb"), os.fdopen(cr, "rb") as control:
        os.close(cw)
        assert worker.collect(pcm, control, None, None) is None


def test_manual_collection_never_auto_saves(tmp_path):
    vectors = np.array([1.0, 0.0], dtype=np.float32)

    class Stable:
        def embed(self, audio, rate):
            return vectors

    destination = tmp_path / "owner.npz"
    gate = LiveSpeakerGate(16000, destination, None, tmp_path / "fixture", "enroll", Stable(), tmp_path / "env")
    sample = np.full(16000, 0.1, dtype=np.float32)
    for _ in range(19):
        assert gate.collect_enrollment(sample) is None
    assert gate.enrolled_seconds == 19
    result = gate.collect_enrollment(sample)
    assert result is not None and result.samples == 10
    assert not destination.exists() and not (tmp_path / "env").exists()
