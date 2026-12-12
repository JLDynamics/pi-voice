# Backend architecture (`src/chatbot`)

See the [feature map](../agents/feature-map.md) for focused tests and the [turn diagram](turn-taking.md) for timing and cancellation.

## The pipeline is threads plus queues, not async

`s2s_pipeline.py` builds one `PipelineUnit`: six handler objects wired in a line by `queue.Queue`, each running `BaseHandler.run()` on its own thread under `ThreadManager`.

```
mic (Swift) → recv_audio → VADHandler → spoken_prompt → NativeSTTHandler → stt_output
  → TranscriptionNotifier → text_prompt → ResponsesApiModelHandler → lm_response
  → LMOutputProcessor → lm_processed → SiriTTSHandler → send_audio → speakers (Swift)
```

## Speech and turn boundaries

`VAD/speech_segments.py` joins short fragments and keeps their speaker evidence. `VAD/endpoint_timing.py` records Smart Turn scores by revision. `STT/turn_timing.py` computes a pause plan from those scores, recognition and measured gaps. The handlers own the queues and session resets.

With `SPEAKER_GATE=on`, VADHandler runs `LiveSpeakerGate` (`pipeline/speaker_gate.py`) on Silero-active frames. It checks the current fragment before opening a speculative revision, sending a speech onset, or concatenating the previous audio for STT. This ordering prevents a rejected speaker from cancelling playback and prevents the owner’s old audio from admitting the next speaker. A positive onset can interrupt after 1.28 seconds of active speech. Longer turns get a final majority check. When a final rejection follows an accepted onset, the server closes the speech pair and sends `turn_ignored` so Voice returns to listening. Enrollment uses the same frames, resets partial enrollment on session end and stores only the profile. See the README for limitations and settings.

When the first speaker score is at least 0.10 below the configured cutoff, VAD can end that fragment after 192 ms of silence. This gives a new speaker a fresh identity check when a TV voice stops just before the owner starts. The normal silence window still applies to uncertain scores. The final check and majority threshold apply to both fragments. STT uses the actual endpoint silence setting for that segment.

With `VOICE_BACKGROUND=on`, a final speaker mismatch can queue a bounded `VADAudio(background=True)` containing only the new segment. Native STT writes to the connection's private `BackgroundCaptions` buffer and returns without notifying the conversation. An explicit spoken recall question with a positive match can route a quoted excerpt through `speak_text`, bypassing model and tool execution. Unregister closes the buffer, including for late STT results.

`LLM/generation.py` owns the release check, token accounting and transactional history writes. `LLM/response_delivery.py` consumes streamed events and handles server tool rounds. The model handler owns provider lifecycle, timeouts and retries.

For audio turns, `LLM/voice_output.py` filters both the streamed speech and the completed assistant message before history write-back. It removes tagged reasoning and checks for recognizable planning at the start of a reply. A rejected opening can trigger one direct-answer retry before any text or tool call is released. Text-only turns bypass this filter. On local oMLX voice calls, the system prompt keeps the date and only time-related user messages receive a local clock stamp. This keeps the conversation prefix cacheable and avoids unsolicited remarks about the hour.

For local oMLX voice calls, `LLM/voice_recall.py` matches English recall questions against dated user statements and Pi results in the startup pack. It quotes up to four relevant lines alongside the live question, with a 400-character limit per excerpt. A completed verbatim repeat request can be omitted for that turn. The stored conversation stays intact. If the speech filter rejects planning, the retry adds a system reminder and keeps the actual question as the final user turn.

The normal endpoint waits for 800 ms of silence before Smart Turn scores it. VAD estimates within-turn gaps on the audio clock from the previous speech end to the next active frame. Only a reopened turn with two verified segments contributes to the session’s last 24 samples. Native English STT uses the 85th percentile with three initial estimates, disfluencies, revisions and the acoustic score to predict a pause. A lone filled pause completes the transcription with empty text. The normal empty-turn path returns the client to listening.

For verified speech, the model can start drafting during the final 650 ms of the pause. Clear questions take this path immediately with a minimum listening window of 1.4 seconds from the end of speech. `SpeculativeTurnTracker` keeps that revision open until the model releases its first spoken text or tool call. After 96 ms of active speech, pending speaker verification can defer release for up to 2.25 seconds. A match can reopen the turn and discard the draft. A mismatch wakes the waiting worker without changing the revision. The same check covers direct background readback. Once output starts, normal barge-in rules apply.

