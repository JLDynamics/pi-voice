# Verify Voice

API and live-turn checks for the voice backend. Voice.app is headless, so there
is no interface to click. Start the backend first (`./run-browser.sh`); these
scripts never start, stop or restart a service.

```bash
# From this checkout (uv supplies the websockets package; system python3 lacks it):
uv run python scripts/verify-voice.py
./macos/Voice/scripts/verify.sh            # same, via uv

# Live server-side research and a stray-Han TTS turn:
uv run python scripts/verify-voice.py --research
```

What it covers:

- Voice `/health`, including source fingerprint, `stale`, and `server_tools`
- A short live model reply over the realtime WebSocket (passes on any non-empty reply)
- Spoken PCM from macOS `say` must trigger speech detection, turn admission,
  transcription and a completed response with non-silent audio. The probe
  paces 40 ms frames and reports the time from the end of the input clip
  to the first WebSocket audio delta, excluding device playback. This makes
  a second live model request. To test speaker verification, use an isolated
  profile enrolled with the same `VERIFY_VOICE_SPEAKER` voice as the probe.
  A personal profile should reject the synthetic speaker.
- With `--research`: dated news RSS checks (run in this process, not over the
  server), a turn that must `bash`/`curl` a page on the server, a verify-first
  turn that must research without being told the command, and a live TTS turn
  containing `华为` (no Chinese voice; the turn must still complete with audio
  and no error)
- `--skip-talk` runs only the health checks (and, with `--research`, the RSS checks)

Results land in `/tmp/voice-verify-<timestamp>/summary.json` (`--out` picks the folder).

## Conversation analysis

After saving a recording, run the following from the repository, substituting the filename.

```bash
.venv/bin/python scripts/analyze-conversation.py "$HOME/Desktop/Pi Conversation example.wav"
```

The analyzer uses cached Silero VAD and the built on-device SpeechHelper. It prints JSON to stdout, including the transcript, estimated pauses, time from mic speech to Mac speech, reply length and speaking rate. Use `--locale` to override `en-US`. A channel identifies the source, not a particular person. For stereo input the analyzer ignores mic windows that appear to be quieter, delayed copies of Mac playback. This leaves the WAV unchanged. Overlapping voices, residual echo and other apps can still affect the estimates. Mono recordings receive a combined transcript. Review the recording before using these estimates to tune Pi.
