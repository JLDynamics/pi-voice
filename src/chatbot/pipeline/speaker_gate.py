"""Local speaker verification on Silero's active frames before turn admission.

Enrollment and verification see the same processed mic path, without pre-roll,
silence padding or an earlier revision's audio. Missing dependencies or an
unreadable profile leave the mic usable. No audio is persisted.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
import zipfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

GATE_ENV = "SPEAKER_GATE"
THRESHOLD_ENV = "SPEAKER_GATE_THRESHOLD"
MODEL_ENV = "SPEAKER_GATE_MODEL"
PROFILE_ENV = "SPEAKER_GATE_PROFILE"

DEFAULT_PROFILE = Path("~/.config/chatbot/owner-profile.npz").expanduser()
DEFAULT_MODEL = Path("~/.cache/speaker-gate/3dspeaker_campplus_sv_en_voxceleb_16k.onnx").expanduser()
MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "3dspeaker_campplus_sv_en_voxceleb_16k.onnx"
)
# Use a longer sample for early interruption than for a final short command.
MIN_VERDICT_SECONDS = 0.384
ONSET_SECONDS = 1.28
# Reserve the normal pause window for uncertain early scores. This margin
# only controls segmentation, never whether a speaker passes verification.
SPEAKER_CHANGE_MARGIN = 0.10
DEFAULT_THRESHOLD = 0.6
WINDOW_SECONDS = 2.0
MAX_WINDOWS = 4
MIN_WINDOW_RMS = 10 ** (-45 / 20)
ENROLL_MIN_SECONDS = 20.0


def gate_settings(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Parse the gate's env vars; ``enabled`` False leaves the pipeline untouched."""
    source: dict[str, str] = {**os.environ} if env is None else env
    raw = (source.get(GATE_ENV) or "").strip().lower()
    settings: dict[str, Any] = {"enabled": raw in ("on", "true", "1", "enroll")}
    if not settings["enabled"]:
        return settings
    settings["mode"] = "enroll" if raw == "enroll" else "gate"
    # The profile carries its own calibrated threshold; the env var is an
    # explicit override for calibrating without re-enrolling.
    env_threshold = (source.get(THRESHOLD_ENV) or "").strip()
    try:
        threshold = float(env_threshold) if env_threshold else None
        if threshold is not None and not 0 <= threshold <= 1:
            raise ValueError
    except ValueError:
        logger.warning("Invalid speaker gate threshold, using the profile default")
        threshold = None
    settings["threshold"] = threshold
    settings["model_path"] = Path(source.get(MODEL_ENV) or DEFAULT_MODEL)
    settings["profile_path"] = Path(source.get(PROFILE_ENV) or DEFAULT_PROFILE)
    return settings


def persist_gate_on(env_path: Path | None = None) -> None:
    """Flip SPEAKER_GATE=enroll to on once enrollment is done.

    Enroll mode is one-time setup; leaving it in the env file would make every
    future restart re-enroll instead of gating. Only touches files that already
    carry a SPEAKER_GATE line.
    """
    path = env_path or Path(os.environ.get("CHATBOT_ENV") or "~/.config/chatbot/env").expanduser()
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return
    setting = re.compile(r"""^(\s*(?:export\s+)?SPEAKER_GATE=)["']?enroll["']?(\s*(?:#.*)?)$""")
    kept = [setting.sub(r"\1on\2", line) for line in lines]
    if kept != lines:
        path.write_text("\n".join(kept) + "\n")


