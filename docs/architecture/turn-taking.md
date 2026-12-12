# From a pause to a reply

Follow one server turn ID through the [backend pipeline](backend.md). Each continuation gets a higher revision. Cancellation of a playing response uses a separate generation counter.

```mermaid
flowchart TD
    A[Active speech] --> B{Current speaker accepted?}
    B -->|No| C[Drop or keep a private background caption]
    B -->|Yes| D[Score endpoint and transcribe accumulated audio]
    D --> E[Plan pause and release time]
    E -->|Eligible| F[Optional listening cue]
    E --> G[Draft or prepare local recall]
    G --> H{Can this revision release output?}
    H -->|Speaker check pending| H
    H -->|Owner continues| I[Discard draft and reopen turn]
    I --> D
    H -->|Current and ready| J[Release speech or tool call]
    J --> K[Stream eligible audio and commit completed history]
```

- **Speaker identity** belongs to the new fragment. VAD checks it before appending prior audio. A mismatch must never inherit a positive match, interrupt a response or enter chat history. Background recall requires a verified request.
- **Timing** belongs to `plan_pause` in [turn_timing.py](../../src/chatbot/STT/turn_timing.py). It subtracts elapsed recognition time, then separates the wait before drafting from the guard before release. The optional cue has no assistant message or model usage.
- **Release** belongs to [SpeculativeTurnTracker](../../src/chatbot/pipeline/speculative_turns.py). Speech, retry, tool and local readback paths must consult the current revision. A rejected continuation wakes the original draft. A verified continuation invalidates it.
- **Interruption** belongs to `TurnAdmission`. Once output is in flight, a qualifying onset or new transcript can retire it. Cancellation flushes stale work while preserving session sentinels. The history transaction rolls back provisional writes on an abandoned generation.
- **Disconnect** closes the private captions buffer. The session drain resets the pipeline before another client can use it. Never carry pending fragments, pause samples or uncommitted answers across calls.

## Read the timing trace

```bash
uv run python -m chatbot.pipeline.turn_trace /tmp/chatbot-server.log --turn turn_3
```

For isolated runs, substitute the run's server log. The reader outputs only server turn IDs, revisions, stage names and numeric durations. Turn numbers may repeat across sessions.

| Stage | Meaning |
| --- | --- |
| endpoint | Accumulated active speech in milliseconds |
| verified | Positive speaker match |
| stt | Time spent transcribing |
| wait | Planned delay before drafting |
| cue, admit | Listening cue and transcript admission events |
| model_text, audio | Time from the server's speech-stop timestamp to first spoken text or audio block |

Durations have different origins. Do not sum them. A superseded revision can end without an audio marker. A direct readback can skip the model. Use the [benchmark](../../benchmarks/README.md) for time from the input clip ending to audio arriving at the client.
