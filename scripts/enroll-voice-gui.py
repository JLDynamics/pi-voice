#!/usr/bin/env python3
"""Launch Pi Voice Setup or run its local, in-memory enrollment worker."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from chatbot.pipeline.speaker_gate import (  # noqa: E402
    ENROLL_MIN_SECONDS,
    LiveSpeakerGate,
    OwnerProfile,
    gate_settings,
)

APP = ROOT / "pi-voice/build/Pi Voice Setup.app"
VOICE = ROOT / "macos/Voice/build/Voice.app/Contents/MacOS/Voice"
RATE = 16000
CAPTURE_FLAG = "--enrollment-pcm"
WORKER_FLAG = "--worker"


def report(state: str, **data: object) -> None:
    print(json.dumps({"state": state, **data}), flush=True)


def enable_gate(path: Path) -> None:
    """Change only the gate switch. Preserve unrelated credentials and comments."""
    original = path.read_text() if path.exists() else ""
    setting = re.compile(r"(?m)^[ \t]*(?:export[ \t]+)?SPEAKER_GATE=[^\s;#]+(?=[ \t]*(?:#.*)?$)")
    updated, count = setting.subn("export SPEAKER_GATE=on", original)
    if not count:
        updated = original + ("" if not original or original.endswith("\n") else "\n") + "export SPEAKER_GATE=on\n"
    if updated == original:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(updated)
            handle.flush()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def collect(pcm: BinaryIO, control: BinaryIO, gate: LiveSpeakerGate, detector) -> OwnerProfile | None:
    """Use the call's active frames, excluding pauses. Never persist a partial sample."""
    import numpy as np
    import torch

    start = last_audio = time.monotonic()
    pending = bytearray()
    frames = 0
    peak = 0.0
    while time.monotonic() - start < 180:
        ready, _, _ = select.select([pcm, control], [], [], 0.5)
        if control in ready:  # Cancel, EOF or premature save.
            return None
        if pcm not in ready:
            if time.monotonic() - last_audio > (5 if frames else 60):
                raise RuntimeError("No audio received. Check your microphone and try again.")
            continue
        chunk = os.read(pcm.fileno(), 8192)
        if not chunk:
            raise RuntimeError("Microphone unavailable. Check microphone access in System Settings.")
        last_audio = time.monotonic()
        pending.extend(chunk)
        while len(pending) >= 1024:
            frame = np.frombuffer(pending[:1024], dtype="<i2").astype(np.float32) / 32768
            del pending[:1024]
            detector(torch.from_numpy(frame))
            peak = max(peak, float(np.max(np.abs(frame))))
            frames += 1
            if detector.frame_active:
                profile = gate.collect_enrollment(frame)
                if profile is not None:
                    return profile
            if frames == 1 or frames % 4 == 0:
                report("recording", seconds=gate.enrolled_seconds, target=ENROLL_MIN_SECONDS, level=peak)
                peak = 0.0
    raise RuntimeError("Couldn’t isolate enough consistent speech. Try again in a quieter room.")


def confirm(profile: OwnerProfile, control: BinaryIO, destination: Path, env: Path) -> None:
    report("ready")
    if control.readline() != b"save\n":
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    profile.save(destination)
    try:
        enable_gate(env)
    except OSError as exc:
        raise RuntimeError("Profile saved. Couldn’t enable filtering in the config file.") from exc
    report("saved")


def run() -> None:
    import torch
    from service_state import probe

    from chatbot.VAD.vad_iterator import VADIterator

    if probe("http://127.0.0.1:8766/health", str(ROOT)) != "unreachable":
        raise RuntimeError("A voice service is running. Finish your call before recording a new profile.")
    if not VOICE.is_file() or VOICE.stat().st_mtime < (ROOT / "macos/Voice/Sources/App/VoiceApp.swift").stat().st_mtime:
        raise RuntimeError("Rebuild Voice with bash macos/Voice/scripts/build.sh before recording.")
    settings = gate_settings({**os.environ, "SPEAKER_GATE": "enroll"})
    settings.pop("enabled")
    gate = LiveSpeakerGate(RATE, **settings)
    if gate.gate._embedder_or_none() is None:
        raise RuntimeError("Install sherpa-onnx and the speaker model using the Speaker gate section of README.md.")
    model, _ = torch.hub.load("snakers4/silero-vad:master", "silero_vad", trust_repo=True, skip_validation=True)
    detector = VADIterator(
        model,
        threshold=float(os.getenv("VAD_THRESH", "0.6")),
        min_silence_duration_ms=int(os.getenv("VAD_MIN_SILENCE_MS", "800")),
    )
    control = sys.stdin.buffer
    if select.select([control], [], [], 0)[0]:
        return
    with subprocess.Popen([str(VOICE), CAPTURE_FLAG], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        assert child.stdout is not None and child.stdin is not None
        try:
            profile = collect(child.stdout, control, gate, detector)
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.terminate()
    if profile is not None:
        env = Path(os.getenv("CHATBOT_ENV") or "~/.config/chatbot/env").expanduser()
        confirm(profile, control, settings["profile_path"], env)


if __name__ == "__main__":
    if sys.argv[1:] != [WORKER_FLAG]:
        if not APP.exists():
            raise SystemExit("Build Pi Voice Setup with bash macos/Voice/scripts/build.sh")
        raise SystemExit(subprocess.call(["/usr/bin/open", str(APP)]))
    try:
        run()
    except Exception as error:
        report("error", message=str(error))
        raise SystemExit(1)