class GateVerdict(str, Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    SKIP = "skip"


def _valid_vector(vector: np.ndarray) -> bool:
    return vector.ndim == 1 and bool(np.isfinite(vector).all()) and float(np.linalg.norm(vector)) > 1e-9


def _unit(vector: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm > 1e-9 else vector


@dataclass
class OwnerProfile:
    """The enrolled centroid plus the settings that produced it."""

    centroid: np.ndarray
    threshold: float
    model: str
    created: float
    samples: int
    version: int = 1

    def save(self, path: Path) -> None:
        # Never expose a partial profile to a running gate.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            try:
                np.savez_compressed(
                    handle,
                    centroid=self.centroid.astype(np.float32),
                    threshold=np.float64(self.threshold),
                    model=self.model,
                    created=np.float64(self.created),
                    samples=np.int64(self.samples),
                    version=np.int64(self.version),
                )
                handle.flush()
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)

    @classmethod
    def load(cls, path: Path) -> OwnerProfile | None:
        try:
            with np.load(path) as data:
                profile = cls(
                    centroid=np.asarray(data["centroid"], dtype=np.float32),
                    threshold=float(data["threshold"]),
                    model=str(data["model"]),
                    created=float(data["created"]),
                    samples=int(data["samples"]),
                    version=int(data.get("version", 1)),
                )
                if not _valid_vector(profile.centroid) or not 0 <= profile.threshold <= 1:
                    raise ValueError("invalid speaker vector or threshold")
                return profile
        except (OSError, ValueError, KeyError, TypeError, EOFError, zipfile.BadZipFile) as exc:
            logger.warning("speaker profile %s is unreadable: %s", path, exc)
            return None


class SpeakerEmbedder:
    """Lazy CAM++ embeddings via sherpa-onnx; ``embed`` returns None on failure."""

    def __init__(self, model_path: Path, num_threads: int = 1) -> None:
        import sherpa_onnx  # optional dependency, imported lazily

        config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(model_path),
            num_threads=num_threads,
            debug=False,
            provider="cpu",
        )
        if not config.validate():
            raise RuntimeError(f"invalid speaker-embedding config for {model_path}")
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)

    @property
    def dim(self) -> int:
        return int(self._extractor.dim)

    def embed(self, samples: np.ndarray, sample_rate: int) -> np.ndarray | None:
        try:
            stream = self._extractor.create_stream()
            stream.accept_waveform(
                sample_rate=int(sample_rate), waveform=np.ascontiguousarray(samples, dtype=np.float32)
            )
            stream.input_finished()
            if not self._extractor.is_ready(stream):
                return None
            return np.asarray(self._extractor.compute(stream), dtype=np.float32)
        except Exception as exc:  # a broken model must never kill the pipeline
            logger.warning("speaker embedding failed: %s", exc)
            return None


