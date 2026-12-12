#!/usr/bin/env python3
"""Inspect a Pi Conversation Recorder WAV locally. Results go only to stdout."""

import argparse
import json
import statistics
import subprocess
import wave
from pathlib import Path

import numpy as np
import torch
from torchaudio.functional import resample

RATE = 16000
HELPER = Path(__file__).resolve().parents[1] / "macos/SpeechHelper/build/speech-helper"


def suppress_speaker_bleed(mic: torch.Tensor, mac: torch.Tensor) -> torch.Tensor:
    """Attenuate short mic windows dominated by delayed copies of Mac playback.

    Check waveform similarity, delay and relative level together. Leave strong
    near-end speech alone. This is offline only and never modifies the WAV.
    """
    window = RATE // 4
    max_delay = RATE // 8
    signal = mic.numpy()
    reference = np.pad(mac.numpy(), (max_delay, 0))
    clean = mic.clone()
    size = 1 << (window + max_delay - 1).bit_length()
    for pos in range(0, len(signal) - window + 1, window):
        local = signal[pos : pos + window]
        remote = reference[pos : pos + window + max_delay]
        power = float(local @ local)
        if power < 1e-8 or remote @ remote < power:
            continue
        # Only valid lags, with energy normalized at the matching delay.
        corr = np.fft.irfft(np.fft.rfft(remote, size) * np.fft.rfft(local, size).conj())[: max_delay + 1]
        energy = np.cumsum(np.r_[0.0, remote.astype(np.float64) ** 2])
        power_at_lag = energy[window:] - energy[:-window]
        if np.any((power_at_lag > 2 * power) & (corr**2 > 0.20**2 * power * power_at_lag)):
            clean[pos : pos + window] = 0
    return clean


def transcribe(clip: torch.Tensor, locale: str) -> str:
    pcm = (clip.clamp(-1, 1) * 32767).short().numpy().astype("<i2")
    result = subprocess.run(
        [str(HELPER), "--locale", locale, "--sample-rate", str(RATE)],
        input=pcm.tobytes(),
        capture_output=True,
        timeout=90,
    )
    if not result.stdout:
        raise SystemExit("Speech helper failed. Check the on-device language model.")
    response = json.loads(result.stdout)
    if result.returncode or response.get("error"):
        raise SystemExit(response.get("error") or "Could not transcribe the recording.")
    return response.get("text") or ""


def summarize(segments: list[dict], stereo: bool) -> dict:
    turns: list[dict] = []
    gaps = []
    for segment in sorted(segments, key=lambda item: item["start"]):
        last = turns[-1] if turns else None
        gap = round(segment["start"] - last["end"], 3) if last else None
        if last and last["source"] == segment["source"] and gap is not None and gap < 6:
            last["pauses"].append(gap)
            last["end"] = segment["end"]
            last["text"] = (last["text"] + " " + segment["text"]).strip()
            continue
        turn = dict(segment, pauses=[])
        if last and last["source"] == "mic" and segment["source"] == "mac":
            turn["gap_after_mic"] = gap
            gaps.append(gap)
        turns.append(turn)

    replies = [t for t in turns if t["source"] == "mac" and t["text"]]
    durations = sum(t["end"] - t["start"] for t in replies)
    counts = [len(t["text"].split()) for t in replies]
    return {
        "note": (
            "Estimated seconds. A negative gap suggests overlap. Mic bleed and unrelated Mac sounds can skew timing."
            if stereo
            else "Room audio mixes both voices. Speaker-specific measurements are unavailable."
        ),
        "median_gap_s": statistics.median(gaps) if gaps else None,
        "median_mac_words": statistics.median(counts) if counts else None,
        "mac_words_per_minute": round(60 * sum(counts) / durations) if durations else None,
        "turns": turns,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wav", type=Path)
    parser.add_argument("--locale", default="en-US")
    args = parser.parse_args()
    cache = Path(torch.hub.get_dir()) / "snakers4_silero-vad_master"
    if not cache.is_dir() or not HELPER.exists():
        raise SystemExit("Build SpeechHelper and run the Pi Voice backend once to cache Silero.")
    with wave.open(str(args.wav)) as audio:
        channels = audio.getnchannels()
        if channels not in (1, 2) or audio.getsampwidth() != 2:
            raise SystemExit("Expected a mono or stereo 16-bit PCM WAV.")
        rate = audio.getframerate()
        data = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").reshape(-1, channels)

    torch.set_num_threads(1)
    model, utils = torch.hub.load(str(cache), "silero_vad", source="local")
    segments = []
    tracks = resample(torch.from_numpy(data.T.copy()).float() / 32768, rate, RATE)
    if channels == 2:
        tracks[0] = suppress_speaker_bleed(tracks[0], tracks[1])
    for track, source in zip(tracks, ["mic", "mac"] if channels == 2 else ["room"]):
        spans = utils[0](
            track,
            model,
            sampling_rate=RATE,
            min_silence_duration_ms=350,
            min_speech_duration_ms=160,
            max_speech_duration_s=30,
            speech_pad_ms=30,
        )
        for span in spans:
            start, end = span["start"], span["end"]
            text = transcribe(track[max(0, start - 1600) : end + 1600], args.locale)
            segments.append(
                {"source": source, "start": round(start / RATE, 3), "end": round(end / RATE, 3), "text": text}
            )
    print(json.dumps(summarize(segments, channels == 2), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
