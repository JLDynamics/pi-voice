import runpy
from pathlib import Path

import torch


def test_offline_echo_filter_preserves_independent_speech_and_source():
    analyzer = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/analyze-conversation.py"))
    rate = analyzer["RATE"]
    rng = torch.Generator().manual_seed(17)
    mac = torch.randn(rate, generator=rng)
    delay = rate // 20
    mic = torch.zeros_like(mac)
    mic[delay:] = 0.2 * mac[:-delay]
    mic[rate // 2 : rate * 3 // 4] = torch.randn(rate // 4, generator=rng) * 0.2
    mic[rate * 3 // 4 :] += torch.randn(rate // 4, generator=rng)
    original = mic.clone()
    filtered = analyzer["suppress_speaker_bleed"](mic, mac)
    assert not filtered[: rate // 2].any()
    assert torch.equal(filtered[rate // 2 :], original[rate // 2 :])
    assert torch.equal(mic, original)