class SpeakerGate:
    """Cosine check of one utterance against the enrolled owner centroid."""

    def __init__(
        self,
        profile_path: Path,
        threshold: float | None,
        model_path: Path,
        num_threads: int = 1,
        embedder: Any | None = None,
    ) -> None:
        self.profile_path = Path(profile_path)
        self.threshold = None if threshold is None else float(threshold)
        self.model_path = Path(model_path)
        self._num_threads = num_threads
        self._embedder = embedder
        self._profile: OwnerProfile | None = None
        self._profile_mtime: float | None = None

    def _load_profile(self) -> OwnerProfile | None:
        try:
            mtime = self.profile_path.stat().st_mtime
        except OSError:
            self._profile = None
            self._profile_mtime = None
            return None
        if self._profile is not None and self._profile_mtime == mtime:
            return self._profile
        self._profile = OwnerProfile.load(self.profile_path)
        self._profile_mtime = mtime
        return self._profile

    def _embedder_or_none(self) -> Any | None:
        if self._embedder is not None:
            return self._embedder
        try:
            if not self.model_path.is_file():
                raise FileNotFoundError(self.model_path)
            self._embedder = SpeakerEmbedder(self.model_path, self._num_threads)
        except Exception as exc:  # missing sherpa-onnx or model: degrade to off
            logger.warning("speaker gate disabled: %s", exc)
            return None
        return self._embedder

    def _windows(self, audio: np.ndarray, sample_rate: int) -> list[np.ndarray]:
        """Sample bounded windows across long speech, including both ends."""
        width = int(WINDOW_SECONDS * sample_rate)
        count = min(MAX_WINDOWS, max(1, len(audio) // width))
        if len(audio) <= MAX_WINDOWS * width:
            return list(np.array_split(audio, count))
        return [audio[i : i + width] for i in np.linspace(0, len(audio) - width, count, dtype=int)]

    def use_profile(self, profile: OwnerProfile) -> None:
        """Adopt a freshly saved profile without waiting for the mtime reload."""
        self._profile = profile
        try:
            self._profile_mtime = self.profile_path.stat().st_mtime
        except OSError:
            self._profile_mtime = None

    @property
    def cutoff(self) -> float:
        if self.threshold is not None:
            return self.threshold
        return self._profile.threshold if self._profile is not None else DEFAULT_THRESHOLD

    def verdict(self, audio: np.ndarray, sample_rate: int) -> tuple[GateVerdict, float | None, str]:
        profile = self._load_profile()
        if profile is None:
            return GateVerdict.SKIP, None, "no enrolled profile"
        seconds = len(audio) / float(sample_rate) if sample_rate else 0.0
        if seconds < MIN_VERDICT_SECONDS:
            return GateVerdict.SKIP, None, f"audio too short for a verdict ({seconds:.2f}s)"
        embedder = self._embedder_or_none()
        if embedder is None:
            return GateVerdict.SKIP, None, "embedding unavailable"
        unit_centroid = _unit(profile.centroid)
        windows = [w for w in self._windows(audio, sample_rate) if self._rms(w) >= MIN_WINDOW_RMS]
        if not windows:
            return GateVerdict.SKIP, None, "no window loud enough to judge"
        similarities: list[float] = []
        for window in windows:
            embedding = embedder.embed(window, sample_rate)
            if embedding is None or not _valid_vector(embedding) or embedding.shape != profile.centroid.shape:
                return GateVerdict.SKIP, None, "embedding failed"
            similarities.append(float(np.dot(_unit(np.asarray(embedding, dtype=np.float32)), unit_centroid)))
        cutoff = self.cutoff
        # The lower median needs a strict majority. One owner window cannot
        # authorize a long TV segment. Never lower the cutoff on repeated misses.
        cosine = sorted(similarities)[(len(similarities) - 1) // 2]
        matching = sum(value >= cutoff for value in similarities)
        verdict = GateVerdict.MATCH if cosine >= cutoff else GateVerdict.MISMATCH
        return verdict, cosine, f"{matching}/{len(similarities)} windows at cutoff {cutoff:.3f}"

    @staticmethod
    def _rms(window: np.ndarray) -> float:
        return float(np.sqrt(np.mean(np.square(window)))) if window.size else 0.0


class LiveSpeakerGate:
    """Per-VAD-thread state. Each call to finish consumes one fresh segment."""

    def __init__(
        self,
        sample_rate: int,
        profile_path: Path,
        threshold: float | None,
        model_path: Path,
        mode: str = "gate",
        embedder: Any | None = None,
        env_path: Path | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.mode = mode
        self._env_path = env_path
        self.gate = SpeakerGate(profile_path, threshold, model_path, embedder=embedder)
        # Pay the extractor's cold start on the VAD setup thread, before
        # /health reports ready, instead of stalling the first interruption.
        if mode == "enroll" or self.gate._load_profile() is not None:
            self.gate._embedder_or_none()
        self.reset()
        logger.info("speaker gate: mode=%s profile=%s", mode, profile_path)

    def reset(self) -> None:
        self.owner_verified = False
        self._enroll_audio = np.empty(0, dtype=np.float32)
        self._enroll_vectors: list[np.ndarray] = []
        self.clear_segment()

    def clear_segment(self) -> None:
        self._frames: list[np.ndarray] = []
        self._samples = 0
        self._onset: GateVerdict | None = None
        self._early_split = False

    def add_frame(self, frame: np.ndarray) -> None:
        self._frames.append(frame)
        self._samples += len(frame)

    def take_audio(self) -> np.ndarray:
        audio = np.concatenate(self._frames) if self._frames else np.empty(0, dtype=np.float32)
        self.clear_segment()
        return audio

    def prepend(self, audio: np.ndarray) -> None:
        """Restore a held fragment only if the VAD actually stitched it."""
        self._frames.insert(0, audio)
        self._samples += len(audio)
        self._onset = None
        self._early_split = False

    def allows_onset(self) -> bool:
        """Check once, before a candidate can interrupt playback or reopen a turn."""
        if self.mode == "enroll":
            return True
        if self._samples < ONSET_SECONDS * self.sample_rate:
            return False
        if self._onset is None:
            self._onset = self._check(np.concatenate(self._frames), "onset")
        return self._onset is not GateVerdict.MISMATCH

    def _check(self, audio: np.ndarray, phase: str) -> GateVerdict:
        started = time.perf_counter()
        verdict, score, reason = self.gate.verdict(audio, self.sample_rate)
        logger.info(
            "speaker gate: %s %s active=%.2fs score=%s (%s) elapsed=%.1fms",
            phase,
            verdict.value,
            len(audio) / self.sample_rate,
            f"{score:.3f}" if score is not None else "-",
            reason,
            (time.perf_counter() - started) * 1000,
        )
        if phase == "onset":
            self._early_split = (
                verdict is GateVerdict.MISMATCH
                and score is not None
                and score <= self.gate.cutoff - SPEAKER_CHANGE_MARGIN
            )
        return verdict

    @property
    def early_split(self) -> bool:
        """Only a clear mismatch justifies looking for a speaker change."""
        return self._early_split

    @property
    def checking(self) -> bool:
        return self.mode == "gate" and self._onset is None

    def finish(self) -> bool:
        self.owner_verified = False
        onset = self._onset
        audio = self.take_audio()
        if self.mode == "enroll":
            try:
                self._enroll(audio)
            except OSError as exc:
                logger.warning("speaker gate: enrollment write failed: %s", exc)
                self.mode = "gate"
            return True
        # A confirmed onset already covers most of a short command. Recheck
        # longer speech and provisional misses with all the available evidence.
        if onset is GateVerdict.MATCH and len(audio) <= WINDOW_SECONDS * self.sample_rate:
            self.owner_verified = True
            return True
        verdict = self._check(audio, "final")
        self.owner_verified = verdict is GateVerdict.MATCH
        return verdict is not GateVerdict.MISMATCH

    def _enroll(self, audio: np.ndarray) -> None:
        profile = self.collect_enrollment(audio)
        if profile is None:
            logger.info("speaker gate: enrolled %.1f/%.1fs active speech", self.enrolled_seconds, ENROLL_MIN_SECONDS)
            return
        self.gate.profile_path.parent.mkdir(parents=True, exist_ok=True)
        profile.save(self.gate.profile_path)
        self.gate.use_profile(profile)
        self.mode = "gate"
        self.reset()
        persist_gate_on(self._env_path)
        logger.info("speaker gate: enrollment complete (%.1fs active speech)", profile.samples * WINDOW_SECONDS)

    @property
    def enrolled_seconds(self) -> float:
        return len(self._enroll_vectors) * WINDOW_SECONDS + len(self._enroll_audio) / self.sample_rate

    def collect_enrollment(self, audio: np.ndarray) -> OwnerProfile | None:
        """Collect active samples in memory. Only the caller can commit the resulting profile."""
        embedder = self.gate._embedder_or_none()
        if embedder is None:
            self.mode = "gate"
            return None
        width = int(WINDOW_SECONDS * self.sample_rate)
        self._enroll_audio = np.concatenate((self._enroll_audio, audio))
        while len(self._enroll_audio) >= width:
            window = self._enroll_audio[:width]
            self._enroll_audio = self._enroll_audio[width:]
            if self.gate._rms(window) < MIN_WINDOW_RMS:
                continue
            vector = embedder.embed(window, self.sample_rate)
            if vector is None or not _valid_vector(vector):
                continue
            self._enroll_vectors.append(_unit(vector))
            if len(self._enroll_vectors) * WINDOW_SECONDS < ENROLL_MIN_SECONDS:
                continue
            vectors = np.stack(self._enroll_vectors)
            # Require a consistent group. Do not learn every voice audible
            # during enrollment, or update the profile on ordinary calls.
            cutoff = self.gate.threshold if self.gate.threshold is not None else DEFAULT_THRESHOLD
            # Two unrelated voices in equal amounts can both score 0.71
            # against their midpoint. Require agreement with actual samples
            # before trusting the mean, excluding each sample's own vote.
            votes = (vectors @ vectors.T >= cutoff).sum(axis=1) - 1
            reference = _unit(vectors.mean(axis=0))
            keep = (vectors @ reference >= cutoff) & (votes > (len(vectors) - 1) / 2)
            if not keep.all():
                self._enroll_vectors = list(vectors[keep])
                continue
            return OwnerProfile(
                centroid=reference,
                threshold=cutoff,
                model=str(self.gate.model_path),
                created=time.time(),
                samples=len(vectors),
            )
        self._enroll_audio = self._enroll_audio.copy()
        return None