The Mac client opts into `listening_cues` in `session.update` when echo suppression or headphones are available. Siri caches a low-volume “hmm” during warmup. During a verified, unfinished English turn with at least ten seconds of speech and 1.35 seconds of wait time left, STT can request that clip. The realtime service checks that the revision is still waiting, drops requests older than 250 ms and limits delivery to once per turn with a 45-second cooldown. The `input_audio_buffer.listening` event carries base64 PCM16 at 24 kHz. It bypasses response admission, chat history and mic muting. The client skips playback during speech, mute or an active reply.

The TTS timing log starts after endpoint detection and reports only the first audio block for each stop timestamp. For end-to-end latency, pace input audio in real time and measure from the end of the spoken sample to the first audio delta.

## Stage interfaces and setup

To add or change a stage, subclass `BaseHandler` (`baseHandler.py`): implement `setup()` and `process(item) -> Iterator[out]`. The base loop handles the `SESSION_END` soft reset, the `PIPELINE_END` sentinel, stale-input dropping, and timing. Handlers are constructed with `defer_setup=True` so models load on handler threads while `RealtimeServer` binds HTTP first — `/health` must answer before the pipeline is ready.

Backends are registered, not hardcoded: `backend_registry.py` maps `native-stt` / `responses-api` / `siri` to a config dataclass plus a factory. Each has exactly one implementation today, but new STT/TTS goes through `BackendSpec`, and `--stt` / `--tts` select it (`--llm_backend` is parsed but ignored; `s2s_pipeline.py` hardcodes `responses-api`, and a new backend also needs its name in `choices` in `arguments_classes/module_arguments.py`). Arg dataclasses live in `arguments_classes/` and are parsed by `HfArgumentParser`. `run-openrouter.sh` is the real launcher and holds the tuning defaults as env vars (`MODEL`, `VAD_*`, `STT_LOCALE`, `REASONING_EFFORT`, `SIRI_VOICE`, `SIRI_TTS_BIN`, …); it sources `~/.config/chatbot/env` (an `OPENROUTER_API_KEY` already in the shell wins) and requires that key only when `LLM_BASE_URL` points at OpenRouter (a non-OpenRouter endpoint, e.g. a local magpie gateway, runs keyless), prefers `.venv/bin/chatbot`, refuses a busy port, builds `SpeechHelper` (`macos/SpeechHelper/scripts/build.sh`) if missing, and is supervised by `run-browser.sh`.

Messages between stages are mostly typed Pydantic models in `pipeline/messages.py` (`VADAudio`, `Transcription`, `LLMResponseChunk`, …), but VAD input is `bytes` or `(bytes, RuntimeConfig)` (`handler_types.py` `VADIn`), and TTS output is raw audio bytes/array or `AudioOutput`. `pipeline/events.py` holds internal `text_output` events that `RealtimeService` translates to Realtime wire events; custom wire events (`response.speak`, `input_audio_buffer.turn_admitted`) live in `service.py`.

## Cancellation and turn-taking (the subtle part)

Most bugs in this repo live here. Four cooperating mechanisms:

- **`CancelScope`** (`pipeline/cancel_scope.py`) — a monotonic generation counter. A barge-in bumps the generation; handler threads compare their captured generation via `is_stale()` and drop work. No locks: single writer (the asyncio router thread), many readers, GIL-atomic ints.
- **`SpeculativeTurnTracker`** (`pipeline/speculative_turns.py`) — turns carry `(turn_id, revision)`. A turn can be reopened when the user pauses and keeps talking; stale revisions are discarded rather than answered twice.
- **`TurnAdmission`** (`pipeline/turn_admission.py`) — the only interruption authority. Barge-in fires first at VAD onset (`AudioHandler.on_speech_started`) when a response is in flight and `SpeechStartedEvent.interrupt_response` is True (requiring sustained speech ≥ `min_speech_ms`, or ≥200 ms for a short final segment in `vad_handler.py`); that hands `TurnAdmission(interrupt_output=True)` to the interrupter. Onsets below that bar cancel nothing at onset, but every non-empty transcript admission (`service.py` `_admit_turn`) also retires in-flight output. Client `response.cancel` is a separate path in `websocket_router.py`. End of turn is Silero silence plus Smart Turn (`VAD/smart_turn.py`); the old word-level transcript gate is gone.
- **`PipelineTurnInterrupter`** (`api/openai_realtime/turn_interruption.py`) — flushes queues on barge-in via `flush_turn_queues`, preserving `SESSION_END` and audio sentinels; the client `response.cancel` handler in `websocket_router.py` calls the same `flush_turn_queues` (`queue_flush.py`), so both paths share one flush order.

