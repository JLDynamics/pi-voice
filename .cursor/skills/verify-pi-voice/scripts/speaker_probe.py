"""Exercise local speaker verification on a disposable pv.py backend (macOS)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
import websockets

PV = Path(__file__).with_name("pv.py")
OWNER = "Samantha"
ENROLLMENT = (
    "Today we are testing how well a voice conversation works in a room with a television. "
    "I would like you to listen to my voice. Please remember these words for later. "
    "The air is clear outside and it might be a nice day for a walk by the river. "
    "I can see the mountains from my bedroom window and a few birds in the trees. "
    "When the rain finally stopped, I got my bicycle from the garage and met a friend for lunch. "
    "We ordered some tea, shared a sandwich and talked about the trip we planned for next month."
)
TEST = (
    "Hello there, can you hear me? Please tell me what two plus two is. "
    "What is the weather like outside today? Can you remember the secret number?"
)


def speech(root: Path, voice: str, text: str) -> np.ndarray:
    aiff = root / f"{voice}.aiff"
    wav = aiff.with_suffix(".wav")
    subprocess.run(["say", "-v", voice, "-o", aiff, text], check=True)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", aiff, wav], check=True)
    with wave.open(str(wav), "rb") as audio:
        if (audio.getnchannels(), audio.getframerate(), audio.getsampwidth()) != (1, 16000, 2):
            raise ValueError("expected mono PCM16 at 16 kHz")
        return np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")


async def probe(
    run: Path, profile: Path, enrollment: np.ndarray, clips: dict[str, np.ndarray], transition: np.ndarray
) -> None:
    state = json.loads((run / "state.json").read_text())
    log = run / "logs/server.log"
    async with websockets.connect(state["ws_url"]) as ws:
        if json.loads(await ws.recv())["type"] != "session.created":
            raise RuntimeError("fixture backend unavailable")
        # Real STT and turn admission, without sending transcripts to a model.
        await ws.send(json.dumps({"type": "session.update", "session": {"type": "realtime", "thinker": "pi"}}))
        if json.loads(await ws.recv())["type"] != "session.updated":
            raise RuntimeError("session setup failed")

        async def check(label: str, samples: np.ndarray, expected: bool, *, check_switch: bool = False) -> None:
            offset = log.stat().st_size
            pcm = bytes(16000) + samples.astype("<i2").tobytes() + bytes(32000 * 4)
            for i in range(0, len(pcm), 1280):
                chunk = base64.b64encode(pcm[i : i + 1280]).decode()
                await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": chunk}))
                if i % 12800 == 0:
                    await asyncio.sleep(0.01)
            events = []
            transcript = ""
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                try:
                    event = json.loads(await asyncio.wait_for(ws.recv(), 0.4))
                    events.append(event["type"])
                    if event["type"] == "conversation.item.input_audio_transcription.completed":
                        transcript += event["transcript"].lower()
                except TimeoutError:
                    # Silence alone could mean the VAD never fired, or a dead service.
                    decisions = log.read_bytes()[offset:].decode(errors="replace")
                    if expected and "conversation.item.input_audio_transcription.completed" in events:
                        break
                    if not expected and "speaker gate: final mismatch" in decisions:
                        break
            else:
                raise RuntimeError(f"{label}: missing decision, events={events}")
            if expected:
                if "input_audio_buffer.turn_admitted" not in events or "error" in events:
                    raise RuntimeError(f"{label}: expected admission, got {events}")
            elif events:
                raise RuntimeError(f"{label}: unexpected interruption or turn {events}")
            if check_switch:
                if events.count("input_audio_buffer.turn_admitted") != 1 or not (
                    "minutes" in transcript and "hour" in transcript and "bicycle" not in transcript
                ):
                    raise RuntimeError("expected only the owner's question after a speaker change")
            print(f"PASS {label}  {'admitted' if expected else 'rejected without onset'}", flush=True)

        await check("enrollment", enrollment, True)
        if not profile.is_file():
            raise RuntimeError("insufficient consistent enrollment speech")
        for name, clip in clips.items():
            if name != OWNER:
                await check(name, clip, False)
        n = min(len(clips[OWNER]), len(clips["Daniel"]))
        owner, other = clips[OWNER][:n].astype(float), clips["Daniel"][:n].astype(float)
        await check("owner with quieter competing speech", (owner + 0.2 * other) / 1.2, True)
        await check("louder competing speech", (owner + 5 * other) / 6, False)
        await check("owner after rejections", clips[OWNER], True)
        await check("owner 450ms after background", transition, True, check_switch=True)


def speaker_transition(folder: Path) -> np.ndarray:
    def clip(voice: str, text: str) -> np.ndarray:
        samples = speech(folder, voice, text)
        active = np.flatnonzero(abs(samples.astype(int)) > 150)
        return samples[max(0, active[0] - 480) : active[-1] + 480]

    background = clip("Daniel", "The purple bicycle is near the fountain. Please leave the purple bicycle by the park.")
    owner = clip(OWNER, "Hello there, can you tell me how many minutes there are in one hour?")
    return np.concatenate((background, np.zeros(7200, dtype=np.int16), owner))


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="pv-speaker-"))
    print(f"Evidence directory {root}", flush=True)
    profile = root / "fixture.npz"
    config = root / "env"
    config.write_text(
        'source "$HOME/.config/chatbot/env"\n'
        "export SPEAKER_GATE=enroll\n"
        f"export SPEAKER_GATE_PROFILE={shlex.quote(str(profile))}\n"
        "export SPEAKER_GATE_THRESHOLD=0.6\n"
    )
    env = dict(os.environ, PV_VERIFY_ROOT=str(root), CHATBOT_ENV=str(config), SPEAKER_GATE="enroll")
    with tempfile.TemporaryDirectory(dir=root) as folder:
        enrollment = speech(Path(folder), OWNER, ENROLLMENT)
    with tempfile.TemporaryDirectory(dir=root) as folder:
        transition = speaker_transition(Path(folder))
    with tempfile.TemporaryDirectory(dir=root) as folder:
        clips = {name: speech(Path(folder), name, TEST) for name in [OWNER, "Alex", "Karen", "Fred", "Daniel"]}
    try:
        subprocess.run([sys.executable, PV, "launch"], env=env, check=True)
        run = root / (root / "latest").read_text().strip()
        asyncio.run(probe(run, profile, enrollment, clips, transition))
    finally:
        if (root / "latest").exists():
            subprocess.run([sys.executable, PV, "cleanup"], env=env, check=True)


if __name__ == "__main__":
    main()
