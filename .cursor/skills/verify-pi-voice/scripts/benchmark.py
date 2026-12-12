"""Measure synthetic voice turns against a disposable backend. Never opens the mic."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets
from speaker_probe import ENROLLMENT, OWNER, PV, speech

REPO = PV.parents[4]
STORY = (
    "My little brother and I were talking about growing tomatoes together on the balcony "
    "and I was telling him that we might have to wait a few weeks before we can see "
    "the first green leaves, and he was asking me, um"
)
QUESTION = "If we have to wait one more week, how many days is that?"
BACKGROUND = "The purple bicycle is near the fountain. Please leave the purple bicycle at the park."
PHRASES = (
    "Sometimes it helps to take a little time and let the idea settle.",
    "The first thing I noticed was the sound of the rain on the roof.",
    "We can pick this up tomorrow. It was really nice talking with you.",
)
PLAN = re.compile(r"<(?:think|analysis|reasoning)|^(?:so,? )?the user (?:is|wants|asked)|^analysis:", re.I)


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


async def send(ws, kind, **fields):
    await ws.send(json.dumps({"type": kind, **fields}))


async def receive(ws):
    event = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
    require(event["type"] != "error", "realtime protocol error")
    return event


async def play(ws, pcm, start):
    # The server measures real silence. Bursting all audio would bypass the pause.
    for i in range(0, len(pcm), 1280):
        chunk = pcm[i : i + 1280]
        await send(ws, "input_audio_buffer.append", audio=base64.b64encode(chunk).decode())
        await asyncio.sleep(max(0, start + (i + len(chunk)) / 32000 - time.monotonic()))


async def turn(ws, pcm, expected, pause=None):
    start = time.monotonic()
    end = start + len(pcm) / 32000
    sender = asyncio.create_task(play(ws, pcm + bytes(64000), start))
    events = []
    answer = ""
    transcript = ""
    first = None
    cue = None
    try:
        while True:
            require(time.monotonic() < end + 35, "voice turn timed out")
            event = await receive(ws)
            now = time.monotonic()
            kind = event["type"]
            events.append(kind)
            if kind == "input_audio_buffer.listening":
                require(pause is not None and 0 < now - start - pause < 4, "mistimed listening cue")
                require(any(base64.b64decode(event["audio"])), "empty cue")
                cue = round(now - start - pause, 3)
            elif kind == "conversation.item.input_audio_transcription.completed":
                transcript += event["transcript"]
            elif kind == "response.output_audio_transcript.delta":
                answer += event["delta"]
            elif kind == "response.output_audio.delta" and first is None:
                if any(base64.b64decode(event["delta"])):
                    first = now
            elif kind == "response.done":
                require(event["response"]["status"] == "completed", "incomplete answer")
                break
            if kind.startswith("response.") or kind == "input_audio_buffer.turn_admitted":
                require(now >= end - 0.15, "premature admission or response")
    finally:
        await sender
    require(events.count("response.created") == 1, "expected exactly one response")
    require(events.count("input_audio_buffer.turn_admitted") == 1, "expected one admission")
    require(events.count("conversation.item.input_audio_transcription.completed") == 1, "split transcript")
    require(events.count("input_audio_buffer.listening") == int(pause is not None), "unexpected cue count")
    require(first is not None and re.search(expected, answer, re.I), "missing audio or wrong answer")
    require(not PLAN.search(answer.strip()), "possible spoken planning")
    if pause is not None:
        require("tomato" in transcript.lower() and "week" in transcript.lower(), "lost part of the turn")
    return {"first_audio_s": round(first - end, 3), "cue_after_s": cue, "admissions": 1}


async def pace(ws):
    seconds = 0.0
    for phrase in PHRASES:
        await send(ws, "response.speak", text=phrase)
        audio = bytearray()
        while True:
            event = await receive(ws)
            if event["type"] == "response.output_audio.delta":
                audio.extend(base64.b64decode(event["delta"]))
            elif event["type"] == "response.done":
                require(event["response"]["status"] == "completed" and any(audio), "pace render failed")
                break
        seconds += len(audio) / 48000
    return round(sum(len(line.split()) for line in PHRASES) * 60 / seconds, 1)


async def measure(run, clips, repeats):
    state = json.loads((run / "state.json").read_text())

    def usage():
        with urllib.request.urlopen(f"http://127.0.0.1:{state['port']}/v1/usage", timeout=5) as response:
            return json.load(response)

    before = usage()
    async with websockets.connect(state["ws_url"]) as ws:
        require((await receive(ws))["type"] == "session.created", "backend not ready")
        await send(ws, "session.update", session={"type": "realtime", "thinker": "luna", "listening_cues": True})
        require((await receive(ws))["type"] == "session.updated", "session rejected")
        prefix = bytes(16000) + clips["story"]
        result = await turn(ws, prefix + bytes(4 * 32000) + clips["question"], r"\b(seven|7)\b", len(prefix) / 32000)
        after = usage()
        require(after["total_tokens"] > before["total_tokens"], "model usage missing")
        # A spoken distractor must stay out of the chat, but be available on request.
        await play(ws, bytes(16000) + clips["background"] + bytes(64000), time.monotonic())
        try:
            await asyncio.wait_for(ws.recv(), 0.4)
        except TimeoutError:
            pass
        else:
            raise RuntimeError("background speech caused a realtime event")
        recall = await turn(ws, bytes(16000) + clips["recall"], r"purple bicycle")
        require(usage()["total_tokens"] == after["total_tokens"], "background used the model")
        speeds = [await pace(ws) for _ in range(repeats)]
        require(usage()["total_errors"] == before["total_errors"], "backend errors")
        return {"pause": result, "background_recall": recall, "pace_wpm": speeds}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=1, choices=range(1, 101), metavar="1..100")
    parser.add_argument("--model", help="Override MODEL in the disposable backend only")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="pv-benchmark-"))
    print(f"Evidence: {root}", flush=True)
    with tempfile.TemporaryDirectory(dir=root) as folder:
        run_benchmark(args, root, Path(folder))


def run_benchmark(args, root, fixtures):
    config = fixtures / "env"
    profile = fixtures / "fixture.npz"
    config.write_text(
        'source "$HOME/.config/chatbot/env"\n'
        "export SPEAKER_GATE=on VOICE_BACKGROUND=on VOICE_LISTENING_CUES=on STT_LOCALE=en-US\n"
        f"export SPEAKER_GATE_PROFILE={shlex.quote(str(profile))} SPEAKER_GATE_THRESHOLD=0.6\n"
    )
    if args.model:
        with config.open("a") as stream:
            stream.write(f"export MODEL={shlex.quote(args.model)}\n")
    env = dict(
        os.environ, PV_VERIFY_ROOT=str(root), CHATBOT_ENV=str(config), SPEAKER_GATE="on", VERIFY_VOICE_SPEAKER=OWNER
    )
    with tempfile.TemporaryDirectory(dir=root) as folder:
        tmp = Path(folder)
        speech(tmp, OWNER, ENROLLMENT)
        subprocess.run(
            [sys.executable, REPO / "scripts/enroll-voice.py", "--profile", profile, "--wav", tmp / f"{OWNER}.wav"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        clips = {}
        for key, voice, text in [
            ("story", OWNER, STORY),
            ("question", OWNER, QUESTION),
            ("background", "Daniel", BACKGROUND),
            ("recall", OWNER, "What did the people in the video say?"),
        ]:
            (tmp / key).mkdir()
            clips[key] = speech(tmp / key, voice, text).astype("<i2").tobytes()

    def pv(*argv):
        subprocess.run([sys.executable, PV, *argv], env=env, check=True)

    try:
        start = time.monotonic()
        pv("launch")
        ready = round(time.monotonic() - start, 3)
        pv("doctor")
        run = root / (root / "latest").read_text().strip()
        results = asyncio.run(measure(run, clips, args.repeat))
        results["launch_to_ready_s"] = ready
        print(json.dumps(results), flush=True)
        (run / "evidence/benchmark.json").write_text(json.dumps(results, indent=2) + "\n")
    finally:
        if (root / "latest").exists():
            pv("cleanup")


if __name__ == "__main__":
    main()
