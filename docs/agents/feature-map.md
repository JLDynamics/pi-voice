# Where to change Pi Voice

Read [the checkout rules](../../CLAUDE.md) first. Pick the row closest to the failure, run its focused tests, then verify through the client that saw the problem. Python paths below start in [src/chatbot](../../src/chatbot), test names in [tests](../../tests).

| Symptom | Start here | Focused tests and live proof |
| --- | --- | --- |
| Slow startup, model unavailable | [Router readiness](../../src/chatbot/api/openai_realtime/websocket_router.py), [Swift launcher](../../macos/Voice/Sources/Session/LocalServiceStarter.swift), [launcher defaults](../../run-openrouter.sh) | `tests/openai_realtime/test_websocket_router.py`, Swift runtime suite, isolated launch and doctor |
| Swallowed short words, wrong speaker | [Fragments](../../src/chatbot/VAD/speech_segments.py), [speaker verification](../../src/chatbot/pipeline/speaker_gate.py), [VAD](../../src/chatbot/VAD/vad_handler.py) | `test_speaker_gate.py`, `test_speculative_turns.py`, synthetic benchmark |
| Interrupted pauses or duplicate replies | [Turn diagram](../architecture/turn-taking.md), [endpoint score](../../src/chatbot/VAD/endpoint_timing.py), [pause policy](../../src/chatbot/STT/turn_timing.py), [revisions](../../src/chatbot/pipeline/speculative_turns.py) | `test_voice_pauses.py`, `test_speculative_turns.py`, benchmark and numeric trace |
| Background speech answers or disappears | [STT routing](../../src/chatbot/STT/native_stt_handler.py), [session events](../../src/chatbot/api/openai_realtime/service.py) | `test_native_stt_handler.py`, benchmark with token check |
| Thinking spoken aloud, missing tools, stale history | [Speech filter](../../src/chatbot/LLM/voice_output.py), [delivery](../../src/chatbot/LLM/response_delivery.py), [history transaction](../../src/chatbot/LLM/generation.py) | `test_responses_api_language_model.py`, backend conversation, Voice handoff for tools |
| Pace, latency or missing audio | [TTS](../../src/chatbot/TTS/base_tts_handler.py), [Swift playback](../../macos/Voice/Sources/Audio/AudioEngine.swift) | Swift runtime suite, benchmark, Voice conversation and noaudio drives |
| Pi handoff, progress, resume | [Client map](../architecture/pi-voice.md), [job state](../../pi-voice/src/work.ts), [history](../../pi-voice/src/history.ts) | `work.test.ts`, `conversation.test.ts`, real Pi handoff or memory drive |
| Event mismatch between clients | [Shared examples](../../contracts/pi-voice.json), [Swift decoder](../../macos/Voice/Sources/Session/VoiceRuntime.swift), [Pi stdio](../../pi-voice/src/child.ts) | `bash scripts/check-contracts.sh`, then add a mutation for a new wire field |

## Short verification loop

Run from the repo root. Replace the pytest selection with the relevant files above.

```bash
uv run pytest -q tests/test_voice_pauses.py tests/test_speculative_turns.py
bash macos/Voice/scripts/typecheck.sh
(cd pi-voice && npm run typecheck && npm test)
```

For spoken behavior, run the [synthetic benchmark](../../benchmarks/README.md). For client or tool changes, follow the [isolated verification recipes](../../.cursor/skills/verify-pi-voice/SKILL.md). Record the layer reached and clean up the isolated launcher even if the drive fails.

## Before sharing

Review the staged diff locally and run `python3 scripts/check_privacy.py`. Before pushing, run `python3 scripts/check_privacy.py --base origin/main` with a current base. This scans the outgoing commits, including intermediate snapshots. A later deletion leaves a sensitive file in history. Start with a clean branch from main and carry over only the intended source changes.

The check recognizes common credential formats and private artifact names. It cannot recognize arbitrary conversations in source or Markdown. Keep profiles, recordings, research notes, raw logs, evidence directories and local configuration outside Git.
