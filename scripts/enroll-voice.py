#!/usr/bin/env python3
"""Enroll the owner's voice for the speaker gate.

Records a few short samples from the microphone (or reads --wav files) and
stores their averaged CAM++ speaker embedding in ~/.config/chatbot/owner-profile.npz.
With SPEAKER_GATE=on the pipeline then drops turns whose voice does not match
the profile (see src/chatbot/pipeline/speaker_gate.py).

Optional dependencies (not repo deps; the gate degrades to off without them):
    uv pip install sherpa-onnx sounddevice

Usage:
    uv run python scripts/enroll-voice.py                  # 3 x 3 s from the mic
    uv run python scripts/enroll-voice.py --samples 4 --seconds 4
    uv run python scripts/enroll-voice.py --wav a.wav b.wav c.wav
"""

from __future__ import annotations

import argparse
import sys
import time
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from chatbot.pipeline.speaker_gate import (  # noqa: E402
    DEFAULT_MODEL,
    DEFAULT_PROFILE,
    DEFAULT_THRESHOLD,
    MODEL_URL,
    OwnerProfile,
)


def load_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as handle:
        if handle.getnchannels() != 1 or handle.getsampwidth() != 2:
            raise SystemExit(
                f"{path}: need mono 16-bit wav, got {handle.getnchannels()} ch / {handle.getsampwidth() * 8}-bit"
            )
        raw = handle.readframes(handle.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        return samples, handle.getframerate()


def record_mic(seconds: float, sample_rate: int = 16000) -> np.ndarray:
    import sounddevice as sd

    blocks: list[np.ndarray] = []
    with sd.InputStream(channels=1, dtype="float32", samplerate=sample_rate) as stream:
        deadline = time.time() + seconds
        while time.time() < deadline:
            chunk, _ = stream.read(int(0.1 * sample_rate))
            blocks.append(np.asarray(chunk, dtype=np.float32).reshape(-1))
    return np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.float32)


def build_profile(
    clips: list[tuple[Path, np.ndarray, int]],
    extractor: Any,
    threshold: float,
    model_path: Path,
) -> tuple[OwnerProfile, float | None]:
    """Average the clips' embeddings into an owner profile.

    ``spread`` is the mean pairwise cosine between clips (None for a single
    clip); low values mean the recordings disagree and the profile is mushy.
    """
    embeddings = [embed(extractor, audio, rate) for _, audio, rate in clips]
    if any(embedding is None for embedding in embeddings):
        raise RuntimeError("a clip failed to embed")
    vectors = np.asarray(embeddings)
    if len(clips) > 1:
        centroids = vectors / np.linalg.norm(vectors, axis=1, keepdims=True).clip(1e-9)
        pair_sum = float((centroids @ centroids.T).sum() - len(clips))
        spread = pair_sum / (len(clips) * (len(clips) - 1))
    else:
        spread = None
    profile = OwnerProfile(
        centroid=vectors.mean(axis=0),
        threshold=threshold,
        model=str(model_path),
        created=datetime.now(timezone.utc).timestamp(),
        samples=len(clips),
    )
    return profile, spread


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--samples", type=int, default=3, help="recordings to average into the profile")
    parser.add_argument("--seconds", type=float, default=3.0, help="length of each recording")
    parser.add_argument("--wav", nargs="+", default=[], help="use these wav files instead of the microphone")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="cosine cutoff the gate will use")
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL, help="CAM++ ONNX embedding model")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE, help="where to write the owner profile")
    args = parser.parse_args()

    if not args.model.is_file():
        print(
            f"Embedding model missing: {args.model}\nDownload it with:\n  mkdir -p {args.model.parent} && curl -SL -o {args.model} {MODEL_URL}",
            file=sys.stderr,
        )
        return 1
    try:
        import sherpa_onnx
    except ImportError:
        print("sherpa-onnx is not installed: uv pip install sherpa-onnx", file=sys.stderr)
        return 1
    if not args.wav and not _mic_present():
        return 1

    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(args.model), num_threads=1, debug=False, provider="cpu"
    )
    if not config.validate():
        print(f"Invalid embedding config for {args.model}", file=sys.stderr)
        return 1
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)

    clips = [(Path(p), *load_wav(Path(p))) for p in args.wav]
    if not clips:
        clips = []
        for index in range(args.samples):
            for countdown in (3, 2, 1):
                print(f"Sample {index + 1}/{args.samples}: speak in {countdown}...", flush=True)
                time.sleep(1)
            print(f"Sample {index + 1}/{args.samples}: speaking now ({args.seconds:.0f}s)")
            clips.append((Path(f"mic-{index + 1}"), record_mic(args.seconds), 16000))
    profile, spread = build_profile(clips, extractor, args.threshold, args.model)
    args.profile.parent.mkdir(parents=True, exist_ok=True)
    profile.save(args.profile)
    print(f"Saved {len(clips)}-sample profile ({profile.centroid.shape[0]}-dim) to {args.profile}")
    if spread is not None:
        print(
            f"Mean pairwise cosine between samples: {spread:.2f}"
            + ("  <-- low; record again in a quieter room" if spread < 0.5 else "")
        )
    print("Activate with: export SPEAKER_GATE=on   (then restart the voice backend)")
    return 0


def _mic_present() -> bool:
    try:
        import sounddevice as sd

        return len(sd.query_devices()) > 0
    except ImportError:
        print("sounddevice is not installed: uv pip install sounddevice   (or pass --wav files)", file=sys.stderr)
        return False


def embed(extractor, audio: np.ndarray, sample_rate: int) -> np.ndarray | None:
    stream = extractor.create_stream()
    stream.accept_waveform(sample_rate=int(sample_rate), waveform=np.ascontiguousarray(audio, dtype=np.float32))
    stream.input_finished()
    if not extractor.is_ready(stream):
        return None
    return np.asarray(extractor.compute(stream), dtype=np.float32)


if __name__ == "__main__":
    raise SystemExit(main())
