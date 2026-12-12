from collections import deque

import torch

# Merge tiny per-chunk tensors before a long monologue turns the speech
# buffer into tens of thousands of objects. Short tests stay under this.
_COMPACT_CHUNK_LIMIT = 32


def cat_speech_chunks(chunks: list[torch.Tensor]) -> torch.Tensor:
    """Concatenate VAD chunks whether they are 1-D samples or 2-D frames."""
    if not chunks:
        raise ValueError("Cannot concatenate an empty speech buffer")
    if len(chunks) == 1:
        return chunks[0]
    if chunks[0].dim() == 2:
        return torch.cat(chunks, dim=1)
    return torch.cat(chunks, dim=0)


class VADIterator:
    def __init__(
        self,
        model,
        threshold: float = 0.5,
        sampling_rate: int = 16000,
        min_silence_duration_ms: int = 300,
        speech_pad_ms: int = 30,
    ) -> None:
        """
        Mainly taken from https://github.com/snakers4/silero-vad
        Class for stream imitation

        Parameters
        ----------
        model: preloaded .jit/.onnx silero VAD model

        threshold: float (default - 0.5)
            Speech threshold. Silero VAD outputs speech probabilities for each audio chunk, probabilities ABOVE this value are considered as SPEECH.
            It is better to tune this parameter for each dataset separately, but "lazy" 0.5 is pretty good for most datasets.

        sampling_rate: int (default - 16000)
            Currently silero VAD models support 8000 and 16000 sample rates

        min_silence_duration_ms: int (default - 300 milliseconds)
            In the end of each speech chunk wait for min_silence_duration_ms before separating it

        speech_pad_ms: int (default - 30 milliseconds)
            Retain up to speech_pad_ms of audio before VAD triggers and prepend it
            to the detected speech chunk
        """

        self.model = model
        self.threshold = threshold
        self.sampling_rate = sampling_rate
        self.is_speaking = False
        self.buffer: list[torch.Tensor] = []
        self.prefix_buffer: list[torch.Tensor] = []
        # Running sample totals for ``buffer``/``prefix_buffer``. Callers poll
        # the speech-buffer duration once per audio chunk, so re-summing the
        # growing chunk list there made a long utterance cost O(n^2).
        self._buffer_samples = 0
        self._prefix_samples = 0
        self.active_speech_samples = 0
        self.last_utterance_active_speech_samples = 0
        self._pre_speech_buffer: deque[torch.Tensor] = deque()
        self._pre_speech_samples = 0

        if sampling_rate not in [8000, 16000]:
            raise ValueError("VADIterator does not support sampling rates other than [8000, 16000]")

        self.min_silence_samples = int(sampling_rate * min_silence_duration_ms / 1000)
        self.speech_pad_samples = int(sampling_rate * speech_pad_ms / 1000)
        self.reset_states()

    def reset_states(self) -> None:
        self.model.reset_states()
        self.triggered = False
        self.frame_active = False
        self.temp_end = 0
        self.current_sample = 0
        self.buffer = []
        self.prefix_buffer = []
        self._buffer_samples = 0
        self._prefix_samples = 0
        self.active_speech_samples = 0
        self.last_utterance_active_speech_samples = 0
        self.last_silence_samples = 0
        self._pre_speech_buffer.clear()
        self._pre_speech_samples = 0

    def _num_samples(self, chunk: torch.Tensor) -> int:
        return len(chunk[0]) if chunk.dim() == 2 else len(chunk)

    def _trim_pre_speech_buffer(self) -> None:
        while (
            self.speech_pad_samples > 0
            and self._pre_speech_buffer
            and self._pre_speech_samples > self.speech_pad_samples
        ):
            first = self._pre_speech_buffer[0]
            first_samples = self._num_samples(first)
            excess = self._pre_speech_samples - self.speech_pad_samples

            if excess >= first_samples:
                self._pre_speech_buffer.popleft()
                self._pre_speech_samples -= first_samples
                continue

            if first.dim() == 2:
                self._pre_speech_buffer[0] = first[:, excess:]
            else:
                self._pre_speech_buffer[0] = first[excess:]
            self._pre_speech_samples -= excess

    def _remember_pre_speech(self, chunk: torch.Tensor) -> None:
        if self.speech_pad_samples <= 0:
            self._pre_speech_buffer.clear()
            self._pre_speech_samples = 0
            return

        self._pre_speech_buffer.append(chunk)
        self._pre_speech_samples += self._num_samples(chunk)
        self._trim_pre_speech_buffer()

    def _speech_buffer(self) -> list[torch.Tensor]:
        if not self.prefix_buffer:
            return list(self.buffer)
        return [*self.prefix_buffer, *self.buffer]

    def speech_buffer(self) -> list[torch.Tensor]:
        return self._speech_buffer()

    def compact_if_needed(self, limit: int = _COMPACT_CHUNK_LIMIT) -> None:
        """Collapse many small chunks so later cats stay O(1)."""
        if len(self.buffer) >= limit:
            self.buffer = [cat_speech_chunks(self.buffer)]
        if len(self.prefix_buffer) >= limit:
            self.prefix_buffer = [cat_speech_chunks(self.prefix_buffer)]

    def speech_buffer_samples(self) -> int:
        """Total samples ``speech_buffer()`` would return, without building it."""
        return self._prefix_samples + self._buffer_samples

    def buffer_samples(self) -> int:
        """Total samples held in ``buffer`` (excluding the pre-speech prefix)."""
        return self._buffer_samples

    @torch.no_grad()
    def __call__(self, x: torch.Tensor, *, max_silence_ms: int | None = None) -> list[torch.Tensor] | None:
        """
        x: torch.Tensor
            audio chunk (see examples in repo)

        return_seconds: bool (default - False)
            whether return timestamps in seconds (default - samples)
        """

        if not torch.is_tensor(x):
            try:
                x = torch.Tensor(x)
            except Exception:
                raise TypeError("Audio cannot be casted to tensor. Cast it manually")

        window_size_samples = len(x[0]) if x.dim() == 2 else len(x)
        self.current_sample += window_size_samples

        speech_prob = self.model(x, self.sampling_rate).item()

        self.frame_active = speech_prob >= (self.threshold - 0.15 if self.triggered else self.threshold)
        if self.frame_active and not self.triggered:
            self.triggered = True
            self.prefix_buffer = list(self._pre_speech_buffer)
            self._prefix_samples = sum(self._num_samples(chunk) for chunk in self.prefix_buffer)
            self._pre_speech_buffer.clear()
            self._pre_speech_samples = 0
            self.buffer.append(x)
            self._buffer_samples = window_size_samples
            self.active_speech_samples = window_size_samples
            self.last_utterance_active_speech_samples = 0
            return None

        if not self.triggered:
            self._remember_pre_speech(x)
            return None

        if self.triggered:
            self.buffer.append(x)
            self._buffer_samples += window_size_samples
            self.compact_if_needed()
            if self.frame_active:
                self.active_speech_samples += window_size_samples
                if self.temp_end:
                    self.temp_end = 0
                    return None

            if not self.frame_active:
                if not self.temp_end:
                    self.temp_end = self.current_sample
                silence = self.min_silence_samples
                if max_silence_ms is not None:
                    silence = min(silence, self.sampling_rate * max_silence_ms // 1000)
                if self.current_sample - self.temp_end < silence:
                    return None
                self.last_silence_samples = silence

                # End of speech: keep the final low-confidence chunks that were
                # observed before VAD decided the utterance was done.
                self.temp_end = 0
                self.triggered = False
                spoken_utterance = self.speech_buffer()
                self.last_utterance_active_speech_samples = self.active_speech_samples
                self.active_speech_samples = 0
                self.buffer = []
                self.prefix_buffer = []
                self._buffer_samples = 0
                self._prefix_samples = 0
                return spoken_utterance

        return None
