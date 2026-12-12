# Synthetic voice benchmark

From the repo root on macOS, install the [development dependencies](../README.md), configure a working model and build Voice after Swift changes. The benchmark needs the Samantha and Daniel system voices, native English STT, the speaker model and Siri TTS. It calls the configured model and may incur usage charges.

```bash
bash macos/Voice/scripts/build.sh
uv run python .cursor/skills/verify-pi-voice/scripts/benchmark.py --repeat 2
```

The [runner](../.cursor/skills/verify-pi-voice/scripts/benchmark.py) starts its own isolated backend, enrolls a synthetic owner in a disposable profile and sends paced PCM over a real WebSocket. It never opens the mic. An optional `--model` overrides the model for this run only.

1. The owner pauses for four seconds before finishing a question. Expect one listening cue, a single combined transcript and one answer with audio. The runner checks for common spoken planning patterns.
2. A different speaker says a phrase. Expect silence until the owner asks for recall, then a matching readback and no additional model tokens.
3. Three fixed sentences measure the speaking rate from returned PCM. `--repeat` repeats only this batch.

The runner prints its private temporary directory. The numeric summary lives under the run's evidence directory in benchmark.json. Launch time measures launcher invocation to observed readiness. First audio measures the end of the synthesized input clip to the first non-silent WebSocket audio block. Cue time starts at the beginning of the inserted silence. The rate is words per minute across all three sentences.

Compare repeated runs with the same model, voices, settings and cache conditions. Treat a single run as a behavior check. Device playback, room noise, Pi startup and human perception need a separate live check. Keep raw evidence local. See the [timing trace](../docs/architecture/turn-taking.md) to locate a delay.
