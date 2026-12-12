# Pi voice architecture (`pi-voice/` + headless Voice.app)

## Processes and wire formats

A Pi 1.x extension (tested on 1.1.0, the pinned dev types), not a standalone app. `/voice` spawns one headless `Voice.app` child (`--headless`, `VOICE_THINKER=luna`) that talks NDJSON over stdio (`HeadlessBridge.swift`):
- `contracts/pi-voice.json` is the source of truth for every cross-language seam (stdio messages, job statuses, `VOICE_HISTORY`, the three tools, realtime turn events, `[STATUS]`/`[FINAL]` tags); change it and each side's conformance test together.
- Wire contract out: `ready`, `error` (`message`), `speech_started`, `heard` (`text`, `item_id`), `spoken_delta` and `spoken` (`text`, `item_id`), `work` (`id`, `brief`), `stop_work`.
- An audio start failure (no IO cycle within 2s, e.g. lid closed; mic denied; engine failed) sends `error` with a readable message, then exits 3. Never call `AVAudioPlayerNode.play()` before the engine has rendered once: it raises an uncatchable `player did not see an IO cycle` exception. `-voice.simulateNoAudioIO YES` (launch argument) exercises this path.
- Wire contract in: `user` (`text`; interrupts any in-flight response first), `mute` (`muted`), `interrupt`, `result` (`id`, `speak`, `full`; Swift falls back to `speak` without `full`), `job_update` (`id`, `status`, `note?`; status is `queued`/`working`/`done`/`stopped`/`superseded`/`dropped`/`failed`, and an empty id or status is ignored), `quit`. Unknown types are ignored; stdin EOF quits. The TypeScript side of this contract is typed in `child.ts`.

`VoiceTurnAdmission` in `VoiceRuntime.swift` decodes the same admission fixture the Python contract tests serialize. Keep shared TypeScript types in `voice-core.ts`. The wire and work modules must not import the `voice.ts` dispatcher.

On a local cold start, `LocalServiceStarter` launches the backend before preparing Core Audio, so both can initialize concurrently. The WebSocket opens once the backend is ready and the device has rendered. Microphone frames can flow only after `session.created`. A custom URL still requires a separately managed backend.

Agent's headless tools are defined in `macos/Voice/Sources/Session/VoiceTools.swift` (`HeadlessTools`); `LiveVoiceBackend.swift` is split by role into `LiveVoiceBackend+Realtime.swift` (WS events), `+Tools.swift` (session.update, tool calls) and `+PiJobs.swift` (results, job updates, journal); `PiJobTracker.swift` caches results (last 10; tests can page a cached answer at 4000 characters). `index.ts` is the extension entry point (`pi.extensions` in `package.json`) and hooks `message_start` / `agent_settled`.

## One job at a time

The extension uses one Pi session. `VOICE_WORKERS` remains for compatibility and has no effect on dispatch.

Agent's tools under `--headless` are `spawn_thinking`, `check_thinking`, and `stop_thinking`.
Casual chat stays with Agent.
Real work (files, shell, research, PDFs, code, the screen, computer use) calls `spawn_thinking`, emitting a `work` event (`work` is dropped while muted, reported back as a `dropped` update so the mirror never shows a phantom job).
A second dispatch while one runs steers Pi and marks the first id `superseded` on the wire rather than losing it silently; the latest brief wins.
Voice.app's tool result says so: a first dispatch returns `status: started`, and a dispatch while a job is active returns `status: steering` with "This was sent to steer the current Pi task.
Pi is redirected to this brief and the earlier task is replaced." so Agent says it redirected Pi instead of calling the new task queued.
The brief is sent to Pi as a normal message when Pi is idle, and as a steer when busy.
The message carries a trailing `[Pi voice job id: …]` marker; `message_start` binds that exact id, and `agent_settled` retrieves only assistant text following that message and before another user message.

## Effort and completion

