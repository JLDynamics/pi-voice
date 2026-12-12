from time import monotonic

from chatbot.api.openai_realtime.service import RealtimeService
from chatbot.pipeline.events import ListeningCueEvent, SpeechStartedEvent, SpeechStoppedEvent
from chatbot.pipeline.speculative_turns import SpeculativeTurnTracker


def test_a_cue_keeps_the_turn_open_and_never_commits_a_response(text_prompt_queue, monkeypatch):
    monkeypatch.setenv("VOICE_LISTENING_CUES", "on")
    tracker = SpeculativeTurnTracker()
    svc = RealtimeService(text_prompt_queue=text_prompt_queue, speculative_turns=tracker)
    conn = svc.register()
    st = svc._state(conn)

    def enable(value):
        event = svc.parse_client_event(
            {"type": "session.update", "session": {"type": "realtime", "listening_cues": value}}
        )
        assert svc.handle_session_update(conn, event) is None

    def cue(turn, rev, ttl=0.25):
        return svc.dispatch_pipeline_event(
            conn, ListeningCueEvent(turn_id=turn, turn_revision=rev, audio="AAA=", expires_at=monotonic() + ttl)
        )

    def pause(turn, rev):
        assert not cue(turn, rev)
        enable(True)
        assert not cue(turn, rev, -1)
        tracker.checking_speaker(True)
        assert not cue(turn, rev)
        tracker.checking_speaker(False)
        st.response_pending = True
        assert not cue(turn, rev)
        st.response_pending = False
        monkeypatch.setenv("VOICE_LISTENING_CUES", "off")
        enable(True)
        assert not cue(turn, rev)
        monkeypatch.setenv("VOICE_LISTENING_CUES", "on")
        enable(True)
        events = cue(turn, rev)
        assert [e.type for e in events] == ["input_audio_buffer.listening"]
        assert not cue(turn, rev)
        assert tracker.awaiting_continuation(turn, rev)
        assert not tracker.is_committed(turn, rev)
        assert tracker.begin_reopen_candidate(turn, rev) == 1
        assert tracker.confirm_reopen_candidate(turn, rev, 1)
        assert not cue(turn, rev)

    def start(turn, rev):
        svc.dispatch_pipeline_event(conn, SpeechStartedEvent(turn_id=turn, turn_revision=rev, reopened=bool(rev)))
        svc.dispatch_pipeline_event(conn, SpeechStoppedEvent(turn_id=turn, turn_revision=rev))

    start("one", 0)
    assert not tracker.wait_for_continuation("one", 0, 1, on_pause=pause)
    start("one", 1)
    st.next_cue_at = 0

    def same_turn(turn, rev):
        assert not cue(turn, rev)

    assert tracker.wait_for_continuation("one", 1, 0.001, on_pause=same_turn)
    st.next_cue_at = monotonic() + 30
    start("two", 0)
    assert tracker.wait_for_continuation("two", 0, 0.001, on_pause=same_turn)
    assert not st.in_response and not st.response_pending
    assert st.runtime_config.chat.buffer == []
    assert text_prompt_queue.empty()
