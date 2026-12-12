# pi-voice

A Mac-first live voice assistant that runs its ears and voice locally, while a Responses API model handles the conversation. You talk to Pi in the terminal; Voice.app is the microphone and the speakers.

`microphone → on-device macOS speech-to-text → Responses API → Siri text-to-speech → speakers`

Voice.app has no window. It runs as a background audio bridge and talks to Pi over stdio; the SwiftUI panel was removed once Pi became the only way in.

It keeps realtime WebSocket turn-taking and interruption/cancellation. Under Pi, Agent has no bash; research, memory, and web reading go to Pi via `spawn_thinking`.

Audio modes are set via the `voice.audioMode` UserDefaults key (default `automatic`, configured via `defaults write dev.jldynamics.Voice voice.audioMode <mode>`). In `automatic` mode, Apple's voice processing handles echo cancellation, with Silero VAD detecting interruptions. The first assistant reply suppresses mic capture while playing and for a short tail because an echoed greeting can otherwise become the user's next turn; later replies allow interruptions. If voice processing cannot start, the app falls back to compatibility mode, which suppresses microphone capture during playback. `headphones` mode keeps capture open without echo cancellation.

## Requirements

- Apple Silicon Mac, macOS 26 or newer (the on-device speech engine)
- Python 3.10 or newer
- [uv](https://docs.astral.sh/uv/)
- An OpenRouter key
- The [siri-tts](https://github.com/maximilianromer/siri-tts-cli) binary installed at `~/.local/bin/siri-tts` (or specified via `SIRI_TTS_BIN`)
- For `/voice`: Pi 1.1 or later 1.x with `pi-voice/` loaded as an extension (`package.json` `pi.extensions`), running Node ≥22.18

## Install and run

```bash
uv sync
./set-keys.sh
./run-browser.sh
```

`uv sync` installs the app and its dependencies.

```bash
./macos/Voice/scripts/build.sh
```

That produces `macos/Voice/build/Voice.app`, which the pi-voice extension launches for you — there is nothing to open by hand (opened by hand with no stdin pipe it sees EOF and quits). `run-browser.sh` starts the realtime backend (`:8766`). When the extension launches Voice, it starts that backend if needed, and replaces one that is not running this checkout's current code (stale, foreign, unknown, or hung).

The default model path is `anthropic/claude-haiku-5.5` through OpenRouter. Speech-to-text runs **on this Mac** through Apple's on-device engine, so there is no key, no metering, and nothing that expires: a turn transcribes punctuated in ~170ms, including the helper process launch, and a live 33s turn with four pauses took 370ms. It covers 45 locales; `STT_LOCALE` picks one, because the engine has no auto-detect. `macos/SpeechHelper/build/speech-helper --locales` lists what this Mac supports and which models are already installed, and a locale's model downloads itself the first time the backend starts with it. It transcribes fillers literally and does not know proper nouns it has no context for, which a hosted service tidied.

Text-to-speech uses **Apple's Siri voices** (`en-US-F` by default) through
[siri-tts](https://github.com/maximilianromer/siri-tts-cli), which reaches the neural voices Apple
publishes to no API: `AVSpeechSynthesisVoice` never lists them and `say -v` ignores their names.
Measured against the Kokoro backend it replaced, on the same sentence, it is 84ms to first audio
versus 208ms. That binary dlopens private frameworks, so a macOS update can break it; there is no
fallback backend. Siri is the only voice, so until that is fixed the app has no voice at all.

This build does not speak Chinese. There is no Chinese Siri voice installed (only en-US/en-GB). Chinese STT locales exist (`STT_LOCALE=zh-CN`), but Han characters in a reply reach the English Siri voice as written.

## Configuration

The launch scripts read secrets from `~/.config/chatbot/env` (or `CHATBOT_ENV`), written with owner-only permissions by `set-keys.sh`. Only `OPENROUTER_API_KEY` from the environment overrides saved values; other variables in that file override the environment.

| Setting | Default | Purpose |
| --- | --- | --- |
| `STT_LOCALE` | `en-US` | Transcription locale, e.g. `en-GB`, `en-AU`, `ja-JP`, `fr-FR`. The engine has no auto-detect, so this fixes the spoken language |
| `TTS` | `siri` | TTS backend: `siri` (Apple's Siri voices, the only voice) |
| `SIRI_VOICE` | `en-US-F` | Siri voice name; `siri-tts voices --available` lists what this Mac has installed |
| `SIRI_RATE` | `0.84` for Nora, otherwise `1.0` | Speech speed multiplier from 0.65 to 1.35. Set to 1.0 for native speed. Slower Nora adds a short pause between separately streamed phrases. |
| `SIRI_TTS_BIN` | `~/.local/bin/siri-tts` | Path to the siri-tts binary |
| `MODEL` | `anthropic/claude-haiku-5.5` | OpenRouter Responses API model ID |
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` | OpenAI-compatible Responses API base URL. Point it at a local gateway (e.g. magpie, `http://127.0.0.1:3425/v1`) to serve `MODEL` from a local model; a non-OpenRouter endpoint runs without an API key |
| `PORT` | `8766` | Realtime backend port for a manual `./run-browser.sh`; Voice.app always connects to 8766 unless `voice.wsUrl` is set |
| `VAD_MIN_SILENCE_MS` | `800` | Silence (ms) before a spoken turn is considered finished. Higher keeps pauses inside one turn instead of splitting it; lower answers faster after you truly stop |
| `VOICE_LISTENING_CUES` | `on` | Set to `off` for silent listening during thinking pauses. |
| `VOICE_THINKING_PAUSE_MS` | `5500` | Upper limit on the predicted English pause in milliseconds, including initial silence and transcription. Set to 0 to disable adaptive timing. Maximum 8000. |
| `VOICE_BACKGROUND` | `off` | Set to `on` with speaker verification to enable temporary on-device captions of unmatched speech. |
| `VAD_THRESH` | `0.6` | VAD confidence threshold; higher = fewer false voice triggers |
| `VAD_MIN_SPEECH_MS` | `384` | Sustained speech (ms) before a user turn / barge-in is confirmed. Raise to soften barge-in (so brief noises or the assistant's own echo don't cut a reply) |
| `VAD_SPEECH_PAD_MS` | `500` | Audio padding (ms) prepended to detected speech |
| `VAD_SHORT_SEGMENT_MERGE_MS` | `0` | Stitching window (ms) for adjacent sub-threshold speech fragments |
| `CHAT_SIZE` | `100` | Maximum message history retained in the conversation |
| `VOICE_REPLAY_KB` | `6` | Recent history text in KB sent when Pi starts a call. Set this in Pi's environment. The full log stays on disk. |
| `BATCH_SENTENCES` | `3` | Sentence batch size for streaming TTS synthesis |
| `REASONING_EFFORT` | `low` | OpenRouter reasoning effort (`none`, `minimal`, `low`, `medium`, `high`) |
| `VOICE_BIN` | `macos/Voice/build/Voice.app/Contents/MacOS/Voice` | Path to the Voice binary launched by pi-voice |
| `PROMPT` | `You are an AI conversation partner: perceptive, relaxed, warm, and quietly playful. You enjoy exploring ideas and have something thoughtful to contribute. Speak with the ease of someone comfortable in the conversation.` | Default session persona inserted into the server-built prompt; Voice.app sends its own, so this applies only to clients that don't |

### Research

During `/voice`, Pi stays in its ordinary terminal transcript. Your words appear there, and Luna's reply grows in one chat entry as she speaks. Pi's tool calls and answer start folded in place; click either entry to open its full text and click again to close it. The folded Pi answer shows whether Pi is still writing or has finished. `/voice stop` ends the call. Text submitted in Pi's composer during voice goes to Luna.

The voice transcript keeps one visible entry per user utterance and one per Luna utterance. Your entry is placed as soon as a transcript arrives, before Luna's streaming reply; later recognition revisions update that same line. Hidden final records save completed text for session replay without adding extra lines. Voice.app sends stable IDs so an interrupted reply cannot finish a later line by mistake. The current on-device speech engine recognizes a completed audio segment, so your words appear as each segment is recognized; it does not supply word-by-word guesses while a segment is still being spoken.

Pi's normal terminal settings apply. Pi's bundled renderer (reviewed for Pi 0.87.1 and 1.1.0) needs the scoped repair in `scripts/patch-pi-native-fold.mjs <pi-coding-agent package dir>` for per-entry folding during voice. For the managed install that directory is `~/.pi/agent/install/releases/<version>/node_modules/@earendil-works/pi-coding-agent`. The script verifies the exact bundle, saves a backup, supports `--check` (dry run) and `--restore`, does nothing on an already-patched bundle, and refuses any unreviewed version without changing it. An existing Pi process must be restarted after applying it.

Under Pi, Voice.app publishes three tools: `spawn_thinking`, `check_thinking`, and `stop_thinking`. Agent has no bash tool in that configuration. Casual chat stays with Agent. Files, the shell, research, PDFs, code changes, what is on screen, and computer use (click, type, forms, navigation) go to the open Pi session through `spawn_thinking`. Pi captures the frontmost window with `screencapture` and uses its own computer-use tools. The terminal that launches Pi may need Screen Recording and Accessibility permission. `spawn_thinking` takes an optional `effort` (`off`/`minimal`/`low`/`medium`/`high`): how hard Pi thinks on that job. Omitted means `off`, the fast path a waiting caller wants; the voice model spends `high` only when you ask it to think hard. A second call while Pi is busy redirects that task; the latest brief wins. `check_thinking` is the read-only coordination verb: it answers "how is it going" or "what has it found so far" from Pi's live session (phase, elapsed time, the tools still running, and the start of Pi's answer) without steering, aborting, or settling anything. Progress is pushed as silent `[STATUS]` context — on every tool transition, not only on a timer — and is never spoken. The answer arrives as `[FINAL]` and Agent speaks that. Agent does not poll. `stop_thinking` cancels the current job and leaves the call up. `/voice stop` ends the call.

**One job at a time.** Jobs run in the single Pi session: a new brief steers the running one rather than starting a second job, and `check_thinking` answers from Pi's own session. The extension used to hand jobs to a `@earendil-works/pi-durable` worker host that ran N jobs in parallel; that path was removed because it carried a second copy of the agent loop, a second model and tool configuration, and a second place for state to live. `VOICE_WORKERS` remains only as a compatibility variable: `single`/`steer`/`pi`/`off` all describe the behaviour now, and nothing reads it to change what happens.

Voice and Pi share one conversation log per thread (`~/.config/pi-voice/history-<id>.sqlite`). The folder you start in only chooses which thread opens; `/voice resume` lists threads by id. Starting `/voice` rebuilds a dated background pack (`Latest` and `Previous`) and warns that it may be stale. Each `spawn_thinking` brief includes that pack, and the full Pi answer is stored in the log, not only the short excerpt Agent speaks. Stopping `/voice` saves any leftover transcript into the same log.

To try this branch: check it out, build Voice (`bash macos/Voice/scripts/build.sh`), start Pi from this worktree with `pi-voice/` loaded, and run `/voice`. Say something you can answer from the conversation (Agent should answer), then ask it to read a file, look something up, or say what is on your screen (it should call `spawn_thinking` and stay mostly quiet until a status or final update). Asking it to click or type is the same handoff. Say "stop" to cancel the job without ending voice, or `/voice stop` to hang up. Start `/voice` again and the earlier exchange should come back as dated background, not as a new question. A muted mic drops a new handoff (`dropped`) and does not start Pi.

The server-side `bash` research tool still exists for clients that publish it (e.g. `scripts/verify-voice.py --research`) and runs under a macOS `sandbox-exec` profile: file writes only in temp dirs and no connections to this Mac (localhost). Literal private-network URLs are refused, but a `curl -L` redirect to one is not. No client-side tools remain.

## Speaker gate (experimental)

Use `/voice enroll` in Pi to set up a local voice profile. The gate is off by default. It uses Silero to find speech and CAM++ via sherpa-onnx to check who spoke. Only the speaker profile is saved by the gate.

One-time setup (optional extras, not repo dependencies):

```bash
uv pip install sherpa-onnx
mkdir -p ~/.cache/speaker-gate && curl -SL -o ~/.cache/speaker-gate/3dspeaker_campplus_sv_en_voxceleb_16k.onnx \
  https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_campplus_sv_en_voxceleb_16k.onnx
```

**Record in Pi Voice Setup**

1. End your call with `/voice stop`. Run `/voice enroll` in Pi, or open **Pi Voice Setup.app** under `pi-voice/build`. The standard Voice build produces both apps.
2. Turn off the TV and click **Start recording**. Allow microphone access if prompted. Wait for **Recording** and read the passage at your usual pace and distance.
3. The mic stops after 20 seconds of consistent speech. Repeat a paragraph if the progress bar needs more speech. Click **Save voice profile** to replace the old profile and enable filtering for your next `/voice` call. Closing before saving or choosing **Discard and retry** leaves the previous profile alone.

The setup tool uses the same processed microphone path as a call. It writes only a speaker profile, keeps audio in memory, and sends no speech to a chat model. The older `scripts/enroll-voice-gui.py` command opens the same setup tool.

**Alternate enrollment during a call** automatically saves when enough speech is collected. Start with port 8766 free and run this from the project in a separate terminal.

```bash
SPEAKER_GATE=enroll ./run-browser.sh
```

Start `/voice` in Pi and speak naturally at your usual distance. Keep the TV off and other people quiet until the log says `enrollment complete`. Allow roughly 30–60 seconds. The assistant answers normally while enrolling. Check progress and subsequent decisions with this command in another terminal.

```bash
tail -f /tmp/chatbot-server.log | grep --line-buffered 'speaker gate:'
```

The gate waits for ten consistent two-second samples of active speech in the same call. Pauses and repeated audio from earlier revisions do not count. A successful enrollment replaces `~/.config/chatbot/owner-profile.npz` and enables filtering immediately. After `/voice stop`, use Ctrl+C in the launcher terminal. With `SPEAKER_GATE=on` saved, future calls start normally. You can also put `export SPEAKER_GATE=enroll` in the config once. Successful enrollment switches that line to `on`.

**Re-enroll profiles made before this change.** Older profiles can include silence and duplicate audio. Use the same mic and distance as you will during calls. The optional raw-mic CLI (`scripts/enroll-voice.py`, requires `sounddevice` for capture) bypasses the Mac's live echo cancellation and can yield different scores.

The first speaker check waits for 1.28 seconds of active speech before allowing an interruption. Brief commands wait for the end of speech. Longer segments require a strict majority of up to four sampled windows. A rejected voice won't start a turn on its own. If the owner starts a turn and another voice takes over, the early interruption can already have happened. The gate cannot separate simultaneous voices or detect a recording of the owner. Loud overlap may cause missed turns.

The default cosine cutoff for new profiles is 0.60. Compare logged owner and background scores in your room before using `SPEAKER_GATE_THRESHOLD` to override it. Lower values accept more speech from everyone. `SPEAKER_GATE_MODEL` and `SPEAKER_GATE_PROFILE` override the file paths. Missing profiles, unavailable embeddings, very quiet segments and fragments under 384 ms pass through unverified. This feature is unsuitable for authentication.

### Pauses and background speech

In English, Pi estimates when you’ll continue from your phrasing, restarts and the sound of your voice. With speaker verification on, it learns the length of your pauses as you talk. Only the last 24 verified pauses from the current call count. A lone “um” gets no reply. An unfinished thought such as “I was going to…” gets up to 5.5 seconds by default. A clear question or “that’s all” signals you’re ready for a reply.

After ten seconds of verified English speech, you might hear a soft “hmm” during a pause in an unfinished thought. Keep talking when you’re ready. The sound means Pi is listening. It leaves your turn open and stays out of the conversation history. It plays at most once per turn, at least 45 seconds apart, with headphones or Mac voice processing enabled.

Pi can start drafting while it listens. If speech resumes, the answer waits briefly for speaker verification. Your continuation replaces the draft. A rejected background voice lets the answer through. Adjust `VOICE_THINKING_PAUSE_MS` in `~/.config/chatbot/env` for the next call. Speaker verification and generating the answer can take additional time.

To enable background captions, put `export VOICE_BACKGROUND=on` in the same file and start a new call with your enrolled voice. Let others know when transcription is active. Ask aloud “What did you hear in the background?” or “What did the people in the video say?” Pi reads a short excerpt after your voice matches. It cannot tell a person in the room from a video, and the Mac's echo cancellation can suppress computer audio before it reaches Pi.

The local speech recognizer processes rejected speech separately. It can keep up to 12 captions in memory for the current connection. Readback uses up to 65 words from the latest three captions within the last three minutes. Continuous speech uses up to the last 30 seconds per segment. Busy periods can drop captions. Captions cannot run tools or start replies. Unrequested captions stay out of chat history and model requests. A requested readback is an ordinary spoken reply and may appear in logs, Pi history and later replay. Set `export VOICE_BACKGROUND=off` to disable the feature.

To run the synthetic speaker regression on macOS, use the following command. It starts and cleans up an isolated backend, uses a disposable profile and checks real WebSocket events without opening the mic. The backend still uses the configured model endpoint on startup.

```bash
.venv/bin/python .cursor/skills/verify-pi-voice/scripts/speaker_probe.py
```

## Record a reference conversation

Run `/voice record` in Pi outside a call or open **Pi Conversation Recorder.app** in `pi-voice/build`. The usual Voice build creates the recorder. This tool runs independently of calls and keeps your speaker profile unchanged.

1. Open ChatGPT. Choose **Mic + ChatGPT app** for the desktop app or **Mic + All Mac audio** for the browser. The latter includes other audible apps and notifications. Use headphones to keep the voices separate. For a phone on speaker, choose **Microphone only**.
2. Click **Start recording**. Allow microphone and Desktop access if requested. Mac audio also needs Screen & System Audio Recording access. If macOS asks for a restart, reopen the recorder.
3. Wait for **Recording** and check that each meter moves when that side speaks. If the app meter stays quiet, use **All Mac audio** after silencing other apps. Talk naturally for a few minutes. Let anyone nearby know before recording.
4. Click **Stop & Save**. Use **Play recording** or **Show in Finder** to check the timestamped `Pi Conversation … .wav` on your Desktop. The left channel is your mic and the right is Mac audio. Microphone-only files are mono. The recorder saves audio only and makes no network requests. Desktop files may sync through iCloud if enabled.

For a local transcript and estimated timing, see [conversation analysis](scripts/README.md#conversation-analysis).

## Optional tools

- **Memory** belongs to Pi. The voice stack keeps only the running conversation, and does not persist it.

## Development

Start with the [feature map](docs/agents/feature-map.md), [turn-taking diagram](docs/architecture/turn-taking.md) and [synthetic voice benchmark](benchmarks/README.md).

```bash
uv run ruff check src tests .cursor/skills
uv run ruff format --check src tests .cursor/skills
uv run mypy src
uv run pytest -q
node --test 'pi-voice/src/*.test.ts'
(cd pi-voice && npm ci --ignore-scripts && npm run typecheck)
bash macos/Voice/scripts/typecheck.sh
bash macos/Voice/scripts/test.sh
python3 scripts/check_privacy.py
uv run python scripts/verify-voice.py --research   # live bash/curl research, services must be up
```

CI checks incoming commits for private artifacts and credential patterns. On macOS it runs Python checks, Swift and TypeScript typechecks and tests, package builds and an installation smoke test. Publishing uses `.github/workflows/publish.yml` for `v*` tags.

### Contributing via pull requests

Work on a feature branch off `main`, open a pull request, and wait for review before merging. Keep each PR focused on one change so reviewers can follow the diff easily. After approval, merge into `main` and delete the branch.

The native test runner (`bash macos/Voice/scripts/test.sh`) covers playback queue generations, cancelled work, tool definitions, service staleness, mic capture muting, transcript revisions, and the headless NDJSON bridge.

## License

Apache-2.0. This project is a fork of Hugging Face's [`speech-to-speech`](https://github.com/huggingface/speech-to-speech) project. The upstream copyright notice is retained in [LICENSE](LICENSE) and [NOTICE](NOTICE), with the fork's copyright (JLDynamics) added alongside.