`should_listen` is set for the whole session: this is full duplex. Echo is handled by client-side AEC plus Silero VAD, not by muting the mic.

## Realtime service layer

`api/openai_realtime/` emulates the OpenAI Realtime API over a local WebSocket so the Swift client can use a standard protocol.

- `websocket_router.py` — the FastAPI/uvicorn app, session claim/release, audio batching, and the `SESSION_END` drain contract: at 10s of waiting for `SESSION_END` to propagate back, only a warning is logged; the unit stays unclaimable until `SESSION_END` drains. A reconnect before 180s force-releases it (that attempt is rejected in `_claim_unit`, while unblocking the drain so a retry succeeds). At 180s it is quarantined (the session is unregistered and the unit remains unclaimable until the chain drains, possibly forever). A quarantine is logged as an error (`quarantining unit until the handler chain drains`) in the server log (`/tmp/chatbot-server.log` under `run-browser.sh`, overridable with `SERVER_LOG`). One client at a time: a second WebSocket connection is rejected with `session_limit_reached` (1008); connecting while models are still loading returns `server_starting` (1013). A failed setup thread reports `status=failed` and `ready=false` on health checks, and `server_setup_failed` (1011) on the socket. Only a fresh launch can recover. Endpoints are `/health`, `/v1/realtime`, and `/v1/usage`.
- `service.py` — `RealtimeService` owns per-session state: `Chat` history, `RuntimeConfig`, transcript admission, and the event handlers under `handlers/`. Custom protocol extensions include `response.speak` and `input_audio_buffer.turn_admitted`.
- `runtime_config.py` — `thinker` defaults from env `VOICE_THINKER` (`luna` or `pi`), overridable per session via `session.update` `thinker`. Under `pi`, no model turn is enqueued and `response.create` is rejected; the client sends `response.speak` with text to voice instead. No current client uses `pi`: Voice.app and pi-voice force `luna`; Pi results return as `[PI] …` user items that Luna speaks.

## Server-side tools

`LLM/server_tools.py` runs the model's own research *inside* one response, on the server, rather than round-tripping through the client (that was measurably slower). `bash` is the only server tool. `curl_bash.py` screens the command first (curl plus text filters, literal URLs must be public, destructive words refused), then runs it under a macOS `sandbox-exec` profile: the kernel denies file writes outside the temp directories and connections to localhost, and without `sandbox-exec` nothing runs. The screen alone is not a boundary (`python3 -c`, `curl -o` and `$(...)` pass it), and private LAN addresses reached through a `curl -L` redirect are not blocked. No client-side tools remain: `screenshot` was removed. Screen questions and computer use go through `spawn_thinking`; Pi captures the frontmost window with `screencapture` and drives the UI with its own tools. The voice session never receives the image.

The FastAPI sidecar on `:7860` that used to serve `web_search`, `read_page`, `search_chat_history`, `remember` and `forget` — and the Chrome page bridge extension with it — was removed. Pi owns web reading and memory. Do not reintroduce a second local service for them.

## Staleness contract (`build_info.py`)

Reuse and restart happen only via `run-browser.sh --reuse-running` (which Voice.app runs); plain `run-browser.sh` refuses a busy port. The service fingerprints the sources it loaded at startup and reports on `/health` whether disk has since changed. Under `--reuse-running` the launcher can restart a stale service from this checkout. It refuses foreign, unknown, hung or unrelated listeners. Stop if a probe reports `foreign`. `scripts/service_state.py` classifies this from one health probe. If you change what counts as "the code", update `BACKEND_SOURCES`.