During a voice job, the extension injects a work section into Pi's system prompt and applies the job's thinking effort, restoring the previous level when the job ends.
The effort is per handoff (`spawn_thinking`'s optional `effort`, `off`/`minimal`/`low`/`medium`/`high`, default `off`), carried on the `work` line and stored on the job, which is as close to Codex's `backend_thinking_effort` as this seam allows: Codex puts the level on each provider request, while pi exposes only a session-wide `setThinkingLevel`, so the extension stashes the level once, sets the job's level for the turn it starts, and puts the old one back. `restoreThinking` refuses to overwrite a level the user changed mid-job (it compares the current level against the one the job set).
When Pi finishes, the extension sends a short leading excerpt (`RESULT_MAX`, 1500 graphemes) and the complete answer over the `result` wire message.
Voice.app gives Agent the excerpt as a `[FINAL]` item, caches the complete answer, and the shared log stores that answer (up to 16,000 characters) with the brief.

## Delegation context

The visible Pi message is only the brief and the job-id marker (marker last).
Pi's model gets each job the way Codex's backend agent gets a realtime handoff (`pi-voice/src/delegation.ts`): `<realtime_delegation>` with `<input>` (the brief) and `<transcript_delta>` (`user:`/`assistant:` lines of what was heard and what Agent said aloud since the previous handoff, ending with the brief as a `user:` line unless the user said exactly that).
Typed composer text, tool calls, `[STATUS]`, `[FINAL]`, and job updates are not transcript.
The delta is dropped oldest-first past 8 KiB and starts empty after each handoff and at `/voice` start; each field is XML-escaped and capped at 4 KiB (input keeps its start, transcript its end, `…` marks a cut).
The extension stores the delegation as a hidden `pi-voice-delegation` session entry (no renderer, not model context) and the `context` hook swaps it in for every voice-job message on each model request, so earlier handoffs stay visible on later turns and after a Pi restart.
It is not drawn in Pi's chat or the "Steering:" line.
Pi's steer does not abort a running tool; it is delivered after the current tool batch.
A `spawn_thinking` whose brief differs from the running job's only in case, punctuation, order, or filler words within 30s (`PiJobTracker.activeRepeat`) answers `already_working` and sends nothing, so Pi's work in progress survives a repeat.

## Progress and status

Progress is pushed as silent `[STATUS]` context with no follow-up, so Agent does not speak it.
Two paths feed it: a structured `progress` wire message on every tool transition (`tool`, `phase`, a 60-char argument summary, and the set of tools still running, so the status line can say "Editing files + 2 more" the way Codex renders its items), and a 3 s loop that is only a floor for a long silent step.
Both share `piProgressGeneration` so one note is never injected twice, and both wait for a quiet window (`canInjectContext`) so they cannot cut a sentence. `check_thinking` is the read-only coordination verb Codex's voice agent gets from `read_thread`/`wait_threads`: it sends a `status` line to the extension, which answers with a `snapshot` payload built from Pi's own session (`snapshotFor` in `pi-voice/src/work.ts`: phase, elapsed, doing, running tools, and the head of Pi's answer so far, or the last answer when no job is live).
It never binds, steers, or settles the job.
Voice.app answers from its local mirror (`PiJobTracker.snapshotPayload`) if the extension does not reply within 2.5 s, so the model is never left waiting on a `function_call_output` that will not arrive.
The handoff and `stop_thinking` stay fire-and-forget.
There is no `pi_status` or `pi_results` tool.
The `$TMPDIR/pi-voice.jobs.jsonl` journal records metadata, not the full answer.
The extension mirrors job phases back as `job_update`: queued and working, tool start, partial output, completion or failure, and the beginning of Pi's written answer.

## Cancellation

If the user cancels, Agent calls `stop_thinking`, which emits `stop_work` and aborts only the voice job's own turn (idle, unbound, or user-typed turns are marked stopped without killing anything else); a `stop_thinking` with nothing running answers `idle` and forwards nothing. `/voice stop` ends the voice call; it does not merely cancel the current job.

Typing in Pi's composer input while voice is on routes directly to Luna as user text. Running `/voice stop` (or a second `/voice`) sends `quit`; Voice stops the launcher process it started, and the backend exits. Logs go to `/tmp/voice-service-startup.log`, `/tmp/chatbot-server.log`, and the extension's stderr log in `$TMPDIR` (`pi-voice.<pid>.stderr.log`).



## History and resume

Voice and Pi share one durable log, `~/.config/pi-voice/history-<id>.sqlite`, keyed by conversation id. `session.json` only remembers which id a working directory opens; `/voice resume` lists every log by id, so a different folder does not hide an earlier thread. Voice turns, the handoff brief, and the full Pi result are appended there. Progress chatter is stored and left out of what the models see.

When `/voice` starts, the extension builds one user-role startup pack from the newest rows that fit `VOICE_REPLAY_KB` (default 6KB, at most 80 turns): a warning that the background may be incomplete or stale, then `Latest` (the last user turn and what followed) and `Previous` (older rows in the window).
Each line is dated in RFC3339.
Voice.app injects that pack with `conversation.item.create` and does not request a reply, so it is not spoken.
Pi does not get this pack; it gets the per-handoff transcript delta (see above). `[Pi handoff]` rows are Agent's briefs and are labelled `Agent`; only `[Pi result …]` rows are labelled `Pi`.
The sqlite file is the shared thread. `/voice stop`, and a child failure, write any uncommitted user transcript and partial reply into the log, framed as leftover history rather than a new request.
While the log is still empty, the first start imports the last 20 final voice turns from Pi's branch once. `/voice new` starts a fresh id.
Override the pack budget with `VOICE_REPLAY_KB`, the config dir with `PI_VOICE_CONFIG`.

In interactive mode, `/voice` stays in Pi's ordinary terminal transcript.
Luna's spoken deltas update one visible custom entry in place; a hidden final entry saves the completed text for replay.
Pi shows its own native tool calls and answers.
The Pi renderer (reviewed bundles: 0.87.1 and 1.1.0, listed in `REVIEWED`) is repaired by `scripts/patch-pi-native-fold.mjs` so voice tool calls and answers start folded and open on click, and the folded answer shows writing/ready state.
The script checks the bundle hash, keeps a restore backup, does nothing on an already-patched bundle, and refuses an unreviewed version (`pi-voice/src/patch-fold.test.ts`).

Architecture & purity: `step()` / `handleCommand()` in `voice.ts` (dispatching into `voice-lifecycle.ts`, `voice-transcript.ts`, `voice-job.ts`) and `work.ts` are pure reducers returning `{state, effects}`; the `Voice` class applies effects to the Pi API; `child.ts` owns the child process and the lease file (`$TMPDIR/pi-voice.lease.json` or `tmpdir()`), which blocks a second Pi window from running voice concurrently and reaps orphaned `--headless` Voice processes.
Keep new logic in the reducer so it stays testable.

## Speaker enrollment

Outside a call, `/voice enroll` opens the separate Pi Voice Setup tool (`pi-voice/setup/VoiceSetup.swift`).
Clicking Start launches `scripts/enroll-voice-gui.py --worker`, which starts this checkout’s headless Voice.app with `--enrollment-pcm`.
This mode runs AudioEngine and PCMBridge without a conversation, WebSocket or history.
The worker feeds Silero-active frames to the same enrollment collector used for live calls.
It closes the mic pipe before reporting ready.
Save commits a local profile and enables the gate.
EOF discards unconfirmed work.
The setup pipes are documented separately from call messages in `contracts/pi-voice.json`.

## Conversation recorder

Outside a call, `/voice record` opens a separate Pi tool (`pi-voice/recorder`).
It starts capture only on a button click.
AVFoundation supplies the microphone.
ScreenCaptureKit supplies an optional audio-only output from ChatGPT or all apps.
A serial queue resamples both sources to 24 kHz mono and writes them into separate channels of a private PCM16 WAV, retaining two seconds of blocks for late callbacks.
The recorder has no Pi history, enrollment or backend connection.
Analysis runs separately on demand.
